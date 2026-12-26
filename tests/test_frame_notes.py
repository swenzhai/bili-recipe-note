from copy import deepcopy
from datetime import datetime
import json

import pytest
from PIL import Image

from bili_recipe_notes import ai_review, ai_review_runner, reading_review
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.frame_notes import display_frame_notes
from bili_recipe_notes.review_policy import (
    get_review_state, list_review_history, load_ai_review, set_ai_review_item_decision, set_ai_review_visibility,
)
from test_admin_library import library, ROOT
from test_ai_review import answer, write_recipe
from test_ai_review_runner import launch_without_worker


def _example(root, name="one"):
    folder = write_recipe(root, name)
    path = folder / "recipe.json"
    doc = json.loads(path.read_text())
    doc["steps"][0].update(screenshot_path="step.jpg", screenshot_time=2.5)
    path.write_text(json.dumps(doc))
    (folder / "step.jpg").write_bytes(b"one")
    return folder


def _note(folder, path="step.jpg"):
    frame = reading_review.original_caption(folder, 0, sha256=file_sha256(folder / path), text="中火炒熟")
    return {"items": ["steps:0"], "text": "用中火。", "frames": [frame]}


@pytest.mark.parametrize("defect", ["duplicate", "missing", "extra", "empty", "wrong_time", "bad_index", "unknown"])
def test_bad_frame_notes_do_not_relax_the_review_contract(tmp_path, defect):
    folder = _example(tmp_path)
    note = _note(folder)
    if defect == "duplicate":
        note["items"] *= 2
    elif defect == "missing":
        note["frames"] = []
    elif defect == "extra":
        note["frames"][0]["source"] = "untrusted"
    elif defect == "empty":
        note["text"] = " "
    elif defect == "wrong_time":
        note["frames"][0]["time"] = 3
    elif defect == "bad_index":
        note["frames"][0]["original_step"] = True
    else:
        note["items"] = ["steps:2"]
    with pytest.raises(ValueError):
        ai_review.prepare_review(folder, answer(), frame_notes=[note])
    with pytest.raises(ValueError):
        ai_review.prepare_review(folder, {**answer(), "frame_notes": [_note(folder)]})
    with pytest.raises(ValueError):
        ai_review.prepare_review(folder, answer("technique"), frame_notes=[_note(folder)])
    assert not load_ai_review(folder)


def test_frame_notes_retry_changed_image_and_preserve_history(tmp_path, launch_without_worker):
    first, second = _example(tmp_path), _example(tmp_path, "two")
    decision = answer()
    decision["item_checks"][-1].update(verdict="needs_review", reason="火候仍需核实")
    ai_review.review_recipe(first, prepared=ai_review.prepare_review(first, decision))
    set_ai_review_visibility(first, "visible")
    previous = load_ai_review(first)
    originals = {p: p.read_bytes() for p in first.iterdir() if p.name != "recipe.ai-review.json"}
    prepared = {f: ai_review.prepare_review(f, decision, frame_notes=[_note(f)]) for f in (first, second)}
    task = ai_review_runner.start_ai_review_batch(tmp_path, only_pending=False, prepared_reviews=prepared)
    (first / "step.jpg").write_bytes(b"changed")
    result = ai_review_runner.run_ai_review_batch(tmp_path, task["batch_id"], task["run_token"])
    assert result["failed"] == 1 and result["completed"] == 1
    assert load_ai_review(first) == previous
    assert load_ai_review(second)["frame_notes"] == [_note(second)]
    (first / "step.jpg").write_bytes(b"one")
    resumed = ai_review_runner.resume_ai_review_batch(tmp_path, task["batch_id"], retry_failed=True)
    done = ai_review_runner.run_ai_review_batch(tmp_path, task["batch_id"], resumed["run_token"])
    assert done["failed"] == 0 and done["completed"] == 2
    current = load_ai_review(first)
    assert current["item_checks"] == previous["item_checks"]
    assert current["visibility_override"] == "visible" and get_review_state(first)["needs_confirmation"]
    assert list_review_history(first)[0]["review"] == previous
    assert all(path.read_bytes() == old for path, old in originals.items())
    assert display_frame_notes(first, get_review_state(first))
    set_ai_review_visibility(first, "hidden")
    assert not display_frame_notes(first, get_review_state(first))
    set_ai_review_visibility(first, "visible")
    assert display_frame_notes(first, get_review_state(first))
    set_ai_review_item_decision(first, "steps:0", "supported", comment="已对照原片")
    assert not display_frame_notes(first, get_review_state(first))
    (second / "transcript.json").write_text("[]")
    assert not display_frame_notes(second, get_review_state(second))


