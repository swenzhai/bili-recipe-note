from __future__ import annotations

import base64
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from bili_recipe_notes.mobile_api import create_app
from bili_recipe_notes.review_policy import review_content_fingerprint, set_ai_review_visibility

HEADERS = {"X-Admin-Request": "1"}
ROOT = "/api/admin/v1"


def make_recipe(root: Path, name: str = "番茄炒蛋", bvid: str = "BV13p411d7oQ") -> Path:
    folder = root / "测试厨房" / name
    (folder / "images").mkdir(parents=True)
    recipe = {
        "title": name, "source_url": f"https://www.bilibili.com/video/{bvid}", "creator_name": "测试厨房",
        "category": "家常菜", "cuisine": "家常", "ingredients": [{"name": "鸡蛋", "amount": "2个"}],
        "seasonings": [], "tools": ["炒锅"], "summary_tips": [], "uncertain_points": [],
        "steps": [{"title": "翻炒", "start_time": 0, "action": "中火炒熟", "screenshot_path": "images/step.jpg"}],
    }
    (folder / "recipe.json").write_text(json.dumps(recipe, ensure_ascii=False), encoding="utf-8")
    (folder / "transcript.json").write_text('[{"start":0,"text":"准备两个鸡蛋，中火炒熟。"}]', encoding="utf-8")
    (folder / "source.json").write_text('{"title":"赞助节目中的完整做菜教程"}', encoding="utf-8")
    (folder / "note.md").write_text("# 菜谱原始笔记\n保留字节", encoding="utf-8")
    (folder / "recipe.review.json").write_bytes(b'{"original":true}')
    Image.new("RGB", (800, 600), "orange").save(folder / "images" / "step.jpg")
    return folder


