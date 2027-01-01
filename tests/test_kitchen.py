"""Exercise only synthetic menus, through authenticated application endpoints."""
import json

import pytest
from fastapi.testclient import TestClient

from bili_recipe_notes import catalog
from bili_recipe_notes.storage import atomic_write_json
from test_admin_library import ROOT, library, make_recipe


def _join(client):
    join = client.post("/api/v1/join", json={"device_name": "体验检查"})
    assert join.status_code == 200, join.text
    return {"Authorization": "Bearer " + join.json()["access_token"]}


def test_owner_removal_restore_keeps_source_edition_preferences_and_sync(library, monkeypatch):
    from bili_recipe_notes.review_policy import AI_REVIEW_FILE_NAME, get_review_state, list_review_history
    from test_ai_correction_display import _prepare_reading

    app, client, folder, identity = library
    store = app.state.store
    headers = _join(client)
    _prepare_reading(folder, monkeypatch, notes=True)
    store.index_recipes()
    original = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file() and p.name != AI_REVIEW_FILE_NAME}
    previous = get_review_state(folder)["record"]
    path = ROOT + "/recipes/" + identity
    listing = ROOT + "/kitchen/removed"
    assert client.get(listing).json()["items"] == []
    initial = client.get(path + "/final").json()
    stale = store.current_revision()
    initial["document"]["title"] = "家里常做的蛋"
    assert client.put(path + "/final", json={"revision": initial["revision"], "document": initial["document"]}).is_success
    assert client.put(path + "/preference", json=dict(version=0, rating=4, wanted=True, owner=True)).is_success
    before = client.get("/api/v1/kitchen", headers=headers).json()
    revision = store.recipe_details([identity])[0]["menu_revision"]
    body = dict(menu_revision=revision, reason="回顾盘点")
    assert client.post(path + "/remove", json={**body, "menu_revision": stale}).status_code == 409
    assert client.post(path + "/remove", json={**body, "reason": "recipe"}).status_code == 422
    assert client.post(path + "/remove", json={**body, "manual_review": {}}).status_code == 422
    assert get_review_state(folder)["record"] == previous
    response = client.post(path + "/remove", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["visibility"]["hidden"] and result["visibility"]["published"] and not result["sync_warning"]
    assert result["visibility"]["classification"] == "non_recipe"
    assert list_review_history(folder)[0]["review"] == previous
    assert not get_review_state(folder)["manual_completed"]
    assert client.get(ROOT + "/recipes").json()["total"] == 0
    assert store.recipe_details([identity]) == []
    assert client.get(path + "/final").status_code == 404
    assert client.get("/api/v1/kitchen", params={"since": before["stamp"]}, headers=headers).json()["records"] == {}
    sync = dict(cursor=revision, operations=[], capabilities=["recipe"], prefer_summaries=True)
    delta = client.post("/api/v1/sync", headers=headers, json=sync).json()["changes"]
    assert len(delta) == 1 and delta[0]["payload"]["deleted_at"]
    assert store.index_recipes()["changed"] == 0
    removed = client.get(listing).json()["items"]
    assert removed == [dict(id=identity, title="家里常做的蛋", creator_name="测试厨房", reason="回顾盘点",
                            removed_at=result["removed_at"])]
    sync["cursor"] = store.current_revision()
    undo = dict(removed_at=result["removed_at"])
    assert client.post(path + "/restore", json={"removed_at": "过期"}).status_code == 409
    assert client.post(path + "/restore", json=undo).json()["visibility"]["visible"]
    assert client.get(listing).json()["items"] == []
    delta = client.post("/api/v1/sync", headers=headers, json=sync).json()["changes"][0]["payload"]
    assert delta["title"] == initial["document"]["title"] and "kitchen_removal" not in delta
    assert client.get("/api/v1/kitchen", headers=headers).json()["preferences"] == before["preferences"]
    assert get_review_state(folder)["ai_review"]["classification"] == previous["classification"]
    assert list_review_history(folder)[0]["event"] == "kitchen_restore"
    assert all(p.read_bytes() == content for p, content in original.items())
    # A delayed undo for the first removal cannot undo a subsequent owner decision.
    next_body = dict(menu_revision=store.current_revision(), reason="烹饪技巧")
    assert client.post(path + "/remove", json=next_body).json()["visibility"]["classification"] == "technique"
    assert client.post(path + "/restore", json=undo).status_code == 409


def test_removal_requires_owner_and_never_overwrites_decisions(library, monkeypatch):
    from bili_recipe_notes.review_policy import set_ai_review_classification, set_ai_review_visibility

    app, client, folder, identity = library
    store = app.state.store
    path = ROOT + "/recipes/" + identity
    body = dict(menu_revision=store.current_revision(), reason="广告推广")
    with TestClient(app, headers={"X-Admin-Request": "1"}) as guest:
        assert guest.post(path + "/remove", json=body).status_code == 401
        assert guest.post(path + "/restore", json={"removed_at": "x"}).status_code == 401
        assert guest.get(ROOT + "/kitchen/removed").status_code == 401
    assert client.post(path + "/remove", headers={"X-Admin-Request": ""}, json=body).status_code == 403
    set_ai_review_visibility(folder, "visible")
    assert client.post(path + "/remove", json=body).status_code == 409
    set_ai_review_visibility(folder, None)
    set_ai_review_classification(folder, "recipe", comment="赞助节目里有完整菜谱")
    assert client.post(path + "/remove", json=body).status_code == 409
    set_ai_review_classification(folder, None)
    with monkeypatch.context() as patch:
        patch.setattr(store, "index_recipes", lambda **kwargs: {"errors": ["重试"]})
        result = client.post(path + "/remove", json=body).json()
        assert result["sync_warning"] and result["visibility"]["hidden"]
    store.set_recipe_publications({identity: False})
    assert store.index_recipes(pending_only=True)["deleted"] == 1
    restored = client.post(path + "/restore", json={"removed_at": result["removed_at"]}).json()["visibility"]
    assert not restored["hidden"] and not restored["visible"] and not restored["published"]
    store.set_recipe_publications({identity: True})
    body["menu_revision"] = store.current_revision()
    result = client.post(path + "/remove", json=body).json()
    set_ai_review_classification(folder, "non_recipe", comment="另有审核决定")
    assert client.post(path + "/restore", json={"removed_at": result["removed_at"]}).status_code == 409
    assert store.index_recipes(pending_only=True)["changed"] == 0
    assert not client.get(ROOT + "/kitchen/removed").json()["items"]


def test_renaming_a_material_preserves_aligned_step_images_but_not_reordered_ones(library):
    app, client, folder, identity = library
    store = app.state.store
    path = ROOT + "/recipes/" + identity + "/final"
    source = folder / "recipe.json"
    raw = json.loads(source.read_bytes())
    raw.update(title="八带鱼红烧肉", ingredients=[{"name": "八带鱼", "amount": "两只"}])
    raw["steps"][0].update(title="处理八带鱼", action="八带鱼去牙", evidence="原片八带鱼")
    raw["steps"].append({"title": "炖肉", "action": "炖肉", "start_time": 2})
    atomic_write_json(source, raw)
    store.index_recipes(pending_only=True)
    before = source.read_bytes()
    frame = store.recipe_details([identity])[0]["steps"][0]["image_sha256"]
    state = client.get(path).json()
    state["document"]["title"] = "家常八带鱼红烧肉"
    state = client.put(path, json=dict(revision=state["revision"], document=state["document"])).json()
    modified = json.loads(json.dumps(state["document"], ensure_ascii=False).replace("八带鱼", "八爪鱼"))
    state = client.put(path, json=dict(revision=state["revision"], document=modified)).json()
    assert store.index_recipes()["changed"] == 0
    detail = store.recipe_details([identity])[0]
    assert detail["title"] == "家常八爪鱼红烧肉"
    assert detail["steps"][0]["image_sha256"] == frame
    assert detail["steps"][0]["action"] == "八爪鱼去牙" and "evidence" not in detail["steps"][0]
    assert source.read_bytes() == before
    raw["steps"].reverse()
    atomic_write_json(source, raw)
    store.index_recipes(pending_only=True)
    detail = store.recipe_details([identity])[0]
    assert "steps" in detail["kitchen_conflicts"]
    assert all("image_sha256" not in step for step in detail["steps"])


def test_preferences_scoped_versioned_and_hidden(library, monkeypatch):
    app, client, folder, identity = library
    store = app.state.store
    other = make_recipe(store.out_dir, "牛肉面", "BV1xx411c7mD")
    raw = json.loads((other / "recipe.json").read_bytes())
    atomic_write_json(other / "recipe.json", dict(raw, taste_rating=2))
    store.index_recipes(pending_only=True)
    headers = _join(client)
    url = "/api/v1/kitchen"
    assert client.get(url).status_code == 401
    state = client.get(url, headers=headers).json()
    assert state["owner"] and len(state["records"]) == 2
    assert [p["rating"] for p in state["preferences"].values()] == [2]
    assert client.get(url, headers=headers, params={"since": state["stamp"]}).json()["unchanged"]
    path = f"{url}/{identity}"
    body = dict(version=0, rating=5, wanted=True, owner=True)
    before = store.current_revision()
    for invalid in (-1, 6, "4", False):
        assert client.put(path, headers=headers, json=dict(body, rating=invalid)).status_code == 422
    for _ in range(2):
        assert client.put(path, headers=headers, json=body).json() == dict(version=1, rating=5, wanted=True)
    assert client.put(path, headers=headers, json=dict(body, rating=3)).status_code == 409
    assert store.current_revision() == before
    patch = client.get(url, headers=headers, params={"since": state["stamp"]}).json()
    assert patch["stamp"] != state["stamp"] and "records" not in patch
    assert patch["patch"] == {identity: dict(rating=5, wanted=True, version=1)}
    for indexed in (True, False):
        with monkeypatch.context() as patch:
            if not indexed:
                patch.setattr(catalog, "browse", lambda *args: None)
            items = client.get(ROOT + "/recipes?sort=rating").json()["items"]
            assert [r["preference"]["rating"] for r in items] == [5, 2]
            for q in ("rating=5", "rating=4%2B", "wanted=true"):
                assert [r["id"] for r in client.get(ROOT + "/recipes?" + q).json()["items"]] == [identity]
            assert not client.get(ROOT + "/recipes?rating=0").json()["total"]
    access = {"X-Access-Request": "1"}
    assert client.put("/api/access/settings", headers=access,
                      json={"ordering_enabled": True, "ordering_password_required": False}).status_code == 200
    # No admin cookie. Device identities never select the owner profile.
    with TestClient(app) as guest:
        assert guest.get(ROOT + f"/recipes/{identity}/final", headers={"X-Admin-Request": "1"}).status_code == 401
        assert guest.get(url, headers=headers).json()["preferences"] == {}
        assert guest.put(path, headers=headers, json=body).status_code == 409
        assert guest.put(path, headers=headers, json=dict(body, owner=False, rating=1)).status_code == 200
        assert guest.get(url, headers=_join(guest)).json()["preferences"] == {}
    assert client.get(url, headers=headers).json()["preferences"][identity]["rating"] == 5
    assert client.put(ROOT + f"/recipes/{identity}/preference", json=dict(body, version=1, rating=0)).status_code == 200
    assert client.get(ROOT + "/recipes?rating=0").json()["total"] == 1
    stamp = client.get(url, headers=headers).json()["stamp"]
    store.set_recipe_publications({identity: False})
    hidden = client.get(url, headers=headers, params={"since": stamp}).json()
    assert identity not in hidden["records"] and identity not in hidden["preferences"]
    assert client.put(path, headers=headers, json=body).status_code == 404
    store.set_recipe_publications({identity: True})
    shown = client.get(url, headers=headers, params={"since": hidden["stamp"]}).json()
    assert shown["records"][identity][2] == store.current_revision()
    assert shown["preferences"][identity]["wanted"]
    store.set_recipe_recommendations({identity: True})
    refreshed = client.get(url, headers=headers, params={"since": shown["stamp"]}).json()
    assert refreshed["records"][identity][2] == store.current_revision()
    assert refreshed["preferences"] == shown["preferences"]


def test_final_survives_reindex_with_conflicts_history_and_no_source_writes(library, monkeypatch):
    app, client, folder, identity = library
    store = app.state.store
    headers = _join(client)
    path = ROOT + f"/recipes/{identity}/final"
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    initial = client.get(path).json()
    source = initial["source"]
    edit = initial["document"]
    edit["title"] = "家里的番茄蛋"
    edit["ingredients"][0]["amount"] = "3个"
    edit["seasonings"].append(dict(name="白胡椒", amount="", stage="", note=""))
    edit["steps"][0]["action"] = "翻炒后盛出。"
    request = dict(revision=initial["revision"], document=edit)
    assert client.put(path, json={**request, "document": {**edit, "source_url": "evil"}}).status_code == 422
    old_revision = store.current_revision()
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise RuntimeError("interrupted")
        patch.setattr(catalog, "update_card", interrupted)
        assert client.put(path, json=request).status_code == 409
    assert store.current_revision() == old_revision and not client.get(path).json()["active"]
    result = client.put(path, json=request)
    assert result.status_code == 200, result.text
    first = result.json()
    assert first["version"] == 1 and first["active"] and first["source"] == source
    assert client.put(path, json=request).status_code == 409
    assert client.get(ROOT + "/recipes?q=白胡椒").json()["total"] == 1
    assert client.get(ROOT + f"/recipes/{identity}").json()["recipe"]["title"] == "番茄炒蛋"
    assert client.get(ROOT + f"/recipes/{identity}").json()["final_recipe"]["title"] == edit["title"]
    revision = store.current_revision()
    assert revision > old_revision
    assert store.index_recipes()["changed"] == 0
    assert store.current_revision() == revision
    detail = store.recipe_details([identity])[0]
    assert detail["ingredients"][0]["amount"] == "3个" and detail["steps"][0]["image_sha256"]
    delta = client.post("/api/v1/sync", headers=headers, json={
        "cursor": old_revision, "operations": [], "capabilities": ["recipe"], "prefer_summaries": True
    }).json()["changes"][0]["payload"]
    assert delta["kitchen_edition"] == 1 and delta["title"] == edit["title"] and delta["summary_only"]
    assert delta["seasonings"][0]["name"] == "白胡椒" and not delta["seasonings"][0]["amount"]
    assert before == {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    raw = json.loads((folder / "recipe.json").read_bytes())
    raw["ingredients"][0]["amount"] = "4个"
    raw["servings"] = "三人份"
    atomic_write_json(folder / "recipe.json", raw)
    assert store.index_recipes(pending_only=True)["changed"] == 1
    second = client.get(path).json()
    assert second["conflicts"] == ["ingredients"]
    assert second["document"]["ingredients"][0]["amount"] == "3个"
    assert second["document"]["servings"] == "三人份"
    assert client.put(path, json=dict(action="reset", revision=first["revision"])).status_code == 409
    store.set_recipe_publications({identity: False})
    reset = client.put(path, json=dict(action="reset", revision=second["revision"])).json()
    assert len(reset["history"]) == 1 and not reset["active"]
    assert reset["document"]["ingredients"][0]["amount"] == "4个"
    restored = client.put(path, json=dict(action="restore", restore_version=1, revision=reset["revision"])).json()
    assert restored["active"] and restored["document"]["ingredients"][0]["amount"] == "3个"
    assert not store.recipe_details([identity])
    store.set_recipe_publications({identity: True})
    assert store.recipe_details([identity])[0]["kitchen_edition"] == 3


def test_current_assessment_separate_from_menu_and_human_checks(library, monkeypatch):
    from test_ai_correction_display import _prepare_reading
    from bili_recipe_notes import ai_cooking_review as cooking
    from bili_recipe_notes.file_cache import file_sha256
    from bili_recipe_notes.review_policy import AI_REVIEW_FILE_NAME, set_ai_review_visibility

    app, client, folder, identity = library
    store = app.state.store
    headers = _join(client)
    _prepare_reading(folder, monkeypatch, notes=True)
    store.index_recipes()
    path = "/api/v1/kitchen"
    before = client.get(path, headers=headers).json()
    check = cooking.prepare_cooking_review(folder, review_sha256=file_sha256(folder / AI_REVIEW_FILE_NAME),
                                           edition="reading", verdict="ready")
    cooking.save_cooking_review(folder, check, provider="fixture")
    assert store.index_recipes(pending_only=True)["changed"] == 0
    after = client.get(path, headers=headers, params={"since": before["stamp"]}).json()
    assert after["records"][identity][0] == "ready" and after["records"][identity][3]
    assert "evidence" not in json.dumps(after)
    edit = client.get(ROOT + f"/recipes/{identity}/final").json()
    assert edit["source"]["title"] == "炒鸡蛋"
    edit["document"]["title"] = "自家炒蛋"
    target = folder / AI_REVIEW_FILE_NAME
    original = target.read_bytes()
    assert client.put(ROOT + f"/recipes/{identity}/final", json={
        "revision": edit["revision"], "document": edit["document"]}).status_code == 200
    assert target.read_bytes() == original
    set_ai_review_visibility(folder, "hidden")
    assert store.index_recipes(pending_only=True)["deleted"] == 1
    assert client.get(path, headers=headers).json()["records"] == {}
    assert client.get(ROOT + f"/recipes/{identity}/final").status_code == 404
    set_ai_review_visibility(folder, "visible")
    assert store.index_recipes(pending_only=True)["changed"] == 1
    assert store.recipe_details([identity])[0]["title"] == "自家炒蛋"


def test_personal_decision_cards_do_not_certify_the_original_or_reuse_stale_choices(library, monkeypatch):
    from test_ai_correction_display import _prepare_reading
    from bili_recipe_notes.review_policy import get_review_state, pending_item_ids

    app, client, folder, identity = library
    _prepare_reading(folder, monkeypatch)
    app.state.store.index_recipes()
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    queue = ROOT + "/kitchen/questions"
    answer = ROOT + f"/recipes/{identity}/choice"
    with TestClient(app) as guest:
        assert guest.get(queue, headers={"X-Admin-Request": "1"}).status_code == 401
    questions = client.get(queue).json()
    assert questions["counts"]["pending"] == 2 and questions["skipped"] == 0
    first = questions["first"]
    assert first["may_omit"] and "20个" in first["original"]
    assert first["may_adopt"] and "两个" in first["evidence"] and "两个" in first["final"]

    def decide(q, choice):
        return client.put(answer, json=dict(item=q["item"], revision=q["revision"], choice=choice))

    assert decide(first, "adopt").status_code == 200
    assert decide(first, "omit").status_code == 409
    step = client.get(queue).json()["first"]
    assert not step["may_omit"] and not step["may_adopt"]
    assert decide(step, "omit").status_code == 422
    assert decide(step, "defer").status_code == 200
    assert client.get(queue).json()["counts"] == dict(pending=0, classification=0, deferred=1, saved=1)
    saved = client.get(queue + "?bucket=saved").json()["first"]
    assert decide(saved, "reopen").status_code == 200
    current = client.get(queue).json()["first"]
    assert decide(current, "omit").json()["updated"]
    assert app.state.store.recipe_details([identity])[0]["ingredients"][0]["amount"] == ""
    assert client.get(queue).json()["counts"]["saved"] == 1
    assert client.get(ROOT + "/recipes?changes=edited").json()["total"] == 1
    assert client.get(ROOT + "/recipes?changes=conflict").json()["total"] == 0
    assert client.get(ROOT + "/kitchen/overview").json()["counts"]["edited"] == 1
    assert before == {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert pending_item_ids(get_review_state(folder)) == ["ingredients:0", "steps:0"]
    path = ROOT + f"/recipes/{identity}/final"
    editor = client.get(path).json()
    assert client.put(path, json=dict(action="reset", revision=editor["revision"])).status_code == 200
    assert client.get(queue).json()["counts"]["pending"] == 1
    atomic_write_json(folder / "transcript.json", [{"text": "来源已变化"}])
    assert not client.get(queue).json()["first"]
    assert decide(step, "keep").status_code == 409


def test_practice_counts_do_not_change_star_preference(library):
    app, client, folder, identity = library
    path = ROOT + f"/recipes/{identity}"
    assert client.put(path + "/preference", json=dict(version=0, rating=5, wanted=True, owner=True)).is_success
    assert client.post(path + "/practice", json={"notes": "炒久了", "cooked_on": "2026-12-20", "rating": 2}).is_success
    assert client.get(path).json()["preference"]["rating"] == 5
    result = client.get(ROOT + "/kitchen/overview").json()
    assert result["recent"][0]["notes"] == "炒久了"
    assert result["counts"]["favorites"] == result["counts"]["wanted"] == 1
    assert result["free_bytes"] > 0


def test_only_deferred_matching_material_is_moved_to_owner_history_after_edit(library, monkeypatch):
    from test_ai_correction_display import _prepare_reading

    app, client, folder, identity = library
    _prepare_reading(folder, monkeypatch)
    app.state.store.index_recipes()
    queue = ROOT + "/kitchen/questions"
    answer = ROOT + f"/recipes/{identity}/choice"
    path = ROOT + f"/recipes/{identity}/final"
    q = client.get(queue).json()["first"]
    assert client.put(answer, json=dict(item=q["item"], revision=q["revision"], choice="defer")).is_success
    editor = client.get(path).json()
    doc = editor["document"]
    doc["title"] = "实做炒蛋"
    first = client.put(path, json=dict(document=doc, revision=editor["revision"])).json()
    assert client.get(queue).json()["counts"]["deferred"] == 1
    doc["ingredients"][0]["amount"] = "3个"
    assert client.put(path, json=dict(document=doc, revision=first["revision"])).is_success
    assert client.get(queue).json()["counts"] == dict(pending=1, classification=0, deferred=0, saved=1)
    assert client.get(queue + "?bucket=saved").json()["first"]["choice"] == "edited"
    assert client.get(queue).json()["first"]["item"] == "steps:0"


def test_database_restore_reloads_preference_index_and_rejects_stale_mobile_edits(library, tmp_path):
    from bili_recipe_notes import database_backup

    app, client, folder, identity = library
    headers = _join(client)
    store = app.state.store
    assert store.database_path.is_relative_to(tmp_path)
    path = "/api/v1/kitchen"
    url = path + "/" + identity
    final = ROOT + f"/recipes/{identity}/final"
    state = client.get(final).json()
    state["document"]["title"] = "自己的做法"
    saved = client.put(final, json={"revision": state["revision"], "document": state["document"]}).json()
    before = client.get(path, headers=headers).json()
    body = dict(version=0, owner=True, rating=5, wanted=True, epoch=before["epoch"])
    assert client.put(url, headers=headers, json=body).status_code == 200
    good = client.get(path, headers=headers).json()
    snapshot = database_backup.backup_database(tmp_path, store.database_path)
    assert client.put(url, headers=headers, json=dict(body, version=1, rating=1)).status_code == 200
    assert client.put(final, json={"action": "reset", "revision": saved["revision"]}).status_code == 200
    database_backup.restore_database(tmp_path, snapshot.name)
    restored = client.get(path, headers=headers, params={"since": good["stamp"]}).json()
    assert restored["records"] == good["records"] and restored["stamp"] != good["stamp"]
    assert restored["preferences"][identity] == dict(version=1, wanted=True, rating=5)
    assert client.get(final).json()["document"]["title"] == "自己的做法"
    assert client.put(final, json={"action": "reset", "revision": saved["revision"]}).status_code == 409
    assert client.put(url, headers=headers, json=dict(body, version=1, rating=1)).status_code == 409
    assert client.put(url, headers=headers, json=dict(body, version=1, epoch=restored["epoch"], rating=3)).status_code == 200
    assert client.get(path, headers=headers, params={"since": restored["stamp"]}).json()["patch"][identity]["rating"] == 3
