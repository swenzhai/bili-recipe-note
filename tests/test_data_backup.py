from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import zipfile
from pathlib import Path

import pytest

from bili_recipe_notes import deployment
from bili_recipe_notes.data_backup import backup, restore
from bili_recipe_notes.mobile_sync import MobileSyncStore


@pytest.fixture
def kitchen(tmp_path: Path) -> Path:
    project = tmp_path / "kitchen"
    root = project / "data"
    folder = root / "recipes" / "鸡丁"
    folder.mkdir(parents=True)
    (folder / "recipe.json").write_text(json.dumps({"title": "鸡丁", "steps": []}), encoding="utf-8")
    store = MobileSyncStore(project)
    store.index_recipes()
    for name in ("household.json", "household.json.bak", "cover-generation.json", "access-control.json", "admin-setup-token"):
        (root / "state" / name).write_text('{}', encoding="utf-8")
    for name in ("runs/job/log.json", "runs/job/run.log", "tmp/work/image.png", "runs/job/best_frame.png",
                 "covers/demo/best.webp", "candidates/demo.json", "tasks/demo.json"):
        path = root / "recipes" / ".frame-selection" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{}")
    return project


def test_private_scripts_roundtrip_from_different_directory(kitchen: Path, tmp_path: Path) -> None:
    checkout = Path(__file__).resolve().parents[1]
    environment = dict(os.environ, BILI_RECIPE_DATA_DIR=str(kitchen / "data"))
    subprocess.run([str(checkout / "backup.sh")], cwd=tmp_path, env=environment, check=True)
    source = next((kitchen / "data/exports/backups").glob("*.zip"))
    subprocess.run([str(checkout / "restore.sh"), "--verify-only"], cwd=tmp_path, env=environment, check=True)
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        for name in ("household.json", "household.json.bak", "best_frame.png", "best.webp", "candidates/demo.json", "tasks/demo.json"):
            assert any(path.endswith("/" + name) for path in names)
        for name in ("cover-generation.json", "access-control.json", "admin-setup-token", "log.json", "run.log", "image.png"):
            assert not any(path.endswith("/" + name) for path in names)
    ordinary = deployment.export_deployment_bundle("data/recipes", project_root=kitchen)
    with zipfile.ZipFile(ordinary.path) as archive:
        assert not any("household.json" in name or "cover-generation.json" in name for name in archive.namelist())
    target = tmp_path / "destination" / "data"
    environment["BILI_RECIPE_DATA_DIR"] = str(target)
    subprocess.run([str(checkout / "restore.sh"), str(source)], cwd=tmp_path, env=environment, check=True)
    assert (target / "state/household.json").read_bytes() == b"{}"
    assert not (target / "exports/backups").exists()
    store = MobileSyncStore(target.parent)
    with sqlite3.connect(store.database_path) as connection:
        assert connection.execute("SELECT value FROM meta WHERE key='restore_epoch'").fetchone()[0]
        assert connection.execute("SELECT output_folder FROM recipes").fetchone()[0] == str(target / "recipes/鸡丁")


def test_rotation_only_retires_complete_backups_after_success(kitchen: Path, tmp_path: Path, monkeypatch) -> None:
    directory = tmp_path / "backups"
    first = backup(kitchen, directory, 0)
    second = backup(kitchen, directory, 0)
    unrelated = directory / "other.zip"
    unrelated.write_bytes(b"keep")
    with monkeypatch.context() as limited:
        limited.setattr(deployment, "MAX_DEPLOYMENT_FILES", 2)
        with pytest.raises(ValueError, match="数量"):
            backup(kitchen, directory, 1)
        assert first.path.exists() and first.checksum_path.exists()
    last = backup(kitchen, directory, 2)
    assert not first.path.exists() and not first.checksum_path.exists()
    assert second.path.exists() and last.path.exists() and unrelated.exists()


def test_incremental_spans_volumes_survives_rotation_and_checks_every_block(kitchen, tmp_path):
    folder = tmp_path / 'snapshots'
    root = kitchen / 'data/recipes'
    first = root / 'first.png'
    second = root / 'second.png'
    first.write_bytes(os.urandom(1500000))
    second.write_bytes(first.read_bytes())
    full = backup(kitchen, folder, 1, volume_mib=1)
    assert full.archive_size_bytes < 2600000
    assert len(list(folder.glob('*.pack'))) >= 2
    assert all(path.stat().st_size <= 1024**2 for path in folder.glob('*.pack'))
    first.unlink()
    (root / 'new.txt').write_bytes(b'new')
    delta = backup(kitchen, folder, 1, incremental=True, volume_mib=1)
    assert not full.path.exists() and delta.archive_size_bytes < full.archive_size_bytes / 2
    restored = tmp_path / 'restored'
    restore(restored, delta.path)
    assert (restored / 'data/recipes/second.png').read_bytes() == second.read_bytes()
    assert not (restored / 'data/recipes/first.png').exists()
    assert (restored / 'data/recipes/new.txt').read_bytes() == b'new'
    manifest = json.loads(delta.path.read_bytes())
    block = manifest['files']['recipes/second.png'][0]
    volume = folder / manifest['blocks'][block][0]
    volume.write_bytes(b'bad')
    with pytest.raises(ValueError, match='分卷校验失败'):
        restore(restored, delta.path, verify_only=True)
    with pytest.raises(ValueError, match='分卷校验失败'):
        backup(kitchen, folder, 1, incremental=True, volume_mib=1)
    assert delta.path.exists()