@pytest.fixture
def library(tmp_path, authorize_client):
    recipes = tmp_path / "data" / "recipes"
    folder = make_recipe(recipes)
    app = create_app(tmp_path, out_dir=recipes, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        client.headers.update(HEADERS)
        recipe_id = client.get(ROOT + "/recipes").json()["items"][0]["id"]
        yield app, client, folder, recipe_id


def test_browser_requests_require_same_origin_and_cannot_fall_through_to_spa(library):
    _, client, _, recipe_id = library
    assert client.get(ROOT + "/overview", headers={"X-Admin-Request": ""}).status_code == 403
    assert client.post(ROOT + "/recipes/publication", headers={"Origin": "https://untrusted.example"}, json={"ids": [recipe_id], "published": False}).status_code == 403
    assert client.get(ROOT + "/recipes", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get(ROOT + "/overview", headers={"Origin": "http://testserver"}).status_code == 200
    assert client.get(ROOT + "/recipes/missing").status_code == 404


@pytest.mark.parametrize("indexed", [True, False])
def test_octopus_search_preserves_spellings_and_excludes_ribbonfish(library, monkeypatch, indexed):
    from bili_recipe_notes import catalog

    app, client, _, _ = library
    store = app.state.store
    for index, name in enumerate(("八带鱼", "八爪鱼", "带鱼")):
        folder = make_recipe(store.out_dir, name + "红烧肉", f"BV1demoX{index:04}")
        source = folder / "recipe.json"
        original = json.loads(source.read_text())
        original["ingredients"] = [{"name": name}]
        source.write_text(json.dumps(original, ensure_ascii=False))
    store.index_recipes()
    if not indexed:
        monkeypatch.setattr(catalog, "browse", lambda *args: None)

    def titles(query):
        return {r["title"] for r in client.get(ROOT + "/recipes", params={"q": query}).json()["items"]}

    both = {"八带鱼红烧肉", "八爪鱼红烧肉"}
    for q in ("八带鱼红烧肉", "八爪鱼红烧肉", "章鱼", "八带 红烧肉"):
        assert titles(q) == both
    assert titles("带鱼") == {"带鱼红烧肉"}
    if indexed:
        assert titles("食材:八爪鱼") == both
        assert titles("红烧肉 -八带") == {"带鱼红烧肉"}


def test_sql_search_incremental_retry_and_shared_assets(library, monkeypatch):
    from bili_recipe_notes.storage import atomic_write_json

    app, client, folder, identity = library
    store = app.state.store
    other = make_recipe(store.out_dir, '土豆炒肉', 'BV1xx411c7mD')
    path = other / 'recipe.json'
    payload = json.loads(path.read_text())
    payload.update(ingredients=[{'name': '土豆'}], total_time='25分钟')
    atomic_write_json(path, payload)
    assert store.index_recipes(pending_only=True)['rebuilt'] == 1
    assert store.index_recipes(pending_only=True)['idle']
    monkeypatch.setattr(store, 'list_management_cards', lambda: pytest.fail('must use SQL'))
    assert client.get(ROOT + '/overview').json()['counts']['total'] == 2
    for query in ('西红柿 鸡蛋 -土豆', '食材:洋芋 30分钟以内', '作者:测试厨房 马铃薯', '中火炒熟 -番茄'):
        assert client.get(ROOT + '/recipes', params={'q': query}).json()['total'] == 1
    store.set_recipe_publications({identity: False})
    digest = hashlib.sha256((folder / 'images/step.jpg').read_bytes()).hexdigest()
    set_ai_review_visibility(folder, 'hidden')
    assert store.index_recipes(pending_only=True)['deleted'] == 1
    assert store.asset_path(digest)[0] == other / 'images/step.jpg'
    assert client.get(ROOT + '/overview').json()['counts']['hidden'] == 1
    set_ai_review_visibility(folder, 'visible')
    store.index_recipes(pending_only=True)
    assert client.get(ROOT + '/recipes?published=false').json()['items'][0]['id'] == identity
    atomic_write_json(path, {})
    assert store.index_recipes(pending_only=True)['errors']
    assert client.get(ROOT + '/recipes?q=土豆').json()['total'] == 1
    path.write_text(json.dumps({**payload, 'title': '青椒肉丝'}))
    assert store.index_recipes(pending_only=True)['changed'] == 1
    assert client.get(ROOT + '/recipes?q=青椒').json()['total'] == 1


def test_catalog_search_after_compaction_and_rebuild(library):
    from bili_recipe_notes.catalog import has_search

    app, client, folder, _ = library
    store = app.state.store
    make_recipe(store.out_dir, '南瓜粥', 'BV1xx411c7mD')
    store.index_recipes()
    (folder / 'recipe.json').unlink()
    assert store.index_recipes()['deleted'] == 1
    with store._connect() as connection:
        connection.execute('VACUUM')
        assert client.get(ROOT + '/recipes?q=南瓜').json()['total'] == 1
        assert client.get(ROOT + '/recipes', params={'q': '条件 ' * 33}).status_code == 422
        if not has_search(connection):
            return
        connection.execute('DELETE FROM recipe_search')
    assert client.get(ROOT + '/recipes?q=南瓜').json()['total'] == 0
    assert client.post(ROOT + '/settings/maintenance/reindex').json()['queued']
    assert store.index_recipes(pending_only=True)['changed'] == 0
    assert client.get(ROOT + '/recipes?q=南瓜').json()['total'] == 1


def test_mobile_variants_summary_delta_and_screening(library):
    app, client, folder, identity = library
    store = app.state.store
    credential = store.issue_pairing_credential('http://192.168.1.2:8765')
    device = store.pair_device(credential.pairing_token, 'phone')
    headers = {'Authorization': f"Bearer {device['access_token']}"}
    cursor = store.current_revision()
    store.set_recipe_recommendations({identity: True})
    result = store.sync(device['device_id'], cursor, [], ['recipe'], prefer_summaries=True)
    payload = result['changes'][0]['payload']
    assert payload['summary_only'] and 'steps' not in payload
    assert payload['menu_revision'] == store.recipe_details([identity])[0]['menu_revision']
    assert store.sync(device['device_id'], cursor, [], ['recipe'])['changes'][0]['payload']['steps']
    original = (folder / 'images/step.jpg').read_bytes()
    url = '/api/v1/assets/' + hashlib.sha256(original).hexdigest()
    for size in (320, 800):
        response = client.get(url, params={'size': size}, headers=headers)
        assert response.status_code == 200, response.text
        assert Image.open(io.BytesIO(response.content)).width == size
    assert client.get(url, headers=headers).content == original
    assert client.get(url + '?size=999', headers=headers).status_code == 422
    route = '/api/v1/recipes/screen'
    assert client.post(route, json={'avoid': '西红柿'}, headers=headers).json()['items'] == []
    assert client.post(route, json={'avoid': '牛奶'}, headers=headers).json()['items'] == [[identity, payload['menu_revision']]]
    store.set_recipe_publications({identity: False})
    assert client.post(route, json={'avoid': '牛奶'}, headers=headers).json()['items'] == []
    assert client.get(ROOT + "/not-a-route").status_code == 404


def test_reading_detail_uses_same_indexed_version_as_menu_and_preserves_original(library, monkeypatch):
    from bili_recipe_notes import ai_review, reading_review
    from test_ai_review import answer, mock_answer
    from test_reading_review import suggestion

    app, client, folder, recipe_id = library
    store = app.state.store
    store.set_recipe_publications({recipe_id: False})
    original = (folder / 'recipe.json').read_bytes()
    audit = answer()
    audit['item_checks'].pop(1)
    mock_answer(monkeypatch, audit)
    ai_review.review_recipe(folder)
    content = {**suggestion(), 'seasonings': [], 'steps': [['炒制', '中火炒熟。', [0]]]}
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **options: json.dumps(content))
    reading_review.suggest_reading(folder, provider='local')
    assert store.index_recipes()['changed'] == 1
    assert store.index_recipes()['changed'] == 0
    assert store.list_management_cards()[0]['title'] == '炒鸡蛋'
    assert store.list_indexed_recipes()[0]['title'] == '炒鸡蛋'
    assert store.list_recipe_cover_reviews()[0]['steps'][0]['title'] == '翻炒'
    detail = client.get(ROOT + f'/recipes/{recipe_id}').json()
    assert detail['recipe']['title'] == '番茄炒蛋'
    assert detail['reading_recipe']['title'] == '炒鸡蛋'
    assert (folder / 'recipe.json').read_bytes() == original
    (folder / 'transcript.json').write_text('[]')
    assert store.index_recipes()['changed'] == 1
    assert store.list_management_cards()[0]['title'] == '番茄炒蛋'
    assert not store.list_indexed_recipes()[0]['published']
    assert client.get(ROOT + f'/recipes/{recipe_id}').json()['reading_recipe'] is None


def test_browse_is_readonly_uses_index_and_renders_safe_media(library, monkeypatch):
    app, client, folder, recipe_id = library
    before = {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    monkeypatch.setattr(app.state.store, "index_recipes", lambda: pytest.fail("Browsing must not rescan the library"))
    response = client.get(ROOT + "/recipes?q=鸡蛋&page_size=1")
    assert response.status_code == 200
    assert response.json()["total"] == 1
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    assert detail["recipe"]["title"] == "番茄炒蛋"
    assert detail["transcript"][0]["text"] == "准备两个鸡蛋，中火炒熟。"
    assert detail["step_images"][0]["index"] == 0
    preview = detail["step_images"][0]
    assert preview["sha256"] == hashlib.sha256(client.get(preview["url"]).content).hexdigest()
    assert client.get(detail["cover_url"], headers={"X-Admin-Request": ""}).status_code == 200
    assert client.get(ROOT + f"/recipes/{recipe_id}/media/step-999").status_code == 404
    assert client.get(ROOT + "/overview").json()["counts"]["total"] == 1
    assert {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before


def test_cold_browse_uses_committed_cards_while_new_scan_is_blocked(library, monkeypatch):
    app, client, folder, recipe_id = library
    store = app.state.store
    store._recipe_candidates.clear()
    store.set_recipe_publications({recipe_id: False})
    started, release = Event(), Event()
    build = store._candidate_for_folder

    def paused(path):
        started.set()
        assert release.wait(10)
        return build(path)

    def unexpected(*args, **kwargs):
        pytest.fail("Card requests must not rebuild the catalog, review evidence or decode images")

    monkeypatch.setattr(store, "_candidate_for_folder", paused)
    monkeypatch.setattr(store, "list_management_recipes", unexpected)
    monkeypatch.setattr("bili_recipe_notes.admin_library.get_review_state", unexpected)
    monkeypatch.setattr("bili_recipe_notes.admin_library._cover_path", unexpected)
    set_ai_review_visibility(folder, "hidden")
    with ThreadPoolExecutor() as pool:
        scan = pool.submit(store.index_recipes)
        try:
            assert started.wait(5)
            overview = client.get(ROOT + "/overview").json()
            assert overview["counts"]["published"] == 0
            assert overview["counts"]["review_pending"] == 1
            page = client.get(ROOT + "/recipes?q=鸡蛋&published=false&review_status=pending").json()
            assert page["items"] == overview["recent"]
            assert page["items"][0]["id"] == recipe_id
            assert page["items"][0]["cover_url"]
        finally:
            release.set()
        assert not scan.result()["errors"]
    assert not client.get(ROOT + "/overview").json()["recent"]
    assert client.get(ROOT + "/recipes").json()["total"] == 0
    assert client.get(ROOT + "/recipes?visibility=hidden").json()["items"][0]["id"] == recipe_id


def test_legacy_menu_checks_only_the_requested_page_before_first_card_scan(library, monkeypatch):
    app, client, _, _ = library
    store = app.state.store
    make_recipe(store.out_dir, "另一道菜", "BV1xx411c7mD")
    assert store.index_recipes()["indexed"] == 2
    with store._write_connection() as connection:
        connection.execute("DELETE FROM admin_recipe_cards")
    store._recipe_candidates.clear()
    calls = []

    def review(folder):
        calls.append(folder)
        return {"manual_completed": False, "needs_confirmation": True}

    monkeypatch.setattr("bili_recipe_notes.admin_library.get_review_state", review)
    page = client.get(ROOT + "/recipes?page_size=1&page=2").json()
    assert page["total"] == 2 and len(page["items"]) == len(calls) == 1
    assert client.get(ROOT + "/overview").json()["counts"]["review_pending"] is None
    assert store.index_recipes()["changed"] == 0
    assert client.get(ROOT + "/overview").json()["counts"]["review_pending"] == 2


def test_quality_filter_recomputes_corrupt_report_read_only(library):
    _, client, folder, recipe_id = library
    path = folder / 'quality.json'
    path.write_bytes(b'{"score":600}')
    detail = client.get(ROOT + f'/recipes/{recipe_id}').json()
    score = detail['quality']['score']
    assert 0 <= score <= 100
    assert client.get(ROOT + '/recipes').json()['items'][0]['quality_score'] == score
    path.write_bytes(b'{"score":90,"issues":[],"summary":"ok"}')
    assert client.get(ROOT + '/recipes?quality=high').json()['total'] == 1
    (folder / 'transcript.json').write_bytes(b'[]')
    assert client.get(ROOT + '/recipes?quality=medium').json()['items'][0]['quality_score'] == 80
    assert client.get(ROOT + '/recipes?quality=high').json()['total'] == 0
    assert path.read_bytes() == b'{"score":90,"issues":[],"summary":"ok"}'


def test_hidden_on_first_scan_can_be_found_and_restored_without_publishing(tmp_path, authorize_client):
    root = tmp_path / "data" / "recipes"
    folder = make_recipe(root)
    set_ai_review_visibility(folder, "hidden")
    app = create_app(tmp_path, out_dir=root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        client.headers.update(HEADERS)
        app.state.store._recipe_candidates.clear()
        assert not client.get(ROOT + "/recipes").json()["items"]
        hidden = client.get(ROOT + "/recipes?visibility=hidden").json()["items"]
        assert len(hidden) == 1
        recipe_id = hidden[0]["id"]
        detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
        restored = client.post(ROOT + f"/recipes/{recipe_id}/review", json={"action": "visibility", "visibility": "visible", "content_fingerprint": detail["review"]["content_fingerprint"]})
        assert restored.status_code == 200
        assert client.get(ROOT + "/recipes").json()["items"][0]["hidden"] is False
        assert client.post(ROOT + "/recipes/publication", json={"ids": [recipe_id], "published": False}).status_code == 200
        for visibility in ("hidden", "visible"):
            assert client.post(ROOT + f"/recipes/{recipe_id}/review", json={"action": "visibility", "visibility": visibility, "content_fingerprint": detail["review"]["content_fingerprint"]}).status_code == 200
        assert client.get(ROOT + "/recipes").json()["items"][0]["published"] is False


def test_manual_review_requires_evidence_and_preserves_originals(library):
    _, client, folder, recipe_id = library
    originals = {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    endpoint = ROOT + f"/recipes/{recipe_id}/review"
    payload = {"content_fingerprint": detail["review"]["content_fingerprint"]}
    assert client.post(endpoint, json={**payload, "action": "classification", "classification": "recipe"}).status_code == 200
    assert client.post(endpoint, json={**payload, "action": "complete"}).status_code == 422
    assert client.post(endpoint, json={**payload, "action": "item", "item_id": "ingredients:0", "verdict": "supported"}).status_code == 422
    assert client.post(endpoint, json={**payload, "action": "item", "item_id": "ingredients:0", "verdict": "supported", "evidence": [{"text": "伪造引用"}]}).status_code == 422
    for item_id in ("ingredients:0", "steps:0"):
        response = client.post(endpoint, json={**payload, "action": "item", "item_id": item_id, "verdict": "supported", "evidence": [{"text": "准备两个鸡蛋，中火炒熟。", "start": 0}]})
        assert response.status_code == 200, response.text
    assert client.post(endpoint, json={**payload, "action": "complete"}).json()["review"]["manual_completed"]
    assert client.get(ROOT + f"/recipes/{recipe_id}/review-history").json()["items"]
    for relative, content in originals.items():
        assert (folder / relative).read_bytes() == content
    (folder / "transcript.json").write_text('[{"text":"已经变更"}]')
    assert client.post(endpoint, json={**payload, "action": "complete"}).status_code == 409


def test_edit_conflicts_backups_and_atomic_note_revision(library):
    _, client, folder, recipe_id = library
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    original = (folder / "recipe.json").read_bytes()
    response = client.put(ROOT + f"/recipes/{recipe_id}", json={"revision": detail["revision"], "recipe": {"title": "滑炒鸡蛋"}, "regenerate_note": True})
    assert response.status_code == 200, response.text
    assert response.json()["recipe"]["title"] == "滑炒鸡蛋"
    assert (folder / "recipe.json.bak").read_bytes() == original
    assert "滑炒鸡蛋" in (folder / "note.md").read_text()
    assert client.put(ROOT + f"/recipes/{recipe_id}", json={"revision": detail["revision"], "recipe": {"title": "旧页面覆盖"}}).status_code == 409
    latest = response.json()["revision"]
    (folder / "note.md").write_text("用户已手工修改笔记")
    assert client.put(ROOT + f"/recipes/{recipe_id}", json={"revision": latest, "recipe": {}, "note": "过期正文"}).status_code == 409


def test_upload_crop_confirm_and_stale_candidates(library):
    _, client, folder, recipe_id = library
    original = (folder / "recipe.json").read_bytes()
    image = io.BytesIO()
    Image.new("RGB", (1000, 800), "red").save(image, format="PNG")
    response = client.post(ROOT + f"/recipes/{recipe_id}/cover-upload", json={"content": base64.b64encode(image.getvalue()).decode()})
    assert response.status_code == 200, response.text
    assert (folder / "recipe.json").read_bytes() == original
    candidate = response.json()
    assert client.get(candidate["url"]).status_code == 200
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    saved = client.post(ROOT + f"/recipes/{recipe_id}/cover", json={"revision": detail["revision"], "source": "candidate-" + candidate["id"], "crop": {"left": 100, "top": 100, "width": 800, "height": 600}})
    assert saved.status_code == 200, saved.text
    recipe = saved.json()["recipe"]
    assert recipe["cover_image_status"] == "manual_crop"
    assert recipe["cover_crop_box"]["left"] == 100
    assert Image.open(folder / "images" / "cover.jpg").size == (800, 600)
    (folder / "transcript.json").write_text('[{"text":"全新来源内容"}]')
    assert not client.get(ROOT + f"/recipes/{recipe_id}/cover-candidates").json()["items"]
    assert client.post(ROOT + f"/recipes/{recipe_id}/cover", json={"revision": saved.json()["revision"], "source": "candidate-" + candidate["id"]}).status_code == 409


def test_media_symlink_cannot_read_outside_library(library, tmp_path):
    _, client, folder, recipe_id = library
    outside = tmp_path / "private.txt"
    outside.write_text("not an image")
    (folder / "images" / "step.jpg").unlink()
    (folder / "images" / "step.jpg").symlink_to(outside)
    response = client.get(ROOT + f"/recipes/{recipe_id}/media/step-0")
    assert response.status_code == 400
    assert "not an image" not in response.text


def test_unavailable_cover_does_not_fall_back_to_steps_or_remain_pending(library):
    _, client, _, recipe_id = library
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    response = client.post(ROOT + f"/recipes/{recipe_id}/cover", json={"revision": detail["revision"], "source": "unavailable"})
    assert response.status_code == 200, response.text
    assert response.json()["cover_url"] is None
    assert client.get(ROOT + "/overview").json()["counts"]["cover_pending"] == 0
    assert client.get(ROOT + "/recipes?cover_status=confirmed").json()["total"] == 1
    assert client.get(ROOT + "/recipes?cover_status=pending").json()["total"] == 0
    assert client.get(ROOT + f"/recipes/{recipe_id}/media/cover").status_code == 404


def test_video_capture_rejects_source_changes_during_download(library, monkeypatch):
    from bili_recipe_notes import admin_library
    from bili_recipe_notes.screenshot import ScreenshotCandidate
    app, client, folder, recipe_id = library
    def capture(*args, **kwargs):
        (folder / "source.json").write_text('{"title":"已经切换到另一部视频"}')
        return ScreenshotCandidate(timestamp=2, score=1, content=(folder / "images" / "step.jpg").read_bytes())
    monkeypatch.setattr(admin_library, "capture_recipe_cover_candidate", capture)
    response = client.post(ROOT + f"/recipes/{recipe_id}/cover-candidates", json={"timestamp": 2})
    assert response.status_code == 409
    assert not list(app.state.store.out_dir.glob(".admin/cover-candidates/**/*.jpg"))


def test_card_thumbnail_preserves_original_and_invalidates_after_replacement(library, monkeypatch):
    _, client, folder, recipe_id = library
    path = folder / "images" / "step.jpg"
    original = path.read_bytes()
    monkeypatch.setattr("bili_recipe_notes.admin_library.fingerprint_is_stable", lambda stamp: True)
    url = client.get(ROOT + "/recipes").json()["items"][0]["cover_url"]
    assert url == client.get(ROOT + "/overview").json()["recent"][0]["cover_url"]
    thumbnail = client.get(url, headers={"X-Admin-Request": ""})
    assert thumbnail.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(thumbnail.content)).size == (640, 480)
    assert client.get(ROOT + f"/recipes/{recipe_id}/media/cover").content == path.read_bytes() == original
    Image.new("RGB", (800, 600), "green").save(path)
    assert client.get(url).content != thumbnail.content
    path.write_bytes(b"invalid image")
    assert client.get(url).status_code == 404


def test_media_lookup_does_not_materialize_whole_catalog(library, monkeypatch):
    app, client, _, recipe_id = library
    monkeypatch.setattr(app.state.store, "list_management_recipes", lambda: pytest.fail("A single thumbnail should not load the full catalog"))
    assert client.get(ROOT + f"/recipes/{recipe_id}/media/step-0").status_code == 200


@pytest.mark.parametrize("operation", ["edit", "cover", "review"])
def test_saved_changes_survive_index_failure_without_false_save_error(library, monkeypatch, operation):
    app, client, folder, recipe_id = library
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    def unavailable():
        raise OSError("temporary index failure")
    monkeypatch.setattr(app.state.store, "index_recipes", unavailable)
    if operation == "edit":
        response = client.put(ROOT + f"/recipes/{recipe_id}", json={"revision": detail["revision"], "recipe": {"title": "已保存的菜名"}})
        assert json.loads((folder / "recipe.json").read_text())["title"] == "已保存的菜名"
    elif operation == "cover":
        response = client.post(ROOT + f"/recipes/{recipe_id}/cover", json={"revision": detail["revision"], "source": "unavailable"})
        assert json.loads((folder / "recipe.json").read_text())["cover_image_status"] == "no_suitable"
    else:
        response = client.post(ROOT + f"/recipes/{recipe_id}/review", json={"action": "visibility", "visibility": "hidden", "content_fingerprint": detail["review"]["content_fingerprint"]})
        assert json.loads((folder / "recipe.ai-review.json").read_text())["visibility_override"] == "hidden"
    assert response.status_code == 200, response.text
    assert "已保存" in response.json()["sync_warning"]


def test_publication_batch_reads_catalog_once(library, monkeypatch):
    app, client, _, recipe_id = library
    original = app.state.store.list_management_cards
    calls = []
    def catalog():
        calls.append(True)
        return original()
    monkeypatch.setattr(app.state.store, "list_management_cards", catalog)
    monkeypatch.setattr(app.state.store, "list_management_recipes", lambda: pytest.fail("publication only needs cards"))
    response = client.post(ROOT + "/recipes/publication", json={"ids": [recipe_id, recipe_id], "published": False})
    assert response.status_code == 200
    assert len(calls) == 1


def test_archive_rejects_unseen_edits(library, monkeypatch):
    from bili_recipe_notes import admin_library
    _, client, folder, recipe_id = library
    version = client.get(ROOT + f"/recipes/{recipe_id}").json()["revision"]
    (folder / "note.md").write_text("另一位用户修改的笔记")
    monkeypatch.setattr(admin_library, "archive_recipe_to_obsidian", lambda *args, **kwargs: pytest.fail("stale draft must not archive"))
    assert client.post(ROOT + f"/recipes/{recipe_id}/archive", json={"revision": version}).status_code == 409


def synthetic_uncertain_frame(app, folder):
    from bili_recipe_notes.frame_selection_service import SCHEMA_VERSION, SELECTION_STRATEGY_VERSION

    root = app.state.store.out_dir
    selection = root / ".frame-selection"
    run = selection / "runs" / "synthetic-needs-review"
    run.mkdir(parents=True)
    image = run / "original.png"
    Image.new("RGB", (1000, 800), "red").save(image)
    relative = folder.relative_to(root).as_posix()
    manifest = {
        "schema_version": SCHEMA_VERSION, "selection_strategy_version": SELECTION_STRATEGY_VERSION,
        "status": "needs_review", "folder": relative, "fingerprint": review_content_fingerprint(folder),
        "title": "番茄炒蛋", "source_url": "https://www.bilibili.com/video/BV13p411d7oQ",
        "reason": "完成状态尚需人工核对", "generated_at": "2026-10-07T00:00:00Z", "run_id": "synthetic-needs-review",
        "image_path": image.relative_to(selection).as_posix(), "timestamp": 188.4, "dimensions": [1000, 800],
        "result_path": "runs/synthetic-needs-review/result.json", "stdout_path": "runs/synthetic-needs-review/stdout.log",
        "stderr_path": "runs/synthetic-needs-review/stderr.log",
    }
    candidates = selection / "candidates"
    candidates.mkdir()
    path = candidates / (hashlib.sha256(relative.encode()).hexdigest()[:32] + ".json")
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path, image


def test_uncertain_ai_frame_is_readable_but_only_explicit_crop_changes_cover(library):
    app, client, folder, recipe_id = library
    manifest_path, image_path = synthetic_uncertain_frame(app, folder)
    candidate_bytes = manifest_path.read_bytes()
    image_bytes = image_path.read_bytes()
    assert client.post(ROOT + "/recipes/publication", json={"ids": [recipe_id], "published": False}).status_code == 200
    set_ai_review_visibility(folder, "visible")
    originals = {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    candidate = detail["frame_candidate"]
    assert candidate["status"] == "needs_review" and candidate["timestamp"] == 188.4
    assert candidate["candidate_revision"] and candidate["dimensions"] == [1000, 800]
    response = client.get(candidate["url"])
    assert response.status_code == 200 and response.content == image_bytes
    assert response.headers["content-type"] == "image/png"
    assert {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()} == originals
    endpoint = ROOT + f"/recipes/{recipe_id}/cover"
    request = {"revision": detail["revision"], "source": "ai", "crop": {"left": 100, "top": 100, "width": 800, "height": 600}}
    assert client.post(endpoint, json=request).status_code == 409
    assert (folder / "recipe.json").read_bytes() == originals[Path("recipe.json")]

    saved = client.post(endpoint, json={**request, "candidate_revision": candidate["candidate_revision"]})
    assert saved.status_code == 200, saved.text
    value = saved.json()
    assert value["recipe"]["cover_image_status"] == "manual_crop"
    assert value["recipe"]["cover_image_time"] == 188.4
    assert value["recipe"]["cover_crop_box"] == {"left": 100, "top": 100, "width": 800, "height": 600}
    assert Image.open(folder / "images" / "cover.jpg").size == (800, 600)
    assert value["visibility"]["published"] is False and value["visibility"]["content_visible"] is True
    for relative, contents in originals.items():
        if relative != Path("recipe.json"):
            assert (folder / relative).read_bytes() == contents
    assert manifest_path.read_bytes() == candidate_bytes and image_path.read_bytes() == image_bytes


@pytest.mark.parametrize("expire", ["transcript", "strategy"])
def test_expired_uncertain_frame_cannot_be_viewed_or_confirmed(library, expire):
    app, client, folder, recipe_id = library
    manifest_path, image_path = synthetic_uncertain_frame(app, folder)
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    if expire == "transcript":
        (folder / "transcript.json").write_text('[{"start":0,"text":"来源字幕已修改"}]', encoding="utf-8")
    else:
        manifest = json.loads(manifest_path.read_text())
        manifest["selection_strategy_version"] -= 1
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    originals = {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    fresh = client.get(ROOT + f"/recipes/{recipe_id}").json()
    assert fresh["frame_candidate"]["status"] == "stale"
    assert "url" not in fresh["frame_candidate"] and "candidate_revision" not in fresh["frame_candidate"]
    assert client.get(detail["frame_candidate"]["url"]).status_code == 404
    response = client.post(ROOT + f"/recipes/{recipe_id}/cover", json={
        "revision": fresh["revision"], "source": "ai", "candidate_revision": detail["frame_candidate"]["candidate_revision"],
    })
    assert response.status_code == 409 and "已失效" in response.json()["detail"]
    assert {path.relative_to(folder): path.read_bytes() for path in folder.rglob("*") if path.is_file()} == originals
    assert image_path.is_file()


@pytest.mark.parametrize("status", ["ok", "needs_review"])
def test_ai_candidate_replacement_requires_refresh_even_with_same_pixels(library, monkeypatch, status):
    from bili_recipe_notes import admin_library
    app, client, folder, recipe_id = library
    directory = app.state.store.out_dir / ".frame-selection" / "synthetic"
    directory.mkdir(parents=True)
    image = directory / "one.png"
    Image.new("RGB", (800, 600), "red").save(image)
    current = {"status": status, "image_path": str(image), "run_id": "one", "timestamp": 2, "reason": "fake"}
    monkeypatch.setattr(admin_library, "load_frame_candidate", lambda *args, **kwargs: dict(current))
    detail = client.get(ROOT + f"/recipes/{recipe_id}").json()
    original = (folder / "recipe.json").read_bytes()
    current["run_id"] = "two"
    response = client.post(ROOT + f"/recipes/{recipe_id}/cover", json={"revision": detail["revision"], "source": "ai", "candidate_revision": detail["frame_candidate"]["candidate_revision"]})
    assert response.status_code == 409
    assert (folder / "recipe.json").read_bytes() == original


def test_generated_candidate_confirmation_keeps_synthetic_provenance(library):
    app, client, folder, recipe_id = library
    path, _ = synthetic_uncertain_frame(app, folder)
    manifest=json.loads(path.read_text())
    manifest.update(source_type='generated', synthetic=True, timestamp=None, time_ranges=None)
    path.write_text(json.dumps(manifest))
    detail=client.get(ROOT+f'/recipes/{recipe_id}').json()
    candidate=detail['frame_candidate']
    assert candidate['source_type']=='generated' and candidate['timestamp'] is None
    response=client.post(ROOT+f'/recipes/{recipe_id}/cover',json={
        'revision':detail['revision'],'source':'ai','candidate_revision':candidate['candidate_revision']})
    assert response.status_code==200, response.text
    value=json.loads((folder/'recipe.json').read_text())
    assert value['cover_source_kind']=='ai_generated'
    assert '非实拍' in value['cover_source_label']
    assert value['cover_source_url'] is None
    assert value['cover_image_time'] is None


def test_automatic_generated_cover_and_manual_priority(library):
    from bili_recipe_notes.cover_policy import automatic_cover
    from bili_recipe_notes.admin_library import _cover_path
    app, client, folder, recipe_id = library
    path, image = synthetic_uncertain_frame(app, folder)
    manifest=json.loads(path.read_text())
    manifest.update(source_type='generated',synthetic=True,timestamp=None,time_ranges=None)
    path.write_text(json.dumps(manifest))
    recipe=json.loads((folder/'recipe.json').read_text())
    assert automatic_cover(folder)['source_type']=='generated'
    assert _cover_path(folder,recipe)==image
    recipe.update(cover_image_status='uploaded',cover_image_path='images/step.jpg')
    assert _cover_path(folder,recipe)==folder/'images/step.jpg'
    payload=json.loads((folder/'recipe.json').read_text())
    assets=app.state.store._assets_for_recipe(folder,payload,recipe_id)
    assert assets[0]['kind']=='recipe_cover'
    assert payload['cover_source_kind']=='ai_generated'
    manifest['fingerprint']='expired';path.write_text(json.dumps(manifest))
    assert automatic_cover(folder) is None


def test_cover_cache_invalidates_on_candidate_add_remove_and_source_priority(library):
    app, _, folder, _ = library
    store=app.state.store
    before,_=store._candidate_for_folder(folder)
    path,image=synthetic_uncertain_frame(app,folder)
    manifest=json.loads(path.read_text())
    manifest.update(source_type='generated',timestamp=None,time_ranges=None)
    path.write_text(json.dumps(manifest))
    generated,_=store._candidate_for_folder(folder)
    assert generated.payload['cover_source_kind']=='ai_generated'
    assert generated.content_hash != before.content_hash
    # A good source frame wins even if a newer generated candidate exists.
    from bili_recipe_notes.cover_policy import automatic_cover
    # Use the actual folder-key directory watched by the policy.
    historical=path.parent.parent/'runs'/path.stem/'source'/'candidate.json'
    historical.parent.mkdir(parents=True)
    historical.write_text(json.dumps({**manifest,'source_type':'video','status':'ok','timestamp':2.0}))
    assert automatic_cover(folder)['source_type']=='video'
    historical.unlink()
    image.unlink()
    recovered,_=store._candidate_for_folder(folder)
    assert not recovered.payload.get('cover_image_sha256')
    assert recovered.content_hash != generated.content_hash


@pytest.mark.parametrize("indexed", [True, False])
def test_pending_queue_does_not_conflate_ai_review_with_manual_confirmation(library, indexed, monkeypatch):
    from bili_recipe_notes import ai_review, catalog

    app, client, folder, _ = library
    store = app.state.store
    make_recipe(store.out_dir, '待核对', 'BV1xx411c7mD')
    decision = dict(status='completed', classification='recipe', confidence=0.99, tags=[], visibility='visible',
                    reason='有原文依据', evidence=[{'text': '准备两个鸡蛋，中火炒熟。', 'start': 0}],
                    item_checks=[dict(id='ingredients:0', verdict='supported', reason='有“准备两个鸡蛋”'),
                                 dict(id='steps:0', verdict='supported', reason='有“中火炒熟”')])
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision))
    assert not store.index_recipes()['errors']
    if not indexed:
        monkeypatch.setattr(catalog, 'browse', lambda *args: None)
        monkeypatch.setattr(catalog, 'overview', lambda *args: None)
    counts = client.get(ROOT + '/overview').json()['counts']
    assert counts['review_pending'] == 1
    for scope, expected in [('pending', ['待核对']), ('reviewed', ['番茄炒蛋']), ('confirmed', []),
                            ('unconfirmed', ['待核对', '番茄炒蛋'])]:
        page = client.get(ROOT + '/recipes', params={'visibility': 'all', 'review_status': scope}).json()
        assert sorted(row['title'] for row in page['items']) == sorted(expected)


def test_ingredient_index_reclaims_only_last_reference_and_old_unused_names(library):
    from bili_recipe_notes.storage import atomic_write_json

    app, _, folder, _ = library
    store = app.state.store
    second = make_recipe(store.out_dir, '另一道菜', 'BV1xx411c7mD')
    with store._write_connection() as db:
        db.execute("INSERT INTO ingredients(name) VALUES ('早已不用的索引词')")
    assert not store.index_recipes()['errors']

    def names():
        with store._connect() as db:
            return {row[0] for row in db.execute('SELECT name FROM ingredients')}

    assert names() == {'鸡蛋'}
    for dish in (folder, second):
        path = dish / 'recipe.json'
        atomic_write_json(path, dict(json.loads(path.read_text()), ingredients=[{'name': '西红柿'}]))
        assert not store.index_recipes(pending_only=True)['errors']
        assert names() == ({'鸡蛋', '番茄'} if dish == folder else {'番茄'})


@pytest.mark.parametrize('indexed', [True, False])
def test_pending_content_breakdown_and_bound_reading_evidence(library, monkeypatch, indexed):
    from datetime import datetime

    from bili_recipe_notes import ai_review, catalog, reading_review
    from test_ai_review import answer
    from test_reading_review import suggestion

    app, client, folder, identity = library
    store = app.state.store
    if not indexed:
        monkeypatch.setattr(catalog, 'browse', lambda *args: None)
    source = {path: path.read_bytes() for path in folder.iterdir() if path.is_file()}

    def check(focus, count=None):
        assert not store.index_recipes()['errors']
        rows = client.get(ROOT + '/recipes?review_status=pending').json()
        assert rows['total'] == 1
        assert rows['items'][0]['review_focus'] == focus
        assert rows['items'][0]['review_issues'] == count
        detail = client.get(ROOT + f'/recipes/{identity}').json()
        pending = detail['pending_item_ids']
        assert len(pending) == (count or 0) and 'pending_item_ids' not in detail['recipe']
        menu = store.recipe_details([identity])[0]
        if detail['reading_recipe'] or not pending:
            assert 'pending_item_ids' not in menu
        else:
            assert menu['pending_item_ids'] == pending
        for key in catalog.REVIEW_FOCUS:
            result = client.get(ROOT + '/recipes?review_status=' + key).json()
            assert result['total'] == int(key == focus)

    check('invalid')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer('uncertain')))
    check('classification')
    decision = answer()
    decision['item_checks'].pop(1)
    decision['item_checks'][1].update(verdict='needs_review', reason='火力需要复核')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision), only_pending=False)
    check('original', 1)
    content = {**suggestion(), 'seasonings': [], 'steps': [['炒制', '中火炒熟。', [0]]]}
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt',
                        lambda *args, **kw: json.dumps(dict(content, questions=['时长未注明'])))
    first = reading_review.suggest_reading(folder, provider='local')
    check('questions', 1)
    reading_review.revise_reading(folder, content, generated_at=first['reading_suggestion']['generated_at'],
                                  captions=[{'line': 0, 'step': 0, 'text': '准备两个鸡蛋，中火炒熟。'}])
    check('reading', 1)
    route = ROOT + f'/recipes/{identity}'
    detail = client.get(route).json()
    assert detail['review']['needs_confirmation'] and not detail['review']['manual_completed']
    assert detail['reading_recipe']['title'] == '炒鸡蛋' and detail['recipe']['title'] == '番茄炒蛋'
    [caption] = detail['reading_sources']
    assert caption['kind'] == 'frame' and caption['start'] == 0 and caption['used_by'] == ['鸡蛋', '炒制']
    image = folder / 'images/step.jpg'
    assert client.get(caption['url']).content == image.read_bytes()
    assert client.get(route + '/media/evidence-' + 'a' * 64).status_code == 404
    assert all(path.read_bytes() == data for path, data in source.items())
    Image.new('RGB', (180, 120), 'blue').save(image)
    assert client.get(caption['url']).status_code == 404
    assert client.get(route).json()['reading_sources'] == []
    assert not store.scheduled_index(datetime.now().astimezone())['errors']
    assert client.get(ROOT + '/recipes?review_status=reading').json()['total'] == 0
    check('original', 1)
    (folder / 'transcript.json').unlink()
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision), only_pending=False)
    check('missing', 2)


