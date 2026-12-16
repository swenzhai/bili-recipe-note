from __future__ import annotations

import hashlib
import re
import shutil
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import link_only
from .output_layout import iter_source_output_folders
from .storage import atomic_write_bytes, atomic_write_json, file_lock, read_json


def matching_outputs(root: Path, url: str):
    key = link_only.video_key(url)
    for folder in iter_source_output_folders(root):
        source = folder / 'source.json'
        if not source.is_file() or source.is_symlink():
            continue
        record = read_json(source, expected_type=dict)
        try:
            identity = link_only.video_key(str(record.get('source_url') or ''))
        except ValueError:
            continue
        if identity == key:
            yield folder, record


def _inside(root: Path, path: Path) -> Path:
    if path == root or not path.is_relative_to(root) or path.resolve() != path or path.is_symlink():
        raise ValueError('来源关联目录包含符号链接或路径有歧义')
    return path


def _paths(root: Path, folders: list[str]) -> list[Path]:
    paths = []
    for name in folders:
        relative = Path(name)
        if not relative.parts or relative.is_absolute() or any(part.startswith('.') for part in relative.parts):
            raise ValueError('来源目录无效')
        folder = _inside(root, root / relative)
        if (folder / 'dishes').exists():
            raise ValueError('该来源目录含多道菜，请逐项核对')
        digest = hashlib.sha256(relative.as_posix().encode()).hexdigest()
        key = digest[:32]
        selection = root / '.frame-selection'
        paths.append(folder)
        paths.extend(selection / group / key for group in ('covers', 'candidates', 'runs', 'tmp'))
        paths.extend(selection / 'candidates' / f'{key}{suffix}' for suffix in ('.json', '.json.bak'))
        paths.append(root / '.ai-review/history' / digest[:20])
        paths.append(root / '.dish-info/history' / hashlib.sha256(str(folder).encode()).hexdigest()[:20])
        paths.append(root / '.admin/cover-candidates' / hashlib.sha256(str(relative).encode()).hexdigest()[:24])
    return [_inside(root, path) for path in paths]


@contextmanager
def _idle(store, folders: list[str], url: str):
    from . import ai_review_runner, batch_runner, dish_info_runner, frame_selection_runner
    from .batch_queue import list_batch_states

    root = store.out_dir
    with ExitStack() as stack:
        for directory in ('.ai-review', '.dish-info', '.frame-selection/tasks'):
            stack.enter_context(file_lock(_inside(root, root / directory / 'control'), timeout=15))
        for batches in (ai_review_runner.list_ai_review_batches, dish_info_runner.list_dish_info_batches,
                        frame_selection_runner.list_frame_selection_batches):
            for state in batches(root):
                if state['active'] and any(item['folder'] in folders for item in state['items']):
                    raise ValueError('请先暂停包含该来源的审核、介绍或选帧任务')
        for batch in list_batch_states(store.project_root):
            if any(link_only.source_key(item.url) == link_only.source_key(url) for item in batch.items):
                runtime = batch_runner.get_background_batch_status(batch.batch_id, store.project_root)
                if runtime and runtime.status in {'running', 'paused'}:
                    raise ValueError('请等待该视频的采集任务结束')
        yield


def _bin(root: Path) -> Path:
    return _inside(root, root / '.recycle-bin')


def _entry(root: Path, identity: str) -> Path:
    if not re.fullmatch(r'[a-f0-9]{32}', identity):
        raise ValueError('回收记录标识无效')
    return _inside(root, _bin(root) / identity)


def _manifest(entry: Path) -> dict:
    data = read_json(_inside(entry, entry / 'manifest.json'), expected_type=dict)
    if data['id'] != entry.name or data['status'] not in {'pending', 'stored', 'restoring', 'restored'}:
        raise ValueError('无效的回收记录')
    return data


def recycled(root: Path) -> list[dict]:
    items = []
    for path in _bin(root).glob('*/manifest.json'):
        record = _manifest(_entry(root, path.parent.name))
        if record['status'] != 'restored':
            items.append({field: record[field] for field in ('id', 'url', 'description', 'created_at', 'status', 'folders')})
    return sorted(items, key=lambda item: item['created_at'], reverse=True)


def _transfer(store, entry: Path, record: dict, *, restore: bool) -> dict:
    root = store.out_dir
    url = record['url']
    source_list = _inside(root, root / '.link-only/sources.json')
    allowed = {path.relative_to(root).as_posix() for path in _paths(root, record['folders'])}
    moves = []
    for name in record['paths']:
        if name not in allowed:
            raise ValueError('回收记录目录与来源不匹配')
        live = _inside(root, root / name)
        saved = _inside(entry, entry / 'files' / name)
        source, target = (saved, live) if restore else (live, saved)
        if restore and record['status'] != 'stored' and not source.exists() and target.exists():
            continue
        if target.exists() or not source.exists():
            raise ValueError('原路径已有内容或回收文件缺失，已停止操作')
        moves.append((source, target))
    before = source_list.read_bytes() if source_list.exists() else None
    previous = record['status']
    record['status'] = 'restoring' if restore else 'pending'
    manifest = entry / 'manifest.json'
    atomic_write_json(manifest, record, backup=False)
    completed = []
    try:
        for source, target in moves:
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            completed.append((source, target))
        entries = link_only.mark(root, url, None if restore else record['reason'], record['description'])
        store._index_recipes(removed_source=None if restore else url)
    except Exception:
        for source, target in reversed(completed):
            target.rename(source)
        if before is None:
            source_list.unlink(missing_ok=True)
        else:
            atomic_write_bytes(source_list, before, backup=False)
        if restore:
            atomic_write_json(manifest, {**record, 'status': previous}, backup=False)
        else:
            shutil.rmtree(entry)
        raise
    record['status'] = 'restored' if restore else 'stored'
    atomic_write_json(manifest, record, backup=False)
    if restore:
        shutil.rmtree(entry)
    return entries


def update_marker(store, url: str, reason: str | None, description: str = '') -> dict:
    root = store.out_dir
    source_list = _inside(root, root / '.link-only/sources.json')
    before = source_list.read_bytes() if source_list.exists() else None
    entries = link_only.mark(root, url, reason, description)
    try:
        store._index_recipes()
    except Exception:
        if before is None:
            source_list.unlink(missing_ok=True)
        else:
            atomic_write_bytes(source_list, before, backup=False)
        raise
    return entries


def compact_source(store, url: str, reason: str, description: str) -> dict:
    url = link_only.video_key(url)
    if reason not in link_only.REASONS:
        raise ValueError('请选择仅保留链接的原因')
    root = store.out_dir
    with store.index_lock():
        found = list(matching_outputs(root, url))
        if not found:
            return update_marker(store, url, reason, description)
        folders = [folder.relative_to(root).as_posix() for folder, _ in found]
        with _idle(store, folders, url):
            paths = [path.relative_to(root).as_posix() for path in _paths(root, folders) if path.exists()]
            source = found[0][1]
            identity = uuid.uuid4().hex
            record = {'id': identity, 'folders': folders, 'paths': paths, 'status': 'pending', 'url': url,
                      'reason': reason, 'created_at': datetime.now(timezone.utc).isoformat(),
                      'description': description.strip() or source.get('description') or source.get('video_title') or reason}
            return _transfer(store, _entry(root, identity), record, restore=False)


def restore_entry(store, identity: str) -> dict:
    with store.index_lock():
        entry = _entry(store.out_dir, identity)
        record = _manifest(entry)
        with _idle(store, record['folders'], record['url']):
            return _transfer(store, entry, record, restore=True)
