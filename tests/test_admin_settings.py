from __future__ import annotations

import base64
import io
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from bili_recipe_notes import admin_settings as admin
from bili_recipe_notes import knowledge_base as kb
from bili_recipe_notes.admin_common import require_admin_request
from bili_recipe_notes.config import UIConfig, load_config, save_config
from bili_recipe_notes.data_paths import state_dir
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.storage import atomic_write_json


@pytest.fixture
def setup(tmp_path, monkeypatch, authorize_client):
    monkeypatch.delenv("BILI_RECIPE_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "recipes"
    out.mkdir()
    store = MobileSyncStore(tmp_path, out_dir=out)
    save_config(UIConfig(out_dir=str(out)), tmp_path)
    folders = {}

    def folder(recipe_id):
        if recipe_id not in folders:
            raise HTTPException(404, "菜谱不存在")
        return folders[recipe_id]

    def config():
        value = load_config(tmp_path)
        value.out_dir = str(out)
        return value

    ctx = SimpleNamespace(store=store, indexer=SimpleNamespace(snapshot=lambda: {"status": "ok"}), config=config, folder=folder)
    app = FastAPI()
    app.include_router(admin.create_router(ctx), prefix="/api/admin/v1", dependencies=[Depends(require_admin_request)])
    client = authorize_client(TestClient(app), tmp_path)
    yield SimpleNamespace(client=client, ctx=ctx, root=tmp_path, out=out, folders=folders)
    for path, worker in list(admin._RUNNING.items()):
        if path.startswith(str(tmp_path)):
            worker.join(timeout=5)
            admin._RUNNING.pop(path, None)


def request(setup, method, path, **kwargs):
    return setup.client.request(method, f"/api/admin/v1{path}", **kwargs)


def test_automation_settings_and_exclusive_slots(setup):
    from bili_recipe_notes.automation import resource_slot

    endpoint = '/settings/automation'
    assert not request(setup, 'GET', endpoint).json()['policy']['enabled']
    assert request(setup, 'POST', endpoint, json={'backend': 'remote', 'remote_host': 'invalid host'}).status_code == 422
    response = request(setup, 'POST', endpoint, json={'backend': 'remote', 'remote_host': 'chef@server', 'model_slots': 1})
    assert response.json()['policy']['remote_host'] == 'chef@server'
    with resource_slot('model'):
        with pytest.raises(TimeoutError), resource_slot('model', timeout=0):
            pytest.fail('同一个模型槽位不可重复占用')
    with resource_slot('model', timeout=0):
        pass


@pytest.mark.parametrize('reason', ['纯广告', '节日祝福', '直播预告'])
def test_link_only_skips_real_queue_before_capture(setup, monkeypatch, reason):
    from bili_recipe_notes import pipeline
    from bili_recipe_notes.batch_queue import load_batch_state
    address = 'https://www.bilibili.com/video/BV1234567890'
    route = '/settings/link-only'
    assert request(setup, 'POST', route, json={'url': address, 'reason': reason}).status_code == 200
    monkeypatch.setattr(pipeline, 'fetch_video_info', lambda *args, **kwargs: pytest.fail('unexpected download'))
    options = pipeline.BatchJobOptions(urls=[address + '?p=1&share_source=copy'], out=str(setup.out), batch_id='retention-test')
    result = pipeline.run_batch(options)
    assert len(result.items) == 1 and result.items[0].status == 'non_recipe'
    assert reason in result.items[0].error
    assert load_batch_state('retention-test').items[0].output_folder is None
    assert [path.name for path in setup.out.iterdir()] == ['.link-only']
    from bili_recipe_notes.link_only import reason_for
    entries = request(setup, 'GET', route).json()['records']
    assert reason_for(entries, address + '?p=2') is None
    assert request(setup, 'POST', route, json={'url': address, 'reason': None}).json()['records'] == {}
    from bili_recipe_notes.link_only import restore_queue_items
    restored = load_batch_state('retention-test')
    restore_queue_items(restored, setup.out)
    assert restored.items[0].status == 'pending'


def test_storage_counts_real_bytes_and_skips_external_symlink(setup):
    cover = setup.out / '.frame-selection/covers/example/cover.webp'
    cover.parent.mkdir(parents=True)
    cover.write_bytes(b'x' * 512)
    (setup.out / 'external').symlink_to(setup.root, target_is_directory=True)
    result = request(setup, 'GET', '/settings/storage-usage').json()
    group = next(row for row in result['groups'] if row['name'] == '长期封面')
    assert group['files'] == 1 and group['bytes'] == cover.stat().st_blocks * 512
    assert result['total'] == sum(row['bytes'] for row in result['groups'])


def test_storage_breaks_down_staging_and_counts_shared_footage_once(setup):
    data = state_dir(setup.root).parent
    for name in ('tmp/step-media', 'tmp/frame-review', 'tmp/source-recovery', 'exports/backups'):
        path = data / name / 'sample'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x' * 512)
    (data / 'tmp/frame-review/shared').hardlink_to(data / 'tmp/step-media/sample')
    report = request(setup, 'GET', '/settings/storage-usage').json()
    groups = {row['name']: row for row in report['groups']}
    assert not report['errors']
    for label in ('原片与补图临时文件', '分轮选帧临时文件', '补采临时文件', '数据备份包'):
        assert groups[label]['files'] == 1


def test_shared_media_attribution_stays_stable_across_directory_orders(tmp_path, monkeypatch):
    from bili_recipe_notes import storage_usage

    data = tmp_path / "data"
    library = data / "recipes"
    library.mkdir(parents=True)
    original = data / "tmp/step-media/clip.mkv"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"x" * 5000)
    for area in ("frame-review", "source-recovery"):
        copy = data / "tmp" / area / "clip.mkv"
        copy.parent.mkdir()
        copy.hardlink_to(original)
    info = original.stat()
    size = info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
    walk = storage_usage.os.walk
    for reverse in (False, True):
        def ordered(root, **kwargs):
            for parent, dirs, files in walk(root, **kwargs):
                dirs.sort(reverse=reverse)
                yield parent, dirs, files
        monkeypatch.setattr(storage_usage.os, "walk", ordered)
        report = storage_usage.storage_usage(data, library)
        assert report["total"] == size
        assert report["groups"] == [{"name": "原片与补图临时文件", "bytes": size, "files": 1}]
    # Retained media must not look like reclaimable staging space.
    (library / "saved.mkv").hardlink_to(original)
    report = storage_usage.storage_usage(data, library)
    assert report["groups"] == [{"name": "菜谱与来源记录", "bytes": size, "files": 1}]


