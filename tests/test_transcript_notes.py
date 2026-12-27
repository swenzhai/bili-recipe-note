from copy import deepcopy
from datetime import datetime
import json

import pytest

from bili_recipe_notes import ai_review, ai_review_runner, reading_review
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.review_policy import (
    get_review_state, list_review_history, load_ai_review, set_ai_review_item_decision, set_ai_review_visibility,
)
from bili_recipe_notes.transcript_notes import display_transcript_notes
from test_admin_library import library, ROOT
from test_ai_review import answer, write_recipe
from test_ai_review_runner import launch_without_worker
from test_frame_notes import _example, _note

NOTE = {"items": ["steps:0"], "text": "字幕提到“中火炒熟”，没有明确时长。", "lines": [0]}


def _decision():
    decision = answer()
    decision["item_checks"][-1].update(verdict="needs_review", reason="仅供管理端参考")
    return decision


@pytest.mark.parametrize("change", [
    {"items": []}, {"items": ["ingredients:0"]}, {"items": ["steps:1"]}, {"items": ["steps:0", "steps:0"]},
    {"lines": []}, {"lines": [True]}, {"lines": [3]}, {"lines": [-1]}, {"lines": [0, 0]}, {"lines": [1, 0]},
    {"private": "内部意见"}, {"text": " "}, {"text": "炒" * 181}, {"text": "大火炒熟。"},
    {"text": "炒3分钟。"}, {"text": "字幕“加一点盐”"}, {"text": "“中火"}, {"text": '"盐少许"'},
])
def test_invalid_transcript_note_cannot_be_submitted(tmp_path, change):
    folder = write_recipe(tmp_path)
    with pytest.raises(ValueError, match="字幕"):
        ai_review.prepare_review(folder, _decision(), transcript_notes=[{**NOTE, **change}])
    assert not load_ai_review(folder)


def test_public_notes_cannot_change_the_model_contract_or_rewrite_a_reading(tmp_path):
    folder = write_recipe(tmp_path)
    with pytest.raises(ValueError, match="8 个"):
        ai_review.prepare_review(folder, {**_decision(), "transcript_notes": [NOTE]})
    with pytest.raises(ValueError, match="重复"):
        ai_review.prepare_review(folder, _decision(), transcript_notes=[NOTE, NOTE])
    with pytest.raises(ValueError, match="菜谱"):
        ai_review.prepare_review(folder, answer("technique"), transcript_notes=[NOTE])
    for field in [{"checked_reading": {}}, {"keep_reading_gap": True}]:
        with pytest.raises(ValueError, match="整理稿"):
            ai_review.prepare_review(folder, _decision(), transcript_notes=[NOTE], **field)
    prepared = ai_review.prepare_review(folder, _decision(), transcript_notes=[NOTE])
    prepared["transcript_notes"][0]["lines"] = [2]
    with pytest.raises(ValueError, match="字幕"):
        ai_review.review_recipe(folder, prepared=prepared)
    assert not load_ai_review(folder)


def test_notes_only_quote_whole_parameters_and_real_cues(tmp_path):
    folder = write_recipe(tmp_path)
    path = folder / "transcript.json"
    lines = json.loads(path.read_text())
    lines.extend([{"text": "盐1/2勺，水11.5克", "start_time": 60.5, "private": "无关"},
                  {"text": "加", "start": -1}, {"text": "热", "start": True}])
    path.write_text(json.dumps(lines))
    for text in ("水1.5克", "盐2勺", "水11克", "盐1/3勺", "时长5秒", "“加热”"):
        with pytest.raises(ValueError, match="字幕"):
            ai_review.prepare_review(folder, _decision(), transcript_notes=[{**NOTE, "text": text, "lines": [3, 4, 5]}])
    note = {**NOTE, "text": "水11.5克，盐1/2勺。", "lines": [3, 4, 5]}
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, _decision(), transcript_notes=[note]))
    state = deepcopy(get_review_state(folder))
    state["ai_review"]["transcript_notes"].extend([None, {**NOTE, "lines": [99]}])
    assert display_transcript_notes(folder, state)[0]["quotes"] == [
        {"index": 3, "text": lines[3]["text"], "start": 60.5},
        {"index": 4, "text": "加"}, {"index": 5, "text": "热"},
    ]
    path.write_text("[]")
    assert not display_transcript_notes(folder, state)


