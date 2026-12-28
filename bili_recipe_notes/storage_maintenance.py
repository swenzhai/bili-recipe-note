from __future__ import annotations

import hashlib
import logging
import re
import shutil
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import chain
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .data_paths import exports_dir, logs_dir, relocate_value, state_dir
from .database_backup import backup_database, backups
from .file_cache import file_fingerprint
from .link_retention import recycled
from .storage import StorageError, atomic_write_json, file_lock, read_json


class Retention(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    automatic: bool = False
    backups: bool = False
    volumes: bool = False
    failed_days: int = Field(default=14, ge=7, le=30)
    trash_days: int = Field(default=30, ge=7, le=365)
    export_days: int = Field(default=30, ge=7, le=365)
    log_days: int = Field(default=30, ge=7, le=365)
    versions: int = Field(default=3, ge=1, le=20)


def _state(store) -> Path:
    return state_dir(store.project_root) / 'maintenance.json'


def _load(store) -> dict:
    path = _state(store)
    state = read_json(path, expected_type=dict) if path.exists() else {}
    state['policy'] = Retention.model_validate(state.get('policy', {})).model_dump()
    state.setdefault('history', [])
    return state


def settings(store) -> dict:
    from .catalog import has_search
    with store._connect() as connection:
        page_size = connection.execute('PRAGMA page_size').fetchone()[0]
        health = {
            'version': connection.execute('PRAGMA user_version').fetchone()[0],
            'size': page_size * connection.execute('PRAGMA page_count').fetchone()[0],
            'reusable': page_size * connection.execute('PRAGMA freelist_count').fetchone()[0],
            'available': shutil.disk_usage(store.database_path.parent).free,
            'indexed': connection.execute('SELECT count(*) FROM admin_recipe_cards').fetchone()[0],
            'queued': connection.execute('SELECT count(*) FROM index_queue').fetchone()[0],
            'fts': has_search(connection),
        }
    return {**_load(store), 'snapshots': backups(store.project_root), 'database': health}


def configure(store, policy: Retention) -> dict:
    path = _state(store)
    with file_lock(path):
        state = _load(store)
        state['policy'] = policy.model_dump()
        atomic_write_json(path, state)
    return settings(store)


def _safe(path: Path) -> bool:
    return not path.is_symlink() and path.absolute() == path.resolve()


def _age_days(value, now: datetime) -> int:
    try:
        return (now - datetime.fromisoformat(value.replace('Z', '+00:00'))).days
    except (ValueError, TypeError, AttributeError):
        return -1


def _old_file(path: Path, now: datetime, days: int) -> bool:
    return _safe(path) and path.is_file() and path.stat().st_mtime < (now - timedelta(days=days)).timestamp()


def _referenced_directories(referenced: set[Path], root: Path, depth: int) -> set[Path]:
    """Group references once instead of scanning every asset for each removal candidate."""
    result = set()
    for path in referenced:
        if path.is_relative_to(root):
            parts = path.relative_to(root).parts
            if len(parts) >= depth:
                result.add(root.joinpath(*parts[:depth]))
    return result


def _evidence_digests(root: Path, key: str, manifest: Path) -> set[str]:
    """Check only recipes with otherwise removable old cover versions."""
    from .review_policy import AI_REVIEW_FILE_NAME, list_review_history

    relative = read_json(manifest, expected_type=dict)['folder']
    if (not isinstance(relative, str) or hashlib.sha256(relative.encode()).hexdigest()[:32] != key
            or not _safe(root / relative) or not (root / relative).resolve().is_relative_to(root.resolve())):
        raise ValueError('历史封面的菜谱目录无效')
    folder = root / relative
    records = [row['review'] for row in list_review_history(folder)]
    for path in (folder / AI_REVIEW_FILE_NAME, folder / (AI_REVIEW_FILE_NAME + '.bak')):
        if path.is_symlink():
            raise ValueError('审核记录不能是链接')
        if path.is_file():
            records.append(read_json(path, expected_type=dict))
    digests = set()
    for record in records:
        reading = record.get('reading_suggestion')
        if isinstance(reading, dict):
            for frame in reading.get('source_captions', []):
                if isinstance(frame, dict) and 'selected_frame' in frame:
                    digests.add(frame['sha256'])
    return digests


def _frame_targets(store, policy: dict, now: datetime, referenced: set[Path]):
    from .frame_selection_service import _manifest_view

    selection = store.out_dir / '.frame-selection'
    if not _safe(selection) or not selection.is_dir():
        return
    protected = set()
    for task in (selection / 'tasks').glob('frame-*.json'):
        if not _safe(task):
            return
        batch = read_json(task, expected_type=dict)
        if batch.get('status') not in {'completed', 'completed_with_errors'}:
            protected.update(hashlib.sha256(item['folder'].encode()).hexdigest()[:32] for item in batch['items'])
        elif _old_file(task.with_suffix('.log'), now, policy['log_days']):
            yield '已结束任务日志', task.with_suffix('.log')
    for manifest in chain((selection / 'candidates').glob('*.json*'), (selection / 'covers').glob('*/best.json*')):
        if manifest.suffix not in {'.json', '.bak'}:
            continue
        if not _safe(manifest):
            return
        try:
            data = read_json(manifest, expected_type=dict)
            for field in ('image_path', 'display_image_path'):
                if data.get(field):
                    referenced.add((selection / data[field]).resolve())
        except (StorageError, OSError, TypeError):
            protected.add(manifest.parent.name if manifest.name.startswith('best.') else manifest.name.split('.')[0])
    # A run is <tmp|runs>/<recipe key>/<run id>, including legacy referenced frames.
    referenced_runs = _referenced_directories(referenced, selection, 3)
    for run_file in chain((selection / 'tmp').glob('*/*/run.json'), (selection / 'runs').glob('*/*/run.json')):
        run = run_file.parent
        key = run.parent.name
        if (key in protected or run in referenced_runs or not _safe(run_file)
                or not re.fullmatch('[0-9a-f]{32}', key) or not re.fullmatch('[0-9a-f]{32}', run.name)):
            continue
        try:
            attempt = read_json(run_file, expected_type=dict)
            age = _age_days(attempt.get('finished_at'), now)
            if age < 0 or attempt.get('options', {}).get('keep_video'):
                continue
            if attempt.get('status') == 'failed':
                if age >= policy['failed_days']:
                    yield '过期失败任务', run
                continue
            if attempt.get('status') not in {'ok', 'not_found', 'needs_review', 'fallback'}:
                continue
            if age < policy['log_days'] and not (run / 'download').is_dir():
                continue
            candidate = read_json(run / 'candidate.json', expected_type=dict)
            latest = read_json(selection / 'candidates' / f'{key}.json', expected_type=dict)
            if candidate.get('run_id') != run.name or latest.get('folder') != candidate.get('folder'):
                continue
            view = _manifest_view(latest, selection)
            if view.get('image_path') and not Path(view['image_path']).is_relative_to(selection / 'covers') and not Path(view['image_path']).is_relative_to(selection / 'candidates'):
                continue
            if age >= policy['log_days']:
                yield '选帧中间文件及日志', run
            elif (run / 'download').is_dir():
                yield '已交付选帧下载', run / 'download'
        except (StorageError, OSError, ValueError, TypeError, KeyError):
            continue
    for area in ('covers', 'candidates'):
        for folder in (selection / area).glob('*'):
            key = folder.name
            if key in protected or not re.fullmatch('[a-f0-9]{32}', key) or not _safe(folder) or not folder.is_dir():
                continue
            manifests = [selection / 'covers' / key / 'best.json', selection / 'candidates' / f'{key}.json']
            try:
                if not all(manifest.is_file() for manifest in manifests):
                    continue
                pictures = sorted((image for image in folder.glob('*.webp') if re.fullmatch('[a-f0-9]{64}', image.stem)),
                                  key=lambda path: path.stat().st_mtime_ns, reverse=True)
                expired = [image for image in pictures[policy['versions']:]
                           if image not in referenced and _old_file(image, now, 1)]
                if not expired:
                    continue
                cited = _evidence_digests(store.out_dir, key, manifests[1])
                for image in expired:
                    if image.stem not in cited:
                        yield '历史封面', image
            except (StorageError, OSError, ValueError, TypeError, KeyError):
                continue


def _targets(store, policy, now):
    with store._connect() as connection:
        assets = [row[0] for row in connection.execute('SELECT path FROM assets')]
        # Equal digests can have multiple owners. Preserve fallback copies on reindex.
        paths = {store.out_dir / row[0] for row in connection.execute('SELECT path FROM index_images')}
    paths.update(store.project_root / path for path in chain(assets, relocate_value(assets, store.project_root)))
    referenced = {path.resolve() for path in paths}
    yield from _frame_targets(store, policy, now, referenced)
    trash = store.out_dir / '.recycle-bin'
    referenced_entries = _referenced_directories(referenced, trash, 1)
    for record in recycled(store.out_dir):
        if record['status'] == 'stored' and _age_days(record['created_at'], now) >= policy['trash_days']:
            entry = trash / record['id']
            if entry not in referenced_entries:
                yield '到期回收站', entry
    directory = exports_dir(store.project_root) / 'admin-downloads'
    for manifest in directory.glob('*.json'):
        if not re.fullmatch('[0-9a-f]{32}', manifest.stem) or not _old_file(manifest, now, policy['export_days']):
            continue
        name = read_json(manifest, expected_type=dict).get('file')
        if not isinstance(name, str) or not re.fullmatch(manifest.stem + r'\.[a-zA-Z0-9]+', name):
            continue
        if _old_file(directory / name, now, policy['export_days']):
            yield '过期管理导出', directory / name
            yield '过期管理导出', manifest
    for log in logs_dir(store.project_root).glob('*.log*'):
        if _old_file(log, now, policy['log_days']):
            yield '过期日志', log
    for task in (state_dir(store.project_root) / 'full-refresh').glob('full-*.json'):
        log = task.with_suffix('.log')
        if _old_file(log, now, policy['log_days']) and _safe(task) and read_json(task, expected_type=dict).get('status') in {'completed', 'completed_with_errors', 'failed'}:
            yield '已结束任务日志', log


def _plan(store, state, now):
    groups = defaultdict(lambda: {'bytes': 0, 'files': 0})
    targets = []
    digest = hashlib.sha256(str(state['policy']).encode())
    for group, target in sorted(_targets(store, state['policy'], now)):
        if not _safe(target):
            continue
        paths = sorted(target.rglob('*')) if target.is_dir() else [target]
        if any(path.is_symlink() for path in paths):
            continue
        targets.append(target)
        digest.update(str(target).encode())
        for path in paths:
            if path.is_file():
                info = path.stat()
                digest.update(repr((str(path), file_fingerprint(path))).encode())
                groups[group]['files'] += 1
                if info.st_nlink == 1:
                    groups[group]['bytes'] += info.st_blocks * 512 if hasattr(info, 'st_blocks') else info.st_size
    return {'revision': digest.hexdigest(), 'groups': [{'name': name, **group} for name, group in groups.items()],
            'total': sum(group['bytes'] for group in groups.values()), 'count': len(targets)}, targets


def maintain(store, *, revision: str | None = None, scheduled=False, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    path = _state(store)
    with file_lock(path, stale_after=86400):
        state = _load(store)
        policy = state['policy']
        if scheduled:
            if state.get('last_day') == now.date().isoformat() or not (policy['automatic'] or policy['backups'] or policy['volumes']):
                return {}
            if policy['backups'] or policy['volumes']:
                backup_database(store.project_root, store.database_path)
            if policy['volumes']:
                from .data_backup import backup
                if store.out_dir != state_dir(store.project_root).parent / 'recipes':
                    raise ValueError('定时分卷备份需要使用数据根目录下的 recipes')
                full = _age_days(state.get('last_full'), now) not in range(7)
                result = backup(store.project_root, exports_dir(store.project_root) / 'backups', 14,
                                incremental=not full, volume_mib=4096)
                if full:
                    state['last_full'] = now.isoformat()
                state['last_volume'] = {'name': result.path.name, 'bytes': result.archive_size_bytes,
                                        'files': result.file_count, 'time': now.isoformat()}
        if not scheduled or policy['automatic']:
            from .frame_selection_runner import _tasks
            with store.index_lock(), file_lock(_tasks(store.out_dir) / 'control', stale_after=3600):
                plan, targets = _plan(store, state, now)
                if not scheduled and revision is None:
                    return plan
                if not scheduled and revision != plan['revision']:
                    raise ValueError('可清理文件已发生变化，请重新预览')
                errors = []
                for target in targets:
                    try:
                        if not _safe(target):
                            raise ValueError('文件路径已变化')
                        if target.is_dir():
                            shutil.rmtree(target)
                        else:
                            target.unlink()
                    except (OSError, ValueError) as error:
                        errors.append(f'{target.name} {error}')
                record = {**plan, 'time': now.isoformat(), 'scheduled': scheduled, 'errors': errors}
                state['history'] = [record, *state['history']][:100]
        if scheduled:
            state['last_day'] = now.date().isoformat()
        atomic_write_json(path, state)
        return state


async def daily_maintenance(store):
    import asyncio

    while True:
        try:
            if _state(store).is_file():
                await asyncio.to_thread(maintain, store, scheduled=True)
        except Exception:
            logging.getLogger(__name__).exception('定时存储维护失败')
        await asyncio.sleep(900)