def test_media_queue_checks_free_space_before_each_item_and_resumes(setup, monkeypatch):
    from bili_recipe_notes import admin_tasks, step_media, storage_usage

    calls = []
    staging = state_dir(setup.root).parent / 'tmp'
    staging.mkdir(exist_ok=True)
    free = [12, 11, 13]

    def usage(path):
        assert path == staging
        return SimpleNamespace(free=free.pop(0) * 2**30)

    def prepare(ctx, batch, url, **kwargs):
        calls.append(url)
        return {'count': 1}

    monkeypatch.setattr(storage_usage, 'disk_usage', usage)
    monkeypatch.setattr(step_media, 'prepare_source_media', prepare)
    response = request(setup, 'POST', '/settings/automation', json={'minimum_free_gib': 12})
    assert not response.json()['policy']['enabled']
    urls = ['https://www.douyin.com/video/123', 'https://www.douyin.com/video/456']
    state = finish(setup, step_media.start_source_media_batch(setup.ctx, urls))
    assert calls == urls[:1] and state['status'] == 'paused' and state['processed'] == 1
    assert '12 GiB' in state['error'] and [item['status'] for item in state['items']] == ['done', 'pending']
    assert admin_tasks._settings_summary(state)['can_resume']
    done = finish(setup, admin.resume_settings_operation(setup.ctx, state['id']))
    assert done['status'] == 'completed' and not done['error'] and done['processed'] == 2
    assert calls == urls and not free


def test_retroactive_link_retention(setup):
    import hashlib
    url = 'https://www.bilibili.com/video/BV1234567890'
    folder = setup.out / 'creator' / 'video'
    folder.mkdir(parents=True)
    atomic_write_json(folder/'source.json', {'source_url': url, 'description': '新年问候'})
    atomic_write_json(folder/'transcript.json', [])
    key = hashlib.sha256(b'creator/video').hexdigest()[:32]
    run = setup.out / '.frame-selection' / 'runs' / key / 'example'
    run.mkdir(parents=True)
    (run/'video.mp4').write_bytes(b'video')
    result = request(setup, 'POST', '/settings/link-only', json={'url': url, 'reason': '节日祝福'})
    assert result.json()['records'] == {url: {'description': '新年问候'}}
    assert not folder.exists() and not run.exists()


def _linked_recipe(setup, name, bvid):
    from test_mobile_sync import _recipe

    folder = _recipe(setup.root, name, bvid=bvid).rename(setup.out / name)
    address = f'https://www.bilibili.com/video/{bvid}'
    atomic_write_json(folder / 'source.json', {'source_url': address})
    return folder


