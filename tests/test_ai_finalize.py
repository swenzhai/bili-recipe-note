"""Final-draft workflow through real queue and service code, with offline model responses."""
import json
from pathlib import Path

import pytest

from bili_recipe_notes import ai_finalize as flow, ai_review, ai_review_runner as runner, llm
from bili_recipe_notes import review_policy as policy
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.storage import atomic_write_json
from test_admin_library import ROOT, library, make_recipe
from test_ai_review import answer, write_recipe
from test_ai_review_runner import _prepare_without_process
from test_reading_review import suggestion


def _decision(**changes):
    return dict({"verdict": "ready", "confidence": .99, "reason": "备料和翻炒操作清楚", "corrections": []}, **changes)


def _run(state):
    return runner.run_ai_review_batch(state["out_dir"], state["batch_id"], state["run_token"])


def _mock(monkeypatch, respond, initial=None, reject=False):
    calls = []
    def review(prompt, **options):
        calls.append("audit")
        assert "<untrusted_material>" in prompt
        return json.dumps(initial or answer())
    def complete(prompt, **options):
        assert "<untrusted_material>" in prompt
        if prompt.startswith("逐项校验新稿"):
            calls.append("proof")
            source = json.loads(prompt.split("<untrusted_material>")[1].split("</untrusted_material>")[0])
            return json.dumps(dict(checks={k: dict(quote=v["citations"][0], confidence=.4 if reject else .97)
                                           for k,v in source["checks"].items()}, issue=""))
        calls.append("read" if "你只做菜谱文本整理" in prompt else "check")
        return json.dumps(respond(calls[-1], prompt))
    monkeypatch.setattr(ai_review, "complete_markdown_prompt", review)
    monkeypatch.setattr(llm, "complete_markdown_prompt", complete)
    return calls


def test_batch_assesses_complete_recipes_without_rewriting_or_rereview(tmp_path, monkeypatch):
    folders = [write_recipe(tmp_path, f"菜谱{i}") for i in range(3)]
    originals = {f: f.read_bytes() for folder in folders for f in folder.iterdir()}
    calls = _mock(monkeypatch, lambda *_: _decision())
    job = _prepare_without_process(monkeypatch, tmp_path, kitchen_finalize=True, workers=2, run_limit=2)
    limited = _run(job)
    assert limited["status"] == "paused" and limited["pending"] == 1
    resumed = runner.resume_ai_review_batch(tmp_path, limited["batch_id"])
    result = _run(resumed)
    assert result["status"] == "completed", result["items"]
    assert calls.count("audit") == calls.count("check") == 3 and "read" not in calls
    assert all(item["cooking_verdict"] == "ready" and not item["needs_confirmation"] for item in result["items"])
    assert originals == {f: f.read_bytes() for f in originals}
    assert not _prepare_without_process(monkeypatch, tmp_path, kitchen_finalize=True)["items"]
    for folder in folders:
        assert policy.get_review_state(folder)["manual_completed"] is False
        assert not flow.needs_finalization(folder, revisit=True)


def _suspect(folder):
    data = json.loads((folder / "recipe.json").read_text())
    data["ingredients"][0]["amount"] = "20个"
    data["steps"][0]["action"] = "大火炒熟"
    atomic_write_json(folder / "recipe.json", data, backup=False)
    audit = answer()
    for item in audit["item_checks"]:
        if item["id"] != "seasonings:0":
            item.update(verdict="needs_review", reason="原稿与字幕冲突")
    audit["status"] = "needs_review"
    return audit


def _proposal(key):
    return dict(id=key, target=key, quote="准备两个鸡蛋，加少许盐，中火炒熟。", confidence=.99,
                reason="原稿数量或火力与该步引用的字幕不一致")


