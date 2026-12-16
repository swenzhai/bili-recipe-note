from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from bili_recipe_notes.mobile_api import create_app


def test_shared_week_plan_detects_concurrent_updates(tmp_path, authorize_client):
    app = create_app(tmp_path, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client, ordering=True)
        endpoint = '/api/v1/household'
        assert client.get(endpoint).status_code == 401
        devices = [client.post('/api/v1/join', json={'device_name': name}).json() for name in ['手机', '平板']]
        first, second = [{'Authorization': 'Bearer ' + device['access_token']} for device in devices]
        draft = client.get(endpoint, headers=first).json()
        assert len(draft['days']) == 7 and draft['version'] == 0
        draft.update(pantry='番茄', members=[{'name': '家人', 'avoid': '花生'}])
        draft['days'][1].append('recipe-1')
        saved = client.put(endpoint, headers=first, json=draft).json()
        assert saved['version'] == 1 and saved['members'][0]['avoid'] == '花生'
        assert client.put(endpoint, headers=second, json=draft).status_code == 409
        assert client.put(endpoint, headers=second, json={**saved, 'days': [[]]}).status_code == 422
        assert client.get(endpoint, headers=second).json() == saved


def test_menu_pages_resume_during_changes_and_details_respect_visibility(tmp_path, authorize_client):
    from test_mobile_sync import _recipe

    for index in range(85):
        _recipe(tmp_path, f'菜单 {index}', cid=str(index + 1))
    app = create_app(tmp_path, start_background_indexer=False)
    store = app.state.store
    with TestClient(app) as client:
        authorize_client(client, ordering=True)
        joined = client.post('/api/v1/join', json={'device_name': '菜单测试'})
        headers = {'Authorization': 'Bearer ' + joined.json()['access_token']}
        body = {'capabilities': ['recipe', 'practice_log', 'meal_plan'], 'menu_page': {}}
        first = client.post('/api/v1/sync', headers=headers, json=body).json()
        assert first['bootstrap'] and first['has_more'] and first['next_cursor'] == 0
        assert len(first['changes']) == 40
        recipe = first['changes'][0]['payload']
        assert recipe['summary_only'] and 'steps' not in recipe
        details = '/api/v1/recipes/details'
        selection = {'ids': [recipe['id']]}
        assert client.post(details, json=selection).status_code == 401
        detail, = client.post(details, headers=headers, json=selection).json()['items']
        assert detail['steps'] and detail['menu_revision'] == recipe['menu_revision']
        store.set_recipe_publications({recipe['id']: False})
        assert not client.post(details, headers=headers, json=selection).json()['items']
        body['menu_page'] = first['next_page']
        second = client.post('/api/v1/sync', headers=headers, json=body).json()
        assert 'bootstrap' not in second and len(second['changes']) == 40
        assert second == client.post('/api/v1/sync', headers=headers, json=body).json()
        body['menu_page'] = second['next_page']
        last = client.post('/api/v1/sync', headers=headers, json=body).json()
        assert not last['has_more'] and len(last['changes']) == 5
        assert len({item['entity_id'] for page in (first, second, last) for item in page['changes']}) == 85
        change, = store.sync(joined.json()['device_id'], last['next_cursor'], [], ['recipe'])['changes']
        assert change['entity_id'] == recipe['id'] and not change['payload']['published']


def test_health_pair_auth_and_asset_roundtrip(tmp_path: Path, authorize_client) -> None:
    app = create_app(tmp_path, start_background_indexer=False)
    store = app.state.store
    credential = store.issue_pairing_credential("http://192.168.1.2:8765")

    with TestClient(app) as client:
        authorize_client(client, ordering=True)
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["server_id"] == store.server_id
        assert health.json()["indexing"]["last_success"]
        assert health.json()["indexing"]["status"] == "ok"

        paired = client.post(
            "/api/v1/pair",
            json={"schema_version": 1, "pairing_token": credential.pairing_token, "device_name": "Android"},
        )
        assert paired.status_code == 200
        headers = {"Authorization": f"Bearer {paired.json()['access_token']}"}
        assert client.get("/api/v1/index-status").status_code == 401
        assert client.get("/api/v1/index-status", headers=headers).json()["status"] == "ok"
        assert client.post("/api/v1/sync", json={"cursor": 0, "operations": []}).status_code == 401
        assert client.post("/api/v1/sync", headers=headers, json={"cursor": 0, "operations": []}).status_code == 200
        assert client.get("/api/v1/meal-history").status_code == 401
        history = client.get("/api/v1/meal-history", headers=headers)
        assert history.status_code == 200
        assert history.json() == {"meals": []}

        compressed = client.post(
            "/api/v1/sync",
            headers={**headers, "Accept-Encoding": "gzip"},
            json={"cursor": 0, "operations": [], "capabilities": ["recipe", "practice_log"]},
        )
        assert compressed.status_code == 200

        content = b"photo"
        digest = hashlib.sha256(content).hexdigest()
        uploaded = client.put(
            f"/api/v1/assets/{digest}", headers={**headers, "Content-Type": "image/jpeg"}, content=content
        )
        assert uploaded.status_code == 200
        downloaded = client.get(f"/api/v1/assets/{digest}", headers=headers)
        assert downloaded.status_code == 200
        assert downloaded.content == content