def test_link_only_missing_source_immediately_refreshes_index_without_moving_recipe(setup):
    store = setup.ctx.store
    folder = _linked_recipe(setup, 'legacy', 'BV1111111111')
    (folder / 'source.json').unlink()
    store.index_recipes()
    assert len(store.list_indexed_recipes()) == 1
    url = 'https://www.bilibili.com/video/BV1111111111'
    route = '/settings/link-only'
    assert request(setup, 'POST', route, json={'url': url, 'reason': '纯广告'}).status_code == 200
    assert not store.list_indexed_recipes() and (folder / 'recipe.json').is_file()
    assert request(setup, 'POST', route, json={'url': url}).status_code == 200
    assert len(store.list_indexed_recipes()) == 1


def test_recycle_shared_asset_and_restore_offline_menu(setup):
    import hashlib
    from test_mobile_sync import _paired

    store = setup.ctx.store
    folders = {_linked_recipe(setup, 'first', 'BV1111111111'): 'BV1111111111',
               _linked_recipe(setup, 'second', 'BV2222222222'): 'BV2222222222'}
    assert store.index_recipes()['changed'] == 2
    digest = hashlib.sha256(b'fake-jpeg').hexdigest()
    removed = store.asset_path(digest)[0].parent.parent
    kept, = set(folders) - {removed}
    device, _ = _paired(store)
    cursor = store.current_revision()
    route = '/settings/link-only'
    response = request(setup, 'POST', route, json={'url': folders[removed], 'reason': '纯广告'})
    assert response.status_code == 200
    assert not removed.exists()
    assert store.asset_path(digest)[0] == kept / 'images/step.jpg'
    assert store.index_recipes()['changed'] == 0
    assert store.asset_path(digest)[0].is_file()
    assert len(store.list_video_sources()) == 1
    deleted, = store.sync(device, cursor, [])['changes']
    assert deleted['action'] == 'delete'
    trash, = request(setup, 'GET', route).json()['recycled']
    restore = f"/settings/recycle/{trash['id']}/restore"
    removed.mkdir()
    assert request(setup, 'POST', restore).status_code == 422
    removed.rmdir()
    assert request(setup, 'POST', restore).json()['records'] == {}
    restored, = store.sync(device, cursor, [])['changes']
    assert restored['action'] == 'upsert' and restored['entity_id'] == deleted['entity_id']
    store.set_recipe_publications({restored['entity_id']: False})
    assert request(setup, 'POST', route, json={'url': folders[removed], 'reason': '纯广告'}).status_code == 200
    trash, = request(setup, 'GET', route).json()['recycled']
    assert request(setup, 'POST', f"/settings/recycle/{trash['id']}/restore").status_code == 200
    assert not store.recipe_visibility_states([removed])[str(removed)]['published']


def test_link_only_rejection_and_rollback_preserve_task_and_source(setup, monkeypatch):
    from bili_recipe_notes.frame_selection_runner import start_frame_selection_batch

    folder = _linked_recipe(setup, 'video', 'BV1111111111')
    state = start_frame_selection_batch(setup.out, folders=[folder], create_only=True)
    task = setup.out / '.frame-selection/tasks' / (state['batch_id'] + '.json')
    before = task.read_bytes()
    route = '/settings/link-only'
    payload = {'url': 'BV1111111111', 'reason': '无效原因'}
    assert request(setup, 'POST', route, json=payload).status_code == 422
    assert task.read_bytes() == before

    def failure(**kwargs):
        raise ValueError('模拟索引失败')

    monkeypatch.setattr(setup.ctx.store, '_index_recipes', failure)
    assert request(setup, 'POST', route, json={**payload, 'reason': '纯广告'}).status_code == 422
    assert task.read_bytes() == before and (folder / 'recipe.json').exists()
    result = request(setup, 'GET', route).json()
    assert result['records'] == {} and result['recycled'] == []


def test_maintenance_preview_rechecks_files_and_protects_unfinished_runs(setup):
    from datetime import datetime, timedelta, timezone

    route = '/settings/maintenance'
    old = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    selection = setup.out / '.frame-selection'
    failed = selection / 'tmp' / ('a' * 32) / ('b' * 32)
    active = failed.with_name('c' * 32)
    missing = failed.with_name('d' * 32)
    atomic_write_json(failed / 'run.json', {'status': 'failed', 'finished_at': old})
    atomic_write_json(active / 'run.json', {'status': 'running'})
    atomic_write_json(missing / 'run.json', {'status': 'ok', 'finished_at': old})
    plan = request(setup, 'GET', route + '/preview').json()
    assert plan['count'] == 1 and plan['total'] > 0 and failed.exists()
    (failed / 'another').write_text('content')
    assert request(setup, 'POST', route + '/clean', json={'revision': plan['revision']}).status_code == 400
    assert failed.is_dir()
    current = request(setup, 'GET', route + '/preview').json()
    result = request(setup, 'POST', route + '/clean', json={'revision': current['revision']})
    assert result.json()['history'][0]['errors'] == []
    assert active.is_dir() and missing.is_dir() and not failed.exists()


