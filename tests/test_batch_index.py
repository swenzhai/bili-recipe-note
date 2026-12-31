"""Generation and indexing are separate durable operations on the same library."""
from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from bili_recipe_notes import index_queue, pipeline_batch, sync_index
from bili_recipe_notes.batch_queue import load_batch_state
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.pipeline_state import BatchJobItemResult, BatchJobOptions
from bili_recipe_notes.storage import database_index_lock
from test_mobile_sync import _recipe
from test_multi_dish_library import collection


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Neither path matches index_queue.notify's automatic library layout.
    return MobileSyncStore(tmp_path, out_dir="custom-output", database_path=tmp_path / "custom.db")


def _run(store, folder, *, status="done", batch_id="generation", stage="recipe", log=None):
    def process(options, url, *, stage_callback=None, **kwargs):
        if stage_callback:
            stage_callback("raw", "done", folder, None)
            if stage == "recipe":
                stage_callback("recipe", "failed" if status == "failed" else "done", folder, None)
        return BatchJobItemResult(url=url, status=status, output_folder=folder)

    options = BatchJobOptions(
        urls=["https://www.bilibili.com/video/BV1demo"], batch_id=batch_id, target_stage=stage,
        out="custom-output", source_database_path=str(store.database_path),
    )
    result = pipeline_batch.run_batch(process, options, log=log)
    assert [item.status for item in result.items] == [status]
    if batch_id:
        assert load_batch_state(batch_id).items[0].status == status


def _pending(store):
    with store._connect() as connection:
        return {row[0] for row in connection.execute("SELECT folder FROM index_queue")}


def _single_plan(folder):
    (folder / "dish-plan.json").write_text(json.dumps({
        "schema_version": 1, "status": "identified",
        "dishes": [{"dish_id": "dish-1", "output_folder": ".", "status": "done"}],
    }))


@pytest.mark.parametrize("batch_id", [None, "batch"])
@pytest.mark.parametrize("stage,status", [("raw", "raw_ready"), ("recipe", "failed"), ("recipe", "non_recipe")])
def test_no_generated_recipes_do_not_start_or_drain_an_index(store, monkeypatch, batch_id, stage, status):
    folder = store.out_dir / "only-raw"
    folder.mkdir(parents=True)
    (folder / "job.json").write_text("{}")
    with store._write_connection() as connection:
        index_queue.enqueue(connection, "*")
    monkeypatch.setattr(MobileSyncStore, "index_recipes", lambda *a, **kw: pytest.fail("unexpected index"))
    _run(store, folder, stage=stage, status=status, batch_id=batch_id)
    assert _pending(store) == {"*"}


@pytest.mark.parametrize("batch_id", [None, "batch"])
def test_single_planned_dish_indexes_and_updates_only_its_final_path(store, tmp_path, monkeypatch, batch_id):
    store.out_dir.mkdir()
    _recipe(tmp_path, "old", bvid="BV1old").rename(store.out_dir / "old")
    store.index_recipes()
    folder = store.out_dir / "作者" / "新菜"
    folder.parent.mkdir()
    _recipe(tmp_path, "new").rename(folder)
    _single_plan(folder)
    monkeypatch.setattr(sync_index, "iter_output_folders", lambda *a, **kw: pytest.fail("unexpected full scan"))
    _run(store, folder.relative_to(tmp_path), batch_id=batch_id)
    key = json.loads((folder / "sync-meta.json").read_text())["recipe_id"]
    assert store.recipe_details([key])[0]["title"] == "new"
    assert store.management_recipe_folder(key) == folder
    recipe = folder / "recipe.json"
    recipe.write_text(json.dumps({**json.loads(recipe.read_text()), "title": "新名字"}))
    _run(store, folder, batch_id=batch_id, status="skipped")
    assert store.recipe_details([key])[0]["title"] == "新名字"
    assert len(store.list_management_cards()) == 2
    assert not _pending(store)