def test_only_current_item_ids_reach_original_menu_through_incremental_sync(library):
    from datetime import datetime
    from bili_recipe_notes import ai_review, review_policy
    from bili_recipe_notes.storage import atomic_write_json
    from test_ai_review import answer

    app, client, folder, identity = library
    store = app.state.store
    path = folder / 'recipe.json'
    recipe = dict(json.loads(path.read_text()), pending_item_ids=['steps:999'])
    atomic_write_json(path, recipe)
    now = datetime.now().astimezone()

    def check(expected):
        assert not store.scheduled_index(now)['errors']
        menu = store.recipe_details([identity])[0]
        assert menu.get('pending_item_ids', []) == expected
        assert ('pending_item_ids' in menu) == bool(expected)
        assert '仅管理员' not in json.dumps(menu, ensure_ascii=False)
        assert client.get(ROOT + f'/recipes/{identity}').json()['pending_item_ids'] == expected
        return menu['menu_revision']

    check([])
    decision = answer()
    decision['item_checks'].pop(1)
    decision['item_checks'][-1].update(verdict='needs_review', reason='仅管理员可见的审核理由')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision))
    first = check(['steps:0'])
    review_policy.set_ai_review_item_decision(folder, 'ingredients:0', 'needs_review', comment='仅管理员可见')
    second = check(['ingredients:0', 'steps:0'])
    assert second > first
    review_policy.set_ai_review_item_decision(folder, 'steps:0', 'supported', comment='仅管理员可见的核对说明')
    assert check(['ingredients:0']) > second
    review_policy.set_ai_review_visibility(folder, 'hidden')
    assert not store.scheduled_index(now)['errors'] and not store.recipe_details([identity])
    review_policy.set_ai_review_visibility(folder, 'visible')
    check(['ingredients:0'])
    assert json.loads(path.read_text()) == recipe
    atomic_write_json(path, dict(recipe, ingredients=[{'name': '鸭蛋'}]))
    check([])