def test_legacy_frame_cleanup_preserves_backup_references_and_kept_downloads(setup):
    from datetime import datetime, timedelta, timezone

    selection = setup.out / '.frame-selection'
    key = 'a' * 32
    expired, backup, retained = [selection / 'runs' / key / (letter * 32) for letter in 'bcd']
    old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    for run in (expired, backup, retained):
        atomic_write_json(run / 'run.json', {'status': 'failed', 'finished_at': old, 'options': {'keep_video': run == retained}})
    image = backup / 'image.png'
    image.write_bytes(b'original')
    atomic_write_json(selection / 'candidates' / f'{key}.json.bak', {'image_path': image.relative_to(selection).as_posix()})
    route = '/settings/maintenance'
    plan = request(setup, 'GET', route + '/preview').json()
    assert plan['count'] == 1
    assert request(setup, 'POST', route + '/clean', json={'revision': plan['revision']}).is_success
    assert not expired.exists() and retained.is_dir() and image.read_bytes() == b'original'


def test_maintenance_protects_original_crop_and_each_database_owner(setup):
    from datetime import datetime, timedelta, timezone
    from bili_recipe_notes.storage_maintenance import maintain

    selection = setup.out / '.frame-selection'
    key = 'a' * 32
    old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    original, crop, current, alternate, unused = [
        selection / area / key / (letter * 32) / 'images' / 'photo.webp'
        for area, letter in [('runs', 'b'), ('tmp', 'c'), ('tmp', 'd'), ('runs', 'e'), ('runs', 'f')]
    ]
    for image in (original, crop, current, alternate, unused):
        atomic_write_json(image.parents[1] / 'run.json', {'status': 'failed', 'finished_at': old})
        image.parent.mkdir()
        image.write_bytes(b'photo')
    atomic_write_json(selection / 'covers' / key / 'best.json.bak', {
        'image_path': original.relative_to(selection).as_posix(),
        'display_image_path': crop.relative_to(selection).as_posix(),
    })
    store = setup.ctx.store
    with store._connect() as db:
        db.execute("INSERT INTO assets VALUES ('sha', 'a', ?, 'image/webp', 5, 'cover', ?)", (str(current), old))
        db.execute("INSERT INTO index_images VALUES ('b', 'sha', ?, 'cover', 'image/webp', 5)",
                   (alternate.relative_to(setup.out).as_posix(),))
    plan = maintain(store)
    assert plan['count'] == 1
    assert not maintain(store, revision=plan['revision'])['history'][0]['errors']
    assert not unused.parents[1].exists()
    assert all(image.read_bytes() == b'photo' for image in (original, crop, current, alternate))


def test_maintenance_disabled_by_default_and_daily_purge_is_bounded(setup):
    from datetime import datetime, timedelta, timezone
    from bili_recipe_notes.storage_maintenance import maintain

    store = setup.ctx.store
    _linked_recipe(setup, 'video', 'BV1111111111')
    assert request(setup, 'POST', '/settings/link-only', json={'url': 'BV1111111111', 'reason': '纯广告'}).status_code == 200
    route = '/settings/maintenance'
    settings = request(setup, 'GET', route).json()
    future = datetime.now(timezone.utc) + timedelta(days=31)
    assert maintain(store, scheduled=True, now=future) == {}
    assert request(setup, 'POST', route + '/policy', json={'trash_days': -1}).status_code == 422
    settings['policy'].update(automatic=True, backups=True)
    assert request(setup, 'POST', route + '/policy', json=settings['policy']).status_code == 200
    assert request(setup, 'GET', route + '/preview').json()['count'] == 0
    assert maintain(store, scheduled=True, now=future)['history'][0]['count'] == 1
    assert maintain(store, scheduled=True, now=future) == {}
    status = request(setup, 'GET', route).json()
    assert len(status['snapshots']) == 1 and len(status['history']) == 1
    links = request(setup, 'GET', '/settings/link-only').json()
    assert not links['recycled'] and links['records']