def test_scheduled_backup_is_opt_in_daily_and_starts_new_weekly_chain(kitchen):
    from datetime import datetime, timedelta, timezone
    from bili_recipe_notes import storage_maintenance as maintenance

    store = MobileSyncStore(kitchen)
    today = datetime(2026, 12, 18, tzinfo=timezone.utc)
    assert maintenance.maintain(store, scheduled=True, now=today) == {}
    maintenance.configure(store, maintenance.Retention(volumes=True))
    for days, expected_full in [(0, True), (1, False), (7, True)]:
        when = today + timedelta(days=days)
        state = maintenance.maintain(store, scheduled=True, now=when)
        manifest = kitchen / 'data/exports/backups' / state['last_volume']['name']
        assert json.loads(manifest.read_text())['full'] is expected_full
        restore(kitchen, manifest, verify_only=True)
        assert maintenance.maintain(store, scheduled=True, now=when) == {}
    assert len(maintenance.settings(store)['snapshots']) == 3


def test_corruption_and_failed_switch_leave_current_data_intact(kitchen: Path, tmp_path: Path, monkeypatch) -> None:
    result = backup(kitchen, tmp_path / "backups", 3)
    target = tmp_path / "target"
    state = target / "data/state"
    state.mkdir(parents=True)
    settings = state / "access-control.json"
    settings.write_bytes(b"local settings")
    with pytest.raises(ValueError, match="非空"):
        restore(target, result.path)
    checksum = result.checksum_path.read_bytes()
    result.checksum_path.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="SHA-256"):
        restore(target, result.path, replace=True)
    result.checksum_path.write_bytes(checksum)
    with monkeypatch.context() as failure:
        def fail_switch(staged, destination):
            raise OSError("switch failed")

        failure.setattr(Path, "replace", fail_switch)
        with pytest.raises(OSError, match="switch failed"):
            restore(target, result.path, replace=True)
    assert settings.read_bytes() == b"local settings"
    previous = restore(target, result.path, replace=True)
    assert previous and (previous / "state/access-control.json").read_bytes() == settings.read_bytes()
    assert settings.read_bytes() == b"local settings"
    assert (state / "household.json").exists()


def test_invalid_temporary_archive_never_overwrites_previous(kitchen: Path, tmp_path: Path, monkeypatch) -> None:
    destination = tmp_path / "previous.zip"
    destination.write_bytes(b"previous backup")
    monkeypatch.setattr(deployment, "MAX_MANIFEST_SIZE", 1)
    with pytest.raises(ValueError, match="清单过大"):
        deployment.export_deployment_bundle("data/recipes", destination, project_root=kitchen)
    assert destination.read_bytes() == b"previous backup"
    assert not list(tmp_path.glob("*.tmp"))


def test_oversize_and_duplicate_entries_rejected_before_extraction(kitchen: Path, tmp_path: Path, monkeypatch) -> None:
    archive = backup(kitchen, tmp_path / "backups", 0).path
    with monkeypatch.context() as limited:
        limited.setattr(deployment, "MAX_DEPLOYMENT_TOTAL_SIZE", 5)
        with pytest.raises(ValueError, match="大小超过"):
            deployment.validate_deployment_bundle(archive, extract_to=tmp_path / "staged")
    with zipfile.ZipFile(archive, "a") as bundle, pytest.warns(UserWarning, match="Duplicate name"):
        bundle.writestr(bundle.namelist()[0], b"duplicate")
    with pytest.raises(ValueError, match="重复文件名"):
        deployment.validate_deployment_bundle(archive, extract_to=tmp_path / "staged")
    assert not (tmp_path / "staged").exists()


def test_restore_refuses_running_project_and_symlink(kitchen: Path, tmp_path: Path, monkeypatch) -> None:
    from bili_recipe_notes import data_backup
    from bili_recipe_notes.stop_ui import Process

    result = backup(kitchen, tmp_path / "backups", 0)
    with monkeypatch.context() as linked:
        link = tmp_path / "linked"
        link.symlink_to(kitchen / "data", target_is_directory=True)
        linked.setenv("BILI_RECIPE_DATA_DIR", str(link))
        with pytest.raises(ValueError, match="拒绝替换"):
            restore(kitchen, result.path, replace=True)
    if Path("/proc").is_dir():
        monkeypatch.setattr(data_backup, "read_process", lambda pid: Process(pid, "0", kitchen, ("python", "-m", "bili_recipe_notes.ui_launcher")))
        with pytest.raises(ValueError, match="先停止"):
            restore(kitchen, result.path, replace=True)


@pytest.mark.parametrize("name", ["../escape", "data/../../escape", "data/..\\escape", "data/C:/escape", "data//escape"])
def test_restore_rejects_unsafe_paths_before_extraction(tmp_path: Path, name: str) -> None:
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("bili-recipe-notes/" + name, b"unexpected")
    with pytest.raises(ValueError, match="不安全路径"):
        deployment.validate_deployment_bundle(archive, extract_to=tmp_path / "staged")
    assert not (tmp_path / "staged").exists()