@pytest.mark.parametrize('verdict', ['matched', 'needs_review'])
def test_cover_assessment_binds_display_without_changing_manual_decisions_or_mobile_data(library, verdict, monkeypatch):
    from bili_recipe_notes import ai_cover_review, ai_review, review_policy, catalog

    app, client, folder, identity = library
    store = app.state.store
    path, image = synthetic_uncertain_frame(app, folder)
    manifest = json.loads(path.read_text())
    manifest.update(source_type='generated', synthetic=True, timestamp=None, time_ranges=None)
    path.write_text(json.dumps(manifest))
    decision = dict(status='completed', classification='recipe', confidence=0.99, tags=[], visibility='visible',
                    reason='有原文依据', evidence=[{'text': '准备两个鸡蛋，中火炒熟。', 'start': 0}],
                    item_checks=[dict(id='ingredients:0', verdict='supported', reason='有“准备两个鸡蛋”'),
                                 dict(id='steps:0', verdict='supported', reason='有“中火炒熟”')])
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision))
    set_ai_review_visibility(folder, 'visible')
    assert not store.index_recipes()['errors']
    original = {p: p.read_bytes() for p in [image, path, folder/'recipe.json', folder/'note.md', folder/'recipe.review.json']}
    before = review_policy.load_ai_review(folder)
    info = dict(source_kind='ai_generated', title='番茄炒蛋', image_sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
                verdict=verdict, reason='已对照画面与菜名')
    for field, invalid in [('source_kind', 'video_frame'), ('title', '另一道菜'), ('verdict', 'manual'),
                           ('reason', ''), ('image_sha256', 'f'*64)]:
        with pytest.raises(ValueError):
            ai_cover_review.prepare_cover_review(folder, **{**info, field: invalid})
    prepared = ai_cover_review.prepare_cover_review(folder, **info)
    current = ai_cover_review.save_cover_review(folder, prepared, provider='codex')
    assert ai_cover_review.save_cover_review(folder, prepared, provider='codex') == current
    assert {k: v for k, v in current.items() if k != 'cover_review'} == before
    assert review_policy.list_review_history(folder)[0]['review'] == before
    assert not review_policy.get_review_state(folder)['manual_completed']
    assert all(p.read_bytes() == content for p, content in original.items())
    assert store.index_recipes(pending_only=True)['changed'] == 0
    assert client.get(ROOT + f'/recipes/{identity}').json()['review']['cover_review']['verdict'] == verdict
    for indexed in (True, False):
        if not indexed:
            monkeypatch.setattr(catalog, 'browse', lambda *args: None)
            monkeypatch.setattr(catalog, 'overview', lambda *args: None)
        assert client.get(ROOT + '/overview').json()['counts']['cover_pending'] == int(verdict != 'matched')
        for scope, n in [('reviewed', verdict == 'matched'), ('pending', verdict != 'matched'),
                         ('unconfirmed', 1), ('confirmed', 0), ('flagged', verdict == 'needs_review')]:
            assert client.get(ROOT + '/recipes?cover_status=' + scope).json()['total'] == n
    saved = ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision), only_pending=False)
    assert saved['cover_review'] == current['cover_review']
    stale = ai_cover_review.prepare_cover_review(folder, **{**info, 'reason': '另一意见'})
    set_ai_review_visibility(folder, 'hidden')
    with pytest.raises(ValueError, match='更新'):
        ai_cover_review.save_cover_review(folder, stale, provider='codex')
    assert review_policy.get_review_state(folder)['hidden']
    Image.new('RGB', (1000, 800), 'green').save(image)
    assert ai_cover_review.load_cover_review(folder) is None
    with pytest.raises(ValueError, match='失效'):
        ai_cover_review.save_cover_review(folder, prepared, provider='codex')
    assert not store.index_recipes()['errors']
    assert not store.list_management_cards()[0].get('cover_verdict')