def test_frame_notes_reject_concurrent_change_and_stale_individual_frames(tmp_path):
    folder = _example(tmp_path)
    note = _note(folder)
    another = {**note, "text": "示范用中火。"}
    prepared = ai_review.prepare_review(folder, answer(), frame_notes=[note])
    late = ai_review.prepare_review(folder, answer(), frame_notes=[another])
    ai_review.review_recipe(folder, prepared=prepared)
    with pytest.raises(ValueError, match="已更新"):
        ai_review.review_recipe(folder, prepared=late, only_pending=False)
    assert ai_review.review_recipe(folder, prepared=prepared, only_pending=False)["frame_notes"] == [note]
    update = ai_review.prepare_review(folder, answer())
    assert ai_review.review_recipe(folder, prepared=update, only_pending=False)["frame_notes"] == [note]
    state = deepcopy(get_review_state(folder))
    state["ai_review"]["frame_notes"].extend([None, {**another, "frames": [{}]}])
    assert len(display_frame_notes(folder, state)) == 1


def test_frame_notes_shared_by_admin_and_incremental_offline_menu(library):
    app, client, folder, identity = library
    store = app.state.store
    route = ROOT + f"/recipes/{identity}"
    image = folder / "images/step.jpg"
    original = image.read_bytes()
    note = _note(folder, "images/step.jpg")
    decision = answer()
    del decision["item_checks"][1]
    decision["evidence"] = [{"text": "准备两个鸡蛋，中火炒熟。"}]
    decision["item_checks"][-1].update(verdict="needs_review", reason="待对照视频")
    prepared = ai_review.prepare_review(folder, decision, frame_notes=[note])
    ai_review.review_recipe(folder, prepared=prepared)
    now = datetime.now().astimezone()
    assert not store.index_recipes()["errors"]
    detail = client.get(route).json()
    public = [{"items": ["steps:0"], "text": "用中火。", "frames": [{"step": 0, "caption": "中火炒熟"}]}]
    assert detail["frame_notes"] == store.recipe_details([identity])[0]["frame_notes"] == public
    assert "frame_notes" not in detail["recipe"]
    assert not store.scheduled_index(now)["errors"]
    Image.new("RGB", (80, 100), "blue").save(image)
    assert not store.scheduled_index(now)["errors"]
    assert "frame_notes" not in store.recipe_details([identity])[0]
    assert not client.get(route).json()["frame_notes"]
    image.write_bytes(original)
    assert not store.scheduled_index(now)["errors"]
    assert store.recipe_details([identity])[0]["frame_notes"] == public
    content = {"title": "炒鸡蛋", "ingredients": [["鸡蛋", "两个", [0]]], "seasonings": [],
               "steps": [["翻炒", "中火炒熟。", [0]]], "questions": []}
    revision = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(folder / "recipe.ai-review.json"))
    reading_review.save_revision(folder, revision, provider="codex")
    assert not store.scheduled_index(now)["errors"]
    assert client.get(route).json()["reading_recipe"]
    assert not client.get(route).json()["frame_notes"]
    assert "frame_notes" not in store.recipe_details([identity])[0]
