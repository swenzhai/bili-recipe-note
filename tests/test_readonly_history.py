from __future__ import annotations

import json

import pytest

from bili_recipe_notes.history import scan_history


@pytest.mark.parametrize('during_walk', [True, False])
def test_history_rediscovers_finished_output_renamed_by_other_batch(tmp_path, monkeypatch, during_walk):
    from bili_recipe_notes import history

    old = tmp_path / '待整理'
    new = tmp_path / '南乳鸡翅'
    old.mkdir()
    original = b'{"source_url":"sample"}'
    (old / 'job.json').write_bytes(original)
    walk = history.iter_output_folders

    def racing_walk(root):
        if old.is_dir():
            old.rename(new)
            if during_walk:
                raise FileNotFoundError(str(old))
            yield old
        else:
            yield from walk(root)

    monkeypatch.setattr(history, 'iter_output_folders', racing_walk)
    assert [item.output_folder for item in scan_history(tmp_path)] == [new]
    assert (new / 'job.json').read_bytes() == original


def test_persistent_missing_folder_fails_only_current_item(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from bili_recipe_notes import history, pipeline
    from bili_recipe_notes.batch_queue import load_batch_state

    monkeypatch.chdir(tmp_path)
    out = tmp_path / 'output'
    out.mkdir()
    calls = []

    def discovery(root):
        calls.append(root)
        if len(calls) <= 3:
            raise FileNotFoundError('directory changed')
        return iter(())

    urls = ['https://www.bilibili.com/video/BV13p411d7oQ', 'https://www.bilibili.com/video/BV13p411d7oX']
    captured = []

    def capture(options, **kwargs):
        captured.append(options.url)
        return SimpleNamespace(output_folder=out / 'second')

    monkeypatch.setattr(history, 'iter_output_folders', discovery)
    monkeypatch.setattr(pipeline, 'capture_raw_material', capture)
    pipeline.run_batch(pipeline.BatchJobOptions(urls=urls, out=str(out), batch_id='race', target_stage='raw'))
    first, second = load_batch_state('race').items
    assert first.status == 'failed' and 'directory changed' in first.error
    assert second.status == 'raw_ready' and captured == [urls[1]]


def test_url_lookup_does_not_evaluate_other_recipes(tmp_path, monkeypatch):
    from bili_recipe_notes import history

    folder = tmp_path / 'other'
    folder.mkdir()
    (folder / 'recipe.json').write_text(json.dumps({'title': 'other', 'source_url': 'other'}))
    monkeypatch.setattr(history, 'load_ai_review', lambda path: pytest.fail('unrelated review'))
    assert history.find_history_by_url(tmp_path, 'new') is None
    assert history.find_history_record_by_url(tmp_path, 'new') is None


@pytest.mark.parametrize("quality", [None, b"{ broken report", b"\xff\xfeoriginal", b'{"score":"invalid"}'])
def test_library_browsing_never_repairs_or_creates_reports(tmp_path, quality):
    folder = tmp_path / "eggs"
    folder.mkdir()
    (folder / "recipe.json").write_text(json.dumps({
        "title": "炒蛋", "source_url": "https://example.com/eggs",
        "ingredients": [{"name": "鸡蛋"}], "seasonings": [], "tools": [],
        "steps": [{"title": "炒熟", "start_time": 0, "action": "将鸡蛋放入锅中炒熟"}],
        "summary_tips": [], "uncertain_points": [],
    }, ensure_ascii=False), encoding="utf-8")
    (folder / "note.md").write_text("# 原始生成笔记\n", encoding="utf-8")
    if quality is not None:
        (folder / "quality.json").write_bytes(quality)
    before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in folder.iterdir()}

    items = scan_history(tmp_path)
    repeated = scan_history(tmp_path)

    assert items[0].title == "炒蛋"
    assert items[0].quality_score is not None
    assert repeated[0].quality_score == items[0].quality_score
    assert before == {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in folder.iterdir()}