def test_archive_picture_expires_and_recovers_in_admin_and_incremental_menu(library, monkeypatch):
    import os
    from datetime import datetime
    from shutil import copytree

    from bili_recipe_notes import ai_review, reading_review
    from bili_recipe_notes.file_cache import file_sha256
    from bili_recipe_notes.review_policy import get_review_state
    from test_ai_review import answer

    app, client, folder, identity = library
    store = app.state.store
    other = copytree(folder, folder.with_name('archive'))
    (folder / 'transcript.json').unlink()
    recipe = json.loads((other / 'recipe.json').read_text())
    recipe['steps'][0]['screenshot_time'] = 2.5
    (other / 'recipe.json').write_text(json.dumps(recipe))
    # These copies share a menu ID. Back-to-back writes can have the same timestamp on Linux.
    os.utime(other / 'recipe.json', (100, 100))
    os.utime(folder / 'recipe.json', (200, 200))
    image = other / 'images/step.jpg'
    Image.new('RGB', (100, 55), 'blue').save(image)
    originals = {p: p.read_bytes() for root in (folder, other) for p in root.rglob('*') if p.is_file()}
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer('uncertain')))
    content = {'title': '炒鸡蛋', 'ingredients': [['鸡蛋', '两个', [0]]], 'seasonings': [],
               'steps': [['下锅', '中火炒熟。', [0]]], 'questions': []}
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **kw: json.dumps(content))
    reading_review.suggest_reading(folder, provider='local')
    local = reading_review.original_caption(folder, 0, sha256=file_sha256(folder / 'images/step.jpg'), text='鸡蛋')
    caption = reading_review.archive_caption(folder, 0, sha256=file_sha256(image), text='盐3克')
    visual = reading_review.archive_caption(folder, 0, sha256=file_sha256(image), text='蛋液已入锅', observation=True)
    content.update(seasonings=[['盐', '3克', [2]]], steps=[['下锅', '加盐，中火炒熟。', [0, 1, 2, 3]]])
    checks = {'frames': [local, caption, visual], 'fingerprint': get_review_state(folder)['content_fingerprint']}
    revision = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(folder / 'recipe.ai-review.json'),
                                               evidence=checks)
    reading_review.save_revision(folder, revision, provider='codex')
    assert image in reading_review.reading_dependencies(folder, get_review_state(folder))
    monkeypatch.setattr('bili_recipe_notes.index_checkpoint.fingerprint_is_stable', lambda _: True)
    monkeypatch.setattr('bili_recipe_notes.mobile_sync.fingerprint_is_stable', lambda _: True)
    assert not store.index_recipes()['errors']
    assert store.scheduled_index(datetime.now().astimezone())['rebuilt'] == 0
    route = ROOT + f'/recipes/{identity}'
    detail = client.get(route).json()
    transcript, local, archived, visual = detail['reading_sources']
    assert transcript['kind'] == 'archive' and not transcript['url']
    assert not local.get('archived') and client.get(local['url']).content == originals[folder / 'images/step.jpg']
    assert archived['archived'] and archived['start'] == 2.5 and archived['used_by'] == ['盐', '下锅']
    assert archived['url'] == visual['url'] and client.get(archived['url']).content == originals[image]
    assert visual['archived'] and visual['kind'] == 'observation'
    assert detail['review']['needs_confirmation'] and not detail['review']['manual_completed']
    assert '同源存档画面字幕：盐3克' in detail['reading_recipe']['steps'][0]['evidence']
    assert detail['reading_recipe']['steps'][0]['start_time'] == 0
    assert store.recipe_details([identity])[0]['seasonings'][0]['amount'] == '3克'
    assert all(p.read_bytes() == data for p, data in originals.items())
    for valid in (False, True):
        image.write_bytes(originals[image] if valid else originals[folder / 'images/step.jpg'])
        assert client.get(archived['url']).status_code == (200 if valid else 404)
        assert bool(client.get(route).json()['reading_sources']) is valid
        assert not store.scheduled_index(datetime.now().astimezone())['errors']
        assert bool(store.recipe_details([identity])[0]['seasonings']) is valid