def test_notes_survive_retry_preserve_originals_and_yield_to_human_decisions(tmp_path, launch_without_worker):
    folder = _example(tmp_path)
    originals = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, _decision()))
    set_ai_review_visibility(folder, "visible")
    previous = load_ai_review(folder)
    prepared = ai_review.prepare_review(folder, _decision(), frame_notes=[_note(folder)], transcript_notes=[NOTE])
    stale = deepcopy(prepared)
    stale["transcript_notes"][0]["text"] = "时长待核对。"
    task = ai_review_runner.start_ai_review_batch(tmp_path, only_pending=False, prepared_reviews={folder: prepared})
    result = ai_review_runner.run_ai_review_batch(tmp_path, task["batch_id"], task["run_token"])
    assert result["completed"] == 1 and result["failed"] == 0
    current = load_ai_review(folder)
    assert current["visibility_override"] == "visible" and current["item_checks"] == previous["item_checks"]
    assert current["frame_notes"] == [_note(folder)] and current["transcript_notes"] == [NOTE]
    assert ai_review.review_recipe(folder, prepared=prepared, only_pending=False) == current
    with pytest.raises(ValueError, match="已更新"):
        ai_review.review_recipe(folder, prepared=stale, only_pending=False)
    assert list_review_history(folder)[0]["review"] == previous
    repeated = ai_review.prepare_review(folder, _decision())
    assert ai_review.review_recipe(folder, prepared=repeated, only_pending=False)["transcript_notes"] == [NOTE]
    set_ai_review_visibility(folder, "hidden")
    assert not display_transcript_notes(folder, get_review_state(folder))
    set_ai_review_visibility(folder, "visible")
    assert display_transcript_notes(folder, get_review_state(folder))
    set_ai_review_item_decision(folder, "steps:0", "needs_review", comment="人工指出另一个疑点")
    assert not display_transcript_notes(folder, get_review_state(folder))
    assert get_review_state(folder)["needs_confirmation"]
    assert all(path.read_bytes() == data for path, data in originals.items())


def test_admin_and_incremental_menu_use_only_current_public_notes(library):
    app, client, folder, identity = library
    store = app.state.store
    route = ROOT + f"/recipes/{identity}"
    path = folder / "recipe.json"
    doc = json.loads(path.read_text())
    path.write_text(json.dumps({**doc, "transcript_notes": ["伪造提示"]}, ensure_ascii=False))
    decision = _decision()
    del decision["item_checks"][1]
    decision["evidence"] = [{"text": "准备两个鸡蛋，中火炒熟。"}]
    prepared = ai_review.prepare_review(folder, decision, transcript_notes=[NOTE])
    ai_review.review_recipe(folder, prepared=prepared)
    set_ai_review_item_decision(folder, "ingredients:0", "supported", comment="人工私有备注")
    now = datetime.now().astimezone()

    def refresh():
        assert not store.scheduled_index(now)["errors"]
        menu = store.recipe_details([identity])[0]
        assert menu.get("transcript_notes", []) == client.get(route).json()["transcript_notes"]
        return menu

    public = [{"items": NOTE["items"], "text": NOTE["text"],
               "quotes": [{"index": 0, "text": "准备两个鸡蛋，中火炒熟。", "start": 0}]}]
    assert not store.index_recipes()["errors"]
    menu = refresh()
    assert menu["transcript_notes"] == public and menu["pending_item_ids"] == ["steps:0"]
    for secret in ("仅供管理端参考", "人工私有备注", "伪造提示"):
        assert secret not in json.dumps(menu, ensure_ascii=False)
    for path in (folder / "recipe.json", folder / "transcript.json"):
        original = path.read_bytes()
        path.write_bytes(original.replace("中火".encode(), "大火".encode()))
        assert "transcript_notes" not in refresh()
        path.write_bytes(original)
        assert refresh()["transcript_notes"] == public
    content = {"title": "炒鸡蛋", "ingredients": [["鸡蛋", "两个", [0]]], "seasonings": [],
               "steps": [["翻炒", "中火炒熟。", [0]]], "questions": []}
    revision = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(folder / "recipe.ai-review.json"))
    reading_review.save_revision(folder, revision, provider="codex")
    assert "transcript_notes" not in refresh()
    assert client.get(route).json()["reading_recipe"]
