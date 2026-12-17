from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .storage import atomic_write_json, file_lock, read_json
from .video_sources import canonical_video_urls

REASONS = ("纯广告", "节日祝福", "直播预告", "其他无菜谱内容")


def video_key(url: str) -> str:
    key, = canonical_video_urls([url])
    return key


def source_key(value: str) -> str:
    raw = str(value or '').strip()
    try:
        raw = video_key(raw)
    except ValueError:
        pass
    parsed = urlparse(raw)
    if not parsed.netloc:
        return raw.rstrip('/')
    page = (parse_qs(parsed.query).get('p') or [''])[0].strip()
    normalized = parsed.netloc.lower() + parsed.path.rstrip('/')
    return f'{normalized}?p={page}' if page else normalized


def records(root: Path) -> dict:
    path = root / ".link-only" / "sources.json"
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError('仅保留链接记录不能是符号链接')
    return read_json(path, expected_type=dict) if path.exists() else {}


def reason_for(entries: dict, url: str) -> str | None:
    if entries:
        try:
            key = video_key(url)
        except ValueError:
            return None
        record = entries.get(key, {})
        return record.get('description') or record.get('reason')
    return None


def mark(root: Path, url: str, reason: str | None, description: str = '') -> dict:
    key = video_key(url)
    if reason is not None and reason not in REASONS:
        raise ValueError("请选择仅保留链接的原因")
    path = root / ".link-only" / "sources.json"
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError('仅保留链接记录不能是符号链接')
    with file_lock(path):
        entries = records(root)
        if reason is None:
            entries.pop(key, None)
        else:
            entries[key] = {"description": description.strip() or reason}
        atomic_write_json(path, entries, backup=False)
    return entries


def restore_queue_items(state, root: Path) -> None:
    from .batch_queue import BatchQueueItem
    entries = records(root)
    for index, item in enumerate(state.items):
        if (item.status == 'non_recipe' and (item.error or '').startswith('仅保留链接（')
                and not reason_for(entries, item.url)):
            state.items[index] = BatchQueueItem(url=item.url)