def test_busy_index_does_not_wait_or_fail_generation_and_survives_restart(store, tmp_path, monkeypatch):
    store.out_dir.mkdir()
    folder = _recipe(tmp_path, "new").rename(store.out_dir / "new")
    messages = []
    with database_index_lock(store.database_path), monkeypatch.context() as patch:
        patch.setattr("bili_recipe_notes.storage.time.sleep", lambda _: pytest.fail("worker waited for index"))
        _run(store, folder, log=messages.append)
    assert any("已排队" in line for line in messages)
    assert _pending(store) == {"new"} and not store.list_management_cards()
    cold = MobileSyncStore(tmp_path, out_dir=store.out_dir, database_path=store.database_path)
    assert cold.index_recipes(pending_only=True)["changed"] == 1
    assert not _pending(cold)


def test_failed_enqueue_reports_full_scan_recovery_without_claiming_a_retry(store, tmp_path, monkeypatch):
    store.out_dir.mkdir()
    folder = _recipe(tmp_path, "saved").rename(store.out_dir / "saved")
    messages = []

    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(index_queue, "enqueue", busy)
        _run(store, folder, log=messages.append)
    assert any("排队失败" in line and "全量检查" in line for line in messages)
    assert not _pending(store)
    assert store.index_recipes()["changed"] == 1


def test_mixed_outputs_queue_only_local_recipes_including_a_complete_collection(store, tmp_path):
    store.out_dir.mkdir()
    parent, _ = collection(tmp_path)
    local = parent.rename(store.out_dir / parent.name)
    single = _recipe(tmp_path, "single", bvid="BV1single").rename(store.out_dir / "single")
    outside = _recipe(tmp_path, "outside")
    raw = store.out_dir / "raw"
    raw.mkdir()
    (raw / "job.json").write_text("{}")
    folders = [("done", local), ("skipped", single), ("failed", raw), ("done", outside)]
    urls = [f"https://www.bilibili.com/video/BV1example{i}" for i in range(len(folders))]

    def process(options, url, **kwargs):
        return BatchJobItemResult(url, *folders[urls.index(url)])

    options = BatchJobOptions(urls=urls, out="custom-output", source_database_path=str(store.database_path))
    with database_index_lock(store.database_path):
        results = pipeline_batch.run_batch(process, options)
    assert [item.status for item in results.items] == [status for status, _ in folders]
    assert _pending(store) == {local.name, single.name}
    assert store.index_recipes(pending_only=True)["changed"] == 3
    assert not _pending(store)
    assert not (outside / "sync-meta.json").exists()


def test_index_exception_and_bad_input_leave_retryable_work(store, tmp_path, monkeypatch):
    store.out_dir.mkdir()
    folder = _recipe(tmp_path, "ok").rename(store.out_dir / "ok")
    store.index_recipes()
    recipe = folder / "recipe.json"
    original = json.loads(recipe.read_text())
    recipe.write_text("{")
    messages = []

    def failed_write(*args, **kwargs):
        raise OSError("test index failure")

    with monkeypatch.context() as patch:
        patch.setattr(MobileSyncStore, "_index_recipes", failed_write)
        _run(store, folder, log=messages.append)
    assert any("test index failure" in line for line in messages)
    assert _pending(store) == {"ok"}
    assert store.index_recipes(pending_only=True)["errors"]
    assert _pending(store) == {"ok"} and store.list_management_cards()[0]["title"] == "ok"
    recipe.write_text(json.dumps({**original, "title": "修复后"}))
    assert store.index_recipes(pending_only=True)["changed"] == 1
    assert not _pending(store) and store.list_management_cards()[0]["title"] == "修复后"


def test_failed_collection_indexes_completed_children_and_recovers_as_single(store, tmp_path):
    store.out_dir.mkdir()
    _recipe(tmp_path, "old", bvid="BV1old").rename(store.out_dir / "old")
    store.index_recipes()
    parent, children = collection(tmp_path)
    shutil.rmtree(children[1])
    plan = json.loads((parent / "dish-plan.json").read_text())
    plan["dishes"][1]["status"] = "failed"
    (parent / "dish-plan.json").write_text(json.dumps(plan))
    folder = parent.rename(store.out_dir / parent.name)
    _run(store, folder, status="failed")
    assert len(store.list_management_cards()) == 2 and not _pending(store)
    shutil.rmtree(folder / "dishes")
    _single_plan(folder)
    (_recipe(tmp_path, "single") / "recipe.json").rename(folder / "recipe.json")
    _run(store, folder)
    assert {row["title"] for row in store.list_management_cards()} == {"old", "single"}
    assert not _pending(store)