def test_backup_restore_keeps_menu_and_makes_rollback_copy(setup):
    from bili_recipe_notes import cli
    from bili_recipe_notes.database_backup import backups, restore_database

    store = setup.ctx.store
    _linked_recipe(setup, 'video', 'BV1111111111')
    store.index_recipes()
    identity = store.list_indexed_recipes()[0]['id']
    store.set_recipe_publications({identity: False})
    snapshot, = request(setup, 'POST', '/settings/maintenance/backup').json()['snapshots']
    store.set_recipe_publications({identity: True})
    cursor = store.current_revision()
    assert cli.run(cli.build_parser().parse_args(['--restore-database', snapshot['name']])) == 0
    assert not store.list_indexed_recipes()[0]['published']
    reset = store.sync('test', cursor, [], ['recipe'], restore_epoch='')
    assert reset['bootstrap'] and reset['restore_epoch'] and not reset['changes']
    incremental = store.sync('test', reset['next_cursor'], [], ['recipe'], restore_epoch=reset['restore_epoch'])
    assert 'bootstrap' not in incremental
    other, = [info for info in backups(setup.root) if info['name'] != snapshot['name']]
    restore_database(setup.root, other['name'])
    assert store.list_indexed_recipes()[0]['published']
    again = store.sync('test', reset['next_cursor'], [], ['recipe'], restore_epoch=reset['restore_epoch'])
    assert again['bootstrap'] and again['changes'][0]['entity_id'] == identity
    with pytest.raises(ValueError):
        restore_database(setup.root, '../' + snapshot['name'])


def finish(setup, operation):
    worker = admin._RUNNING[str(state_dir(setup.root) / "admin-operations" / f"{operation['id']}.json")]
    worker.join(timeout=5)
    assert not worker.is_alive()
    return request(setup, "GET", f"/settings/operations/{operation['id']}").json()


def test_configuration_validates_and_new_directory_requires_restart(setup):
    result = request(setup, "GET", "/settings").json()
    assert result["active_out_dir"] == str(setup.out)
    assert result["restart_required"] is False
    updated = request(setup, "PUT", "/settings", json={"config": {"restaurant_name": "测试厨房", "out_dir": str(setup.root / "next-library")}})
    assert updated.status_code == 200
    assert updated.json()["restart_required"] is True
    assert updated.json()["config"]["restaurant_name"] == "测试厨房"
    assert setup.ctx.config().out_dir == str(setup.out)
    for invalid in ({"enable_screenshot": "yes"}, {"max_recipe_steps": True}, {"max_recipe_steps": 20},
                    {"max_step_images": 0}, {"unknown": 1}, {"llm_provider": "invalid"},
                    {"restaurant_logo_path": "/etc/passwd"}, {"config": []}):
        response = request(setup, "PUT", "/settings", json=invalid)
        assert response.status_code == 422, response.text
    assert load_config(setup.root).restaurant_name == "测试厨房"


def test_devices_are_revoked_and_self_join_is_controlled(setup):
    setup.ctx.store.join_device("测试平板")
    devices = request(setup, "GET", "/settings/devices").json()
    assert len(devices["devices"]) == 1
    device = devices["devices"][0]
    assert "access_token" not in device
    response = request(setup, "PUT", "/settings/devices/self-join", json={"enabled": False})
    assert response.json()["self_join_enabled"] is False
    assert request(setup, "PUT", "/settings/devices/self-join", json={"enabled": "false"}).status_code == 422
    response = request(setup, "DELETE", f"/settings/devices/{device['id']}")
    assert response.json()["devices"][0]["revoked_at"]
    assert request(setup, "DELETE", "/settings/devices/missing").status_code == 404


def test_cookie_actions_never_return_cookie_content(setup, monkeypatch):
    imported = state_dir(setup.root) / "cookies" / "bilibili-edge.txt"
    imported.parent.mkdir(parents=True)
    imported.write_text("private-cookie-secret")
    monkeypatch.setattr(admin.downloader, "import_edge_cookies", lambda root: imported)
    monkeypatch.setattr(admin.downloader, "validate_bilibili_cookie_file", lambda path: Path(path) == imported)
    monkeypatch.setattr(admin.downloader, "remove_imported_cookies", lambda root: imported.unlink())
    assert request(setup, "POST", "/settings/cookies/import").json() == {"configured": True}
    assert "private-cookie-secret" not in request(setup, "GET", "/settings").text
    assert request(setup, "POST", "/settings/cookies/validate").json() == {"valid": True}
    assert request(setup, "POST", "/settings/cookies/clear").json() == {"configured": False}
    assert not imported.exists()
    assert load_config(setup.root).cookies is None


def test_logo_upload_is_validated_and_download_path_is_controlled(setup):
    source = io.BytesIO()
    Image.new("RGB", (20, 10), "green").save(source, format="PNG")
    result = request(setup, "POST", "/settings/logo", json={"content": base64.b64encode(source.getvalue()).decode()})
    assert result.status_code == 200
    assert result.json()["branding"]["has_logo"] is True
    assert Path(load_config(setup.root).restaurant_logo_path).is_file()
    assert request(setup, "POST", "/settings/logo", json={"content": "%%%"}).status_code == 422
    assert request(setup, "POST", "/settings/logo", json={"content": base64.b64encode(b"not an image").decode()}).status_code == 422
    assert request(setup, "POST", "/settings/logo", json={"content": "x" * (7 * 1024 * 1024)}).status_code == 413
    assert request(setup, "DELETE", "/settings/logo").json()["branding"]["has_logo"] is False
    assert request(setup, "GET", "/downloads/not-a-token").status_code == 404