def test_static_client_is_served_after_api_routes(tmp_path: Path) -> None:
    static = tmp_path / "web"
    static.mkdir()
    (static / "index.html").write_text("<h1>shared meal</h1>", encoding="utf-8")
    app = create_app(tmp_path, static_dir=static, start_background_indexer=False)

    with TestClient(app) as client:
        assert client.get("/").text == "<h1>shared meal</h1>"
        assert client.get("/").headers["cache-control"] == "no-store"
        assert client.get("/nested/route").text == "<h1>shared meal</h1>"
        assert client.get("/api/v1/health").headers["content-type"].startswith("application/json")


def test_self_join_can_be_locked_without_revoking_existing_devices(tmp_path: Path, authorize_client) -> None:
    app = create_app(tmp_path, start_background_indexer=False)
    store = app.state.store

    with TestClient(app) as client:
        authorize_client(client, ordering=True)
        assert client.get("/api/v1/health").json()["self_join_enabled"] is True
        joined = client.post("/api/v1/join", json={"device_name": "客厅平板"})
        assert joined.status_code == 200
        headers = {"Authorization": f"Bearer {joined.json()['access_token']}"}

        store.set_self_join_enabled(False)

        assert client.post("/api/v1/join", json={"device_name": "陌生设备"}).status_code == 403
        assert client.post("/api/v1/sync", headers=headers, json={"cursor": 0, "operations": []}).status_code == 200


def test_api_starts_degraded_and_health_remains_available_when_index_fails(tmp_path: Path, monkeypatch, authorize_client) -> None:
    app = create_app(tmp_path, start_background_indexer=False)

    def failing_index():
        raise OSError("unavailable disk")

    monkeypatch.setattr(app.state.store, "index_recipes", failing_index)
    with TestClient(app) as client:
        authorize_client(client, ordering=True)
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        state = response.json()["indexing"]
        assert state["status"] == "degraded"
        assert state["last_success"] is None
        assert state["consecutive_failures"] == 1
        assert "unavailable disk" in state["last_error"]


def test_background_cold_scan_does_not_block_static_page_health_or_existing_menu(tmp_path: Path, monkeypatch, authorize_client) -> None:
    static = tmp_path / "web"
    static.mkdir()
    (static / "index.html").write_text("<h1>菜单</h1>", encoding="utf-8")
    app = create_app(tmp_path, static_dir=static)
    store = app.state.store
    device = store.join_device("已有设备")
    store.current_meal_order()
    with store._write_connection() as connection:
        connection.execute(
            "INSERT INTO recipes(id,output_folder,payload_json,content_hash,updated_at,revision) "
            "VALUES ('dish','folder','{\"id\":\"dish\",\"title\":\"已有菜单\",\"steps\":[]}', 'hash', 'now', 1)"
        )
    scan_started = threading.Event()
    scan_release = threading.Event()
    served = threading.Event()
    responses = []

    def slow_scan():
        scan_started.set()
        assert scan_release.wait(10), "test did not release cold scan"
        return {"indexed": 1}

    monkeypatch.setattr(store, "index_recipes", slow_scan)

    def request_page():
        with TestClient(app) as client:
            authorize_client(client, ordering=True)
            responses.extend([
                client.get("/"), client.get("/api/v1/health"),
                client.post("/api/v1/sync", headers={"Authorization": f"Bearer {device['access_token']}"},
                            json={"cursor": 0, "capabilities": ["recipe", "meal_order"]}),
            ])
            served.set()
            assert scan_release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as executor:
        request = executor.submit(request_page)
        try:
            assert scan_started.wait(5)
            assert served.wait(5), "HTTP waited for the blocked cold index"
            assert all(response.status_code == 200 for response in responses)
            assert "菜单" in responses[0].text
            assert responses[1].json()["indexing"]["status"] == "starting"
            assert responses[2].json()["changes"][0]["payload"]["title"] == "已有菜单"
        finally:
            scan_release.set()
            request.result(timeout=5)


def test_importing_api_factory_does_not_create_a_database(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    result = subprocess.run(
        [sys.executable, "-B", "-c", "from bili_recipe_notes.mobile_api import create_app"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "data" / "state").exists()