def test_original_cover_evidence_expires_and_recovers_in_incremental_menu(library, monkeypatch):
    from datetime import datetime
    from bili_recipe_notes import ai_review, reading_review
    from bili_recipe_notes.file_cache import file_sha256
    from bili_recipe_notes.review_policy import get_review_state
    from test_ai_review import answer

    app, client, folder, identity = library
    store = app.state.store
    path = folder / 'recipe.json'
    recipe = json.loads(path.read_text())
    recipe.update(cover_image_status='auto_finished_dish', cover_image_path='images/cover.jpg', cover_image_time=8)
    path.write_text(json.dumps(recipe))
    image = folder / 'images/cover.jpg'
    Image.new('RGB', (100, 60), 'green').save(image)
    original = image.read_bytes()
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer('uncertain')))
    caption = reading_review.original_cover_caption(folder, sha256=file_sha256(image), text='盐3克')
    content = {'title': '炒鸡蛋', 'ingredients': [['鸡蛋', '两个', [0]]], 'seasonings': [['盐', '3克', [1]]],
               'steps': [['下锅', '加盐，中火炒熟。', [0, 1]]], 'questions': []}
    checks = {'frames': [caption], 'fingerprint': get_review_state(folder)['content_fingerprint']}
    revision = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(folder / 'recipe.ai-review.json'),
                                               evidence=checks)
    reading_review.save_revision(folder, revision, provider='codex')
    monkeypatch.setattr('bili_recipe_notes.index_checkpoint.fingerprint_is_stable', lambda _: True)
    monkeypatch.setattr('bili_recipe_notes.mobile_sync.fingerprint_is_stable', lambda _: True)
    assert image in reading_review.reading_dependencies(folder, get_review_state(folder))
    assert not store.index_recipes()['errors']
    assert store.scheduled_index(datetime.now().astimezone())['rebuilt'] == 0
    route = ROOT + f'/recipes/{identity}'
    detail = client.get(route).json()
    source, = detail['reading_sources']
    assert source['kind'] == 'frame' and source['start'] == 8 and source['used_by'] == ['盐', '下锅']
    assert '盐3克' not in str(detail['transcript'])
    assert client.get(source['url']).content == original
    assert store.recipe_details([identity])[0]['seasonings'][0]['amount'] == '3克'
    for valid in (False, True):
        image.write_bytes(original if valid else (folder / 'images/step.jpg').read_bytes())
        assert client.get(source['url']).status_code == (200 if valid else 404)
        assert bool(client.get(route).json()['reading_sources']) is valid
        assert not store.scheduled_index(datetime.now().astimezone())['errors']
        assert bool(store.recipe_details([identity])[0]['seasonings']) is valid
        assert get_review_state(folder)['needs_confirmation']