@pytest.mark.parametrize("disagree", [False, True])
def test_disagreement_wrong_quotes_and_existing_decisions_stay_open(tmp_path, monkeypatch, disagree):
    folder = write_recipe(tmp_path)
    initial = _suspect(folder)
    def respond(kind, prompt):
        if kind == "read":
            return suggestion()
        proposals = [_proposal("ingredients:0"), _proposal("steps:0"), _proposal("seasonings:0")]
        if disagree:
            proposals[0]["quote"] = "原文里没有这句话"
            if prompt.startswith("独立复核"):
                proposals[1]["confidence"] = .68
        return _decision(corrections=proposals)
    calls = _mock(monkeypatch, respond, initial)
    job = _run(_prepare_without_process(monkeypatch, tmp_path, kitchen_finalize=True))
    assert job["status"] == "completed", job["items"]
    item, = job["items"]
    assert item["cooking_verdict"] == "ready" and item["has_reading"]
    assert item["needs_confirmation"] is disagree
    assert calls == ["audit", "read", "proof", "check", "check"]
    saved = policy.get_review_state(folder)
    assert saved["ai_review"]["status"] == "needs_review" and not saved["manual_completed"]
    assert item["corrected_items"] == ([] if disagree else ["ingredients:0", "steps:0"])
    if not disagree:
        assert saved["ai_corrections"]["steps:0"]["evidence"][0]["start"] == 0
        assert saved["ai_corrections"]["ingredients:0"]["correction"] == "鸡蛋 两个"
        assert len(list((tmp_path / ".ai-review" / "history").rglob("*.json"))) >= 3
    policy.set_ai_review_item_decision(folder, "steps:0", "needs_review", comment="实践后再看")
    assert not flow.needs_finalization(folder, revisit=True)
    assert policy.get_review_state(folder)["item_decisions"]["steps:0"]["comment"] == "实践后再看"


def test_failed_assessment_can_resume_and_skips_existing_stages(tmp_path, monkeypatch):
    folder = write_recipe(tmp_path)
    audit = _suspect(folder)
    calls = _mock(monkeypatch, lambda kind, _: suggestion() if kind == "read" else {}, audit)
    failed = _run(_prepare_without_process(monkeypatch, tmp_path, kitchen_finalize=True))
    assert failed["failed"] == 1 and calls == ["audit", "read", "proof", "check"]
    original_reading = policy.load_ai_review(folder)["reading_suggestion"]
    calls = _mock(monkeypatch, lambda *_: _decision(confidence=.6))
    retry = _run(runner.resume_ai_review_batch(tmp_path, failed["batch_id"], retry_failed=True))
    assert retry["status"] == "completed" and calls == ["check"]
    assert retry["items"][0]["cooking_verdict"] == "reference"
    assert policy.load_ai_review(folder)["reading_suggestion"] == original_reading


def test_protected_sources_and_mismatched_images_never_get_automatic_decisions(tmp_path, monkeypatch):
    folder = make_recipe(tmp_path)
    frames = flow._frames(folder, json.loads((folder / "recipe.json").read_text()))
    assert len(frames) == 1
    assert not flow._frames(folder, {"steps": [{"screenshot_path": "../images/step.jpg"}]})
    images = iter(["鸡蛋2个", "鸡蛋20个", "鸡蛋2个", "鸡蛋2个"])
    seen = []
    def transcribe(prompt, **kwargs):
        seen.append(kwargs)
        return json.dumps({"captions": [next(images)]})
    monkeypatch.setattr(llm, "_complete_prompt_with_codex_cli", transcribe)
    recipe = json.loads((folder / "recipe.json").read_text())
    assert not flow._captions(folder, recipe, {})
    captions = flow._captions(folder, recipe, {"codex_model": "configured", "codex_profile": "chosen"})
    assert captions[0]["sha256"] == file_sha256(folder / "images" / "step.jpg")
    assert seen[-1]["profile"] == "chosen" and seen[-1]["model"] == "configured"
    outcome = answer("uncertain")
    outcome["evidence"] = [{"text": "中火炒熟", "start": 0}]
    calls = _mock(monkeypatch, lambda *_: pytest.fail("不应整理分类不明的原稿"), outcome)
    result = _run(_prepare_without_process(monkeypatch, tmp_path, kitchen_finalize=True))
    assert result["items"][0]["classification"] == "uncertain"
    assert result["items"][0]["needs_confirmation"] and calls == ["audit"]
    assert not flow.needs_finalization(folder)