def test_environment_is_explicit_and_uses_service(setup, monkeypatch):
    seen = []
    monkeypatch.setattr(admin.environment, "run_environment_checks", lambda: seen.append(True) or [admin.environment.EnvironmentCheck("ffmpeg", True, "fake")])
    request(setup, "GET", "/settings")
    assert seen == []
    response = request(setup, "POST", "/settings/environment")
    assert response.json()["checks"][0]["name"] == "ffmpeg"
    assert seen == [True]


def add_entry(setup, title="焯水去腥", content="按来源描述冷水下锅并撇去浮沫。"):
    response = request(setup, "POST", "/knowledge", json={"title": title, "category": "技巧", "content": content, "tags": ["焯水"], "evidence": "来源原文"})
    assert response.status_code == 200, response.text
    return request(setup, "GET", "/knowledge").json()["items"][0]


def test_knowledge_crud_review_practice_and_backup_preserve_originals(setup):
    recipe = setup.out / "原始菜谱"
    recipe.mkdir()
    original = b'{"title":"keep-original"}'
    (recipe / "recipe.json").write_bytes(original)
    entry = add_entry(setup)
    assert request(setup, "GET", "/knowledge?query=除腥").json()["total"] == 1
    updated = request(setup, "PUT", f"/knowledge/{entry['id']}", json={"review_status": "approved", "content": "核对后的来源内容"})
    assert updated.status_code == 200
    assert updated.json()["review_status"] == "approved"
    assert request(setup, "PUT", f"/knowledge/{entry['id']}", json={"review_count": 900}).status_code == 422
    reviewed = request(setup, "POST", f"/knowledge/{entry['id']}/review", json={"mastery": "已掌握"})
    assert reviewed.json()["review_count"] == 1
    assert request(setup, "GET", "/knowledge?due=true").json()["total"] == 0
    practiced = request(setup, "POST", f"/knowledge/{entry['id']}/practice", json={"dish": "炖肉", "outcome": "成功", "notes": "口感更清爽"})
    assert practiced.json()["practice_records"][0]["dish"] == "炖肉"
    assert request(setup, "DELETE", f"/knowledge/{entry['id']}").status_code == 200
    assert request(setup, "GET", "/knowledge").json()["total"] == 0
    backups = request(setup, "GET", "/knowledge/backups").json()["items"]
    saved = next(item for item in backups if "knowledge-delete" in item["id"])
    assert request(setup, "POST", "/knowledge/backups/restore", json={"id": "../config.json"}).status_code == 404
    assert request(setup, "POST", "/knowledge/backups/restore", json={"id": saved["id"]}).json()["restored"]
    assert request(setup, "GET", "/knowledge").json()["total"] == 1
    assert (recipe / "recipe.json").read_bytes() == original


def test_knowledge_export_and_duplicate_merge(setup):
    one = kb.CookingKnowledgeEntry(id="one", title="焯水去腥", category="技巧", content="冷水下锅焯水，捞出后冲净浮沫。")
    two = kb.CookingKnowledgeEntry(id="two", title="肉类焯水去腥", category="技巧", content="冷水下锅焯水，捞出后冲净浮沫。", source_url="https://example.com/source")
    kb.save_knowledge_entries([one, two], setup.root)
    groups = request(setup, "GET", "/knowledge/duplicates")
    assert groups.status_code == 200
    assert len(groups.json()["groups"]) == 1
    merged = request(setup, "POST", "/knowledge/merge", json={"primary_id": "one", "duplicate_ids": ["two"]})
    assert merged.status_code == 200
    assert merged.json()["source_refs"][0]["url"] == "https://example.com/source"
    for kind in ("markdown", "csv", "anki"):
        result = request(setup, "POST", "/knowledge/export", json={"kind": kind}).json()
        downloaded = setup.client.get(result["url"])
        assert downloaded.status_code == 200
        assert "焯水" in downloaded.content.decode("utf-8-sig")
    assert request(setup, "POST", "/knowledge/export", json={"kind": "../../config"}).status_code == 422


