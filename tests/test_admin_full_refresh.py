from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from bili_recipe_notes import admin_full_refresh
from bili_recipe_notes.admin_tasks import create_router
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.storage import atomic_write_json


def test_schedule_once_per_day_with_disk_check_and_creator_failure(tmp_path, monkeypatch):
    from bili_recipe_notes import admin_creator_worker, automation

    store = MobileSyncStore(tmp_path)
    now = datetime(2026, 1, 1, 5)
    atomic_write_json(tmp_path / 'data/creators/123-chef/creator.json', {'uid': 123})
    automation.tick(store, now)
    assert not automation._path(tmp_path).exists()
    automation.configure(tmp_path, automation.Automation(enabled=True))
    space = SimpleNamespace(free=0)
    monkeypatch.setattr(automation.shutil, 'disk_usage', lambda root: space)
    automation.tick(store, now.replace(hour=2))
    assert 'error' not in automation.read_state(tmp_path)
    automation.tick(store, now)
    assert '剩余空间' in automation.read_state(tmp_path)['error']
    space.free = 10 * 2**30
    launches = []
    child = {'batch_id': 'chef', 'active': False, 'status': 'failed'}
    monkeypatch.setattr(admin_creator_worker, 'start_creator_task', lambda root, url: launches.append(url) or child)
    monkeypatch.setattr(admin_creator_worker, 'list_creator_tasks', lambda root: [child])
    for day in (now, now + timedelta(days=1)):
        for attempt in range(5):
            automation.tick(store, day)
        state = automation.read_state(tmp_path)
        assert state['finished_day'] == day.date().isoformat()
        assert len(state['warnings']) == 1 and not state['error']
    assert launches == ['https://space.bilibili.com/123/video'] * 2
    assert len(admin_full_refresh.list_tasks(tmp_path)) == 2


def test_full_refresh_reuses_generation_and_resumes_only_paused_frames(tmp_path, monkeypatch):
    from bili_recipe_notes import admin_tasks, automation
    from bili_recipe_notes.batch_queue import create_batch_state, save_batch_state
    from test_mobile_sync import _recipe, _ai_review

    monkeypatch.chdir(tmp_path)
    store = MobileSyncStore(tmp_path)
    folder = _recipe(tmp_path, '鸡蛋')
    _ai_review(folder, classification='uncertain', visibility='visible')
    automation.configure(tmp_path, automation.Automation(introductions=False))
    process = SimpleNamespace(pid=os.getpid(), poll=lambda: 0)
    monkeypatch.setattr(admin_full_refresh, '_PROCESSES', {})
    # macOS also uses subprocess.run("ps") to determine the worker identity.
    monkeypatch.setattr(admin_full_refresh, 'subprocess', SimpleNamespace(
        Popen=lambda *args, **kwargs: process, DEVNULL=admin_full_refresh.subprocess.DEVNULL))
    monkeypatch.setattr(admin_full_refresh, '_new_video_urls', lambda *args: ['https://www.bilibili.com/video/BV1234567890'])
    state = admin_full_refresh.start_task(tmp_path, store.out_dir)
    batch = create_batch_state(state['urls'], {'out': str(store.out_dir)}, project_root=tmp_path)
    batch.items[0].status = 'done'
    batch.items[0].output_folder = str(folder)
    save_batch_state(batch, tmp_path)
    admin_full_refresh._update(tmp_path, state['id'], children={'generation': batch.batch_id})
    attempts = []
    queue = {'batch_id': 'frames', 'items': [], 'status': 'pending'}

    def resume(root, identity, retry_failed, **options):
        attempts.append(retry_failed)
        queue.update(status='completed' if retry_failed else 'paused', pause_reason='等待人工确认')
        return queue

    monkeypatch.setattr(admin_tasks.frames, 'start_frame_selection_batch', lambda *args, **kwargs: queue)
    monkeypatch.setattr(admin_tasks.frames, 'list_frame_selection_batches', lambda root: [queue])
    monkeypatch.setattr(admin_tasks.frames, 'resume_frame_selection_batch', resume)
    paused = admin_full_refresh.run_task(tmp_path, state['id'])
    assert paused['status'] == 'paused', paused.get('error')
    assert '等待人工确认' in paused['waiting']
    monkeypatch.setattr(admin_tasks.frames, 'start_frame_selection_batch', lambda *args, **kwargs: pytest.fail('重复创建选帧任务'))
    admin_full_refresh.start_task(tmp_path, store.out_dir, resume_id=state['id'])
    completed = admin_full_refresh.run_task(tmp_path, state['id'])
    assert completed['status'] == 'completed', completed.get('error')
    assert completed['children'] == paused['children']
    assert completed['report']['检查菜谱'] == 1
    assert attempts == [False, True]