def test_official_task_creation_keeps_modes_separate(library):
    _, client, _, identity = library
    endpoint = ROOT + "/tasks"
    options = dict(kitchen_finalize=True, check_images=True, workers=2, provider="local")
    payload = dict(kind="review", create_only=True, recipe_ids=[identity], options=options)
    for invalid in (dict(workers=4), dict(reading=True), dict(check_images="false"), dict(kitchen_finalize=False)):
        assert client.post(endpoint, json={**payload, "options": {**options, **invalid}}).status_code == 400
    queued = client.post(endpoint, json=payload)
    assert queued.status_code == 200, queued.text
    detail = queued.json()
    assert detail["options"]["kitchen_finalize"] and detail["total"] == 1
    assert detail["kitchen"] == dict(ready=0, reference=0, corrected=0, pending=0)
    assert not client.get(endpoint + "?active_only=true").json()["items"]
    assert client.get(endpoint).json()["items"][0]["id"] == detail["id"]


def test_cli_screenshot_copies_are_ephemeral_and_never_part_of_job_state(monkeypatch):
    from types import SimpleNamespace
    paths = []
    def run(cmd, **options):
        path = Path(cmd[cmd.index("--image") + 1])
        paths.append(path)
        assert path.read_bytes() == b"synthetic" and path.parent == Path(cmd[cmd.index("--cd") + 1])
        assert "--ephemeral" in cmd and "read-only" in cmd
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text("ok")
        return SimpleNamespace(returncode=0, stderr="", stdout="")
    monkeypatch.setattr(llm, "subprocess", SimpleNamespace(run=run))
    monkeypatch.setattr(llm, "_codex_command", lambda: "test")
    assert llm._complete_prompt_with_codex_cli("模拟核对", frames=(("jpeg", b"synthetic"),)) == "ok"
    assert not paths[0].exists()


def test_rejected_proof_preserves_original_and_existing_review_no_partial_draft(tmp_path, monkeypatch):
    folder = write_recipe(tmp_path)
    audit = _suspect(folder)
    _mock(monkeypatch, lambda kind, _: suggestion(), audit, reject=True)
    failed = _run(_prepare_without_process(monkeypatch, tmp_path, kitchen_finalize=True))
    assert failed["failed"] == 1
    saved = policy.get_review_state(folder)
    assert saved["needs_confirmation"] and not saved["manual_completed"]
    assert "reading_suggestion" not in saved["ai_review"] and not saved["ai_corrections"]


def test_correcting_requires_unique_item_and_exact_positive_bound_evidence():
    assert not flow._changed_quantity("二十个", "20个")
    assert not flow._changed_quantity("一大勺", "1茶勺")
    assert not flow._changed_quantity("", "1克")
    assert flow._changed_quantity("十二克", "2克")
    assert flow._direct_quantity("盐", "2克", "这里用2克盐")
    assert not flow._direct_quantity("盐", "2克", "加12克盐")
    assert not flow._direct_quantity("盐", "2克", "盐和糖不要各放2克")
    assert not flow._direct_quantity("盐", "2克", "用盐，加糖2克")
    assert not flow._changed_step({"action":"煮15分钟"}, "煮2分钟", "煮12分钟")
    assert not flow._changed_step({"action":"小火收汁"}, "大火收汁", "不要大火收汁")
    assert flow._changed_step({"action":"小火收汁"}, "大火收汁", "最后大火收汁")


def test_proposal_must_not_crop_a_number_or_a_negation_from_quoted_evidence():
    key = "ingredients:0"
    original = {"ingredients": [{"name": "盐", "amount": "3克"}]}
    reading = {"ingredients": [["盐", "2克", [0]]], "lines": [{"text": "12克盐"}]}
    response = {"corrections": [dict(_proposal(key), quote="2克盐")]}
    assert not flow._proposals(response, {key}, original, reading)
    reading["lines"][0]["text"] = "不要2克盐"
    assert not flow._proposals(response, {key}, original, reading)
    reading["lines"][0]["text"] = "2克盐"
    assert key in flow._proposals(response, {key}, original, reading)