def test_extraction_records_failure_continues_and_retries_only_failed(setup, monkeypatch):
    for recipe_id in ("one", "two", "three"):
        folder = setup.out / recipe_id
        folder.mkdir()
        (folder / "recipe.json").write_text('{"title":"original"}')
        setup.folders[recipe_id] = folder
    calls = []
    failing = {"two"}

    def extract(folders, options, root, skip_existing):
        folder = folders[0]
        calls.append(folder.name)
        if folder.name in failing:
            raise RuntimeError("fake model unavailable")
        return kb.KnowledgeBatchExtractionResult(kb.knowledge_base_path(root), [kb.KnowledgeBatchExtractionItem(folder, "done", added_count=1)], added_count=1)

    monkeypatch.setattr(kb, "extract_knowledge_from_folders", extract)
    original = {key: (folder / "recipe.json").read_bytes() for key, folder in setup.folders.items()}
    created = request(setup, "POST", "/knowledge/extract", json={"recipe_ids": list(setup.folders)}).json()
    done = finish(setup, created)
    assert done["status"] == "completed_with_errors"
    assert done["processed"] == 3
    assert calls == ["one", "two", "three"]
    failing.clear()
    resumed = request(setup, "POST", f"/settings/operations/{done['id']}/resume").json()
    assert finish(setup, resumed)["status"] == "completed"
    assert calls == ["one", "two", "three", "two"]
    assert {key: (folder / "recipe.json").read_bytes() for key, folder in setup.folders.items()} == original
    assert request(setup, "POST", "/knowledge/extract", json={"recipe_ids": ["missing"]}).status_code == 404
    assert admin.list_settings_operations(setup.ctx)[0]["status"] == "completed"


def test_interrupted_operations_can_resume_and_cannot_cross_libraries(setup, monkeypatch):
    operation_id = "a" * 32
    path = state_dir(setup.root) / "admin-operations" / f"{operation_id}.json"
    atomic_write_json(path, {"id": operation_id, "kind": "knowledge_extract", "out_dir": str(setup.out), "status": "running", "items": [], "arguments": {}, "created_at": "2026-01-01", "processed": 0, "total": 0})
    assert admin.get_settings_operation(setup.ctx, operation_id)["status"] == "interrupted"
    assert finish(setup, admin.resume_settings_operation(setup.ctx, operation_id))["status"] == "completed"
    raw = admin.get_settings_operation(setup.ctx, operation_id)
    raw.update(status="interrupted", out_dir=str(setup.root / "different"))
    atomic_write_json(path, raw)
    assert request(setup, "POST", f"/settings/operations/{operation_id}/resume").status_code == 409


def test_deployment_export_download_and_handoff_import_use_controlled_files(setup, monkeypatch):
    seen = []

    def export(out_dir, destination, project_root):
        assert out_dir == setup.out
        seen.append(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"synthetic-export")
        return SimpleNamespace(path=destination)

    monkeypatch.setattr(admin, "export_deployment_bundle", export)
    created = request(setup, "POST", "/settings/export").json()
    done = finish(setup, created)
    assert done["status"] == "completed", done
    assert setup.client.get(done["result"]["url"]).content == b"synthetic-export"
    assert request(setup, "GET", "/downloads/" + "b" * 32).status_code == 404
    assert not seen[0].exists()

    def import_package(path, out, project_root):
        assert path.is_relative_to(setup.root / "data" / "sources" / "admin-imports")
        assert out == setup.out
        raise ValueError("synthetic archive rejected")

    monkeypatch.setattr(admin, "import_handoff_bundle", import_package)
    imported = request(setup, "POST", "/settings/handoff/import", content=b"PKfake", headers={"content-type": "application/zip"}).json()
    result = finish(setup, imported)
    assert result["status"] == "failed"
    assert result["error"] == "synthetic archive rejected"
    assert request(setup, "POST", "/settings/handoff/import", content=b"bad").status_code == 422


def test_document_upload_uses_safe_name_and_migration_remains_preview(setup, monkeypatch):
    seen = []

    def extract(path, options, root):
        seen.append(path)
        assert path.parent == setup.root / "data" / "sources" / "admin-imports"
        assert path.read_text() == "test source"
        return kb.KnowledgeExtractionResult(kb.knowledge_base_path(root), [], 0, 0)

    monkeypatch.setattr(kb, "extract_knowledge_from_document", extract)
    created = request(setup, "POST", "/knowledge/documents", json={"name": "../../source.md", "content": base64.b64encode(b"test source").decode()}).json()
    assert finish(setup, created)["status"] == "completed"
    assert seen and seen[0].name.endswith("-source.md")
    assert request(setup, "POST", "/knowledge/documents", json={"name": "bad.py", "content": "eA=="}).status_code == 422
    legacy = setup.root / "outputs" / "old"
    legacy.mkdir(parents=True)
    (legacy / "recipe.json").write_text('{"title":"old"}')
    before = (legacy / "recipe.json").read_bytes()
    response = request(setup, "GET", "/settings/migration")
    assert response.status_code == 200
    assert response.json()["requires_offline"] is True
    assert "--migrate-data apply" in response.json()["command"]
    assert (legacy / "recipe.json").read_bytes() == before