def test_full_refresh_selects_new_links_but_skips_completed_and_non_recipe(tmp_path: Path) -> None:
    creator = tmp_path / "data/creators/123-chef"
    creator.mkdir(parents=True)
    (creator / "video_links.txt").write_text(
        "BV1newnewnew\nBV1oldoldold\nBV1nonrecipe\n", encoding="utf-8"
    )
    (creator / "creator.json").write_text(json.dumps({"uid": "123", "uploader": "Chef"}), encoding="utf-8")
    out_dir = tmp_path / "data/recipes"
    old = out_dir / "chef" / "old"
    old.mkdir(parents=True)
    atomic_write_json(old / "recipe.json", {
        "title": "菜", "steps": [{"title": "炒菜", "start_time": 0, "action": "炒熟"}],
        "source_url": "https://www.bilibili.com/video/BV1oldoldold", "tools": [],
        "ingredients": [], "seasonings": [], "summary_tips": [], "uncertain_points": [],
    })
    atomic_write_json(old / "job.json", {"status":"done"})
    atomic_write_json(old / "transcript.json", [{"text":"炒熟"}])
    (old / "note.md").write_text("菜谱")
    store = MobileSyncStore(tmp_path, out_dir=out_dir)
    store.set_video_classifications(["https://www.bilibili.com/video/BV1nonrecipe"], "non_recipe")

    assert admin_full_refresh._new_video_urls(tmp_path, out_dir, store) == [
        "https://www.bilibili.com/video/BV1newnewnew"
    ]


def test_full_refresh_endpoint_starts_durable_task(tmp_path: Path, monkeypatch) -> None:
    store = SimpleNamespace(project_root=tmp_path, out_dir=tmp_path / "data/recipes")
    context = SimpleNamespace(store=store, config=lambda: SimpleNamespace(out_dir=str(store.out_dir)))
    state = {"id": "full-0123456789abcdef", "kind": "full-refresh", "status": "running"}
    monkeypatch.setattr(admin_full_refresh, "start_task", lambda *args: state)
    app = FastAPI()
    app.include_router(create_router(context), prefix="/api/admin/v1")

    response = TestClient(app).post("/api/admin/v1/tasks/full-refresh", json={})

    assert response.status_code == 200
    assert response.json() == state


def test_full_refresh_excludes_link_only_across_aliases_and_preserves_other_parts(tmp_path):
    from bili_recipe_notes.link_only import mark

    creator = tmp_path / 'data/creators/123-chef'
    creator.mkdir(parents=True)
    address = 'https://www.bilibili.com/video/BV1234567890'
    (creator / 'video_links.txt').write_text(f'BV1234567890\n{address}?p=2\n')
    store = MobileSyncStore(tmp_path)
    mark(store.out_dir, address.replace('www.', 'm.') + '?p=1&share=copy', '节日祝福')
    assert admin_full_refresh._new_video_urls(tmp_path, store.out_dir, store) == [address + '?p=2']
    mark(store.out_dir, address, None)
    assert admin_full_refresh._new_video_urls(tmp_path, store.out_dir, store) == [address, address + '?p=2']
