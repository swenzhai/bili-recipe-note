from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from bili_recipe_notes import admin_full_refresh
from bili_recipe_notes.admin_tasks import create_router
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.storage import atomic_write_json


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