def test_registered_operations_run_and_retry_with_persisted_arguments(setup):
    calls = []

    def handler(ctx, arguments):
        assert ctx.store.out_dir == setup.out
        calls.append(arguments["recipe_id"])
        if len(calls) == 1:
            raise RuntimeError("first fake failure")
        return {"done": True}

    admin.register_settings_operation("test_tools", handler)
    created = admin.enqueue_settings_operation(setup.ctx, "test_tools", {"recipe_id": "fake"})
    assert finish(setup, created)["status"] == "failed"
    finished = finish(setup, admin.resume_settings_operation(setup.ctx, created["id"]))
    assert finished["result"] == {"done": True}
    assert finished["processed"] == 1
    assert calls == ["fake", "fake"]
    with pytest.raises(HTTPException):
        admin.enqueue_settings_operation(setup.ctx, "not_registered", {})


def test_batch_archive_checks_each_revision_and_preserves_manual_destination(setup, monkeypatch):
    for recipe_id in ("first", "stale", "last"):
        folder = setup.out / recipe_id
        folder.mkdir()
        (folder / "recipe.json").write_text("original")
        setup.folders[recipe_id] = folder
    calls = []

    @dataclass
    class Result:
        note_path: Path

    def check_revision(folder, revision):
        assert revision == "expected"
        if folder.name == "stale":
            raise HTTPException(409, "菜谱已变化")

    def archive(folder, vault, *, conflict):
        assert conflict == "update"
        calls.append(folder.name)
        return Result(Path(vault) / f"{folder.name}.md")

    setup.ctx.check_revision = check_revision
    monkeypatch.setattr(admin, "archive_recipe_to_obsidian", archive)
    created = admin.start_settings_operation(setup.ctx, "recipe_archive", {}, items=[{"recipe_id": key, "revision": "expected"} for key in setup.folders])
    done = finish(setup, created)
    assert done["status"] == "completed_with_errors", done
    assert done["processed"] == 3
    assert calls == ["first", "last"]
    assert done["items"][1]["status"] == "failed"
    assert "菜谱已变化" in done["items"][1]["error"]
    assert all((folder / "recipe.json").read_text() == "original" for folder in setup.folders.values())


def test_native_operation_lock_detects_other_process_and_releases_on_exit(setup):
    operation_id = "c" * 32
    path = state_dir(setup.root) / "admin-operations" / f"{operation_id}.json"
    atomic_write_json(path, {"id": operation_id, "kind": "knowledge_extract", "out_dir": str(setup.out), "status": "running", "items": [], "arguments": {}, "created_at": "2026-01-01", "processed": 0, "total": 0})
    script = "from pathlib import Path; import sys; from bili_recipe_notes.admin_settings import _try_operation_lock; handle = _try_operation_lock(Path(sys.argv[1])); print('locked' if handle else 'failed', flush=True); sys.stdin.read()"
    process = subprocess.Popen([sys.executable, "-u", "-c", script, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=Path(admin.__file__).parent.parent)
    try:
        assert process.stdout.readline().strip() == "locked"
        assert admin.get_settings_operation(setup.ctx, operation_id)["status"] == "running"
        assert admin.resume_settings_operation(setup.ctx, operation_id)["status"] == "running"
        assert str(path) not in admin._RUNNING
    finally:
        process.communicate("", timeout=5)
    assert admin.get_settings_operation(setup.ctx, operation_id)["status"] == "interrupted"
    assert finish(setup, admin.resume_settings_operation(setup.ctx, operation_id))["status"] == "completed"


def test_concurrent_retries_start_only_one_worker(setup):
    started, release = threading.Event(), threading.Event()
    calls = []

    def handler(ctx, arguments):
        calls.append(arguments)
        started.set()
        assert release.wait(timeout=5)
        return {"done": True}

    operation_id = "d" * 32
    admin.register_settings_operation("concurrent_test", handler)
    path = state_dir(setup.root) / "admin-operations" / f"{operation_id}.json"
    atomic_write_json(path, {"id": operation_id, "kind": "concurrent_test", "out_dir": str(setup.out), "status": "failed", "items": [], "arguments": {}, "created_at": "2026-01-01", "processed": 0, "total": 1})
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(admin.resume_settings_operation, setup.ctx, operation_id) for _ in range(8)]
            for future in futures:
                assert future.result(timeout=5)["status"] in {"queued", "running"}
        assert started.wait(timeout=5)
        assert len(calls) == 1
    finally:
        release.set()
    assert finish(setup, {"id": operation_id})["status"] == "completed"