def test_untimed_original_caption_is_separate_and_expires_on_image_change(library):
    from datetime import datetime

    from bili_recipe_notes import ai_review, reading_review
    from bili_recipe_notes.file_cache import file_sha256
    from bili_recipe_notes.review_policy import get_review_state
    from test_ai_review import answer

    app, client, folder, identity = library
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer('uncertain')))
    image = folder / 'images/step.jpg'
    caption = reading_review.original_caption(folder, 0, sha256=file_sha256(image), text='盐3克')
    observation = reading_review.original_observation(folder, 0, sha256=file_sha256(image), text='蛋液已入锅')
    content = {'title': '炒鸡蛋', 'ingredients': [['鸡蛋', '两个', [0]]], 'seasonings': [['盐', '3克', [1]]],
               'steps': [['下锅', '加盐，中火炒熟。', [0, 1, 2]]], 'questions': []}
    checks = {'frames': [caption, observation], 'fingerprint': get_review_state(folder)['content_fingerprint']}
    revision = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(folder / 'recipe.ai-review.json'),
                                               evidence=checks)
    reading_review.save_revision(folder, revision, provider='codex')
    route = ROOT + f'/recipes/{identity}'
    store = app.state.store
    assert not store.index_recipes()['errors']
    detail = client.get(route).json()
    source, visual = detail['reading_sources']
    assert visual['kind'] == 'observation' and visual['used_by'] == ['下锅'] and visual['url'] == source['url']
    assert detail['reading_recipe']['steps'][0]['evidence'].endswith('画面字幕：盐3克 / 画面观察：蛋液已入锅')
    assert '蛋液已入锅' not in str(detail['transcript'])
    assert get_review_state(folder)['needs_confirmation']
    assert source['kind'] == 'frame' and source['start'] is None and source['used_by'] == ['盐', '下锅']
    assert client.get(source['url']).content == image.read_bytes()
    assert store.recipe_details([identity])[0]['seasonings'][0]['amount'] == '3克'
    Image.new('RGB', (100, 80), 'red').save(image)
    assert client.get(source['url']).status_code == 404
    assert not store.scheduled_index(datetime.now().astimezone())['errors']
    assert not store.recipe_details([identity])[0]['seasonings']
    assert not client.get(route).json()['reading_sources']
