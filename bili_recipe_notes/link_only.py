from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from .storage import atomic_write_json, file_lock, read_json

REASONS = ("纯广告", "节日祝福", "直播预告", "其他无菜谱内容")


def canonical_video_urls(values: list[str]) -> list[str]:
    """Accept Bilibili video addresses only; retain multi-part page identity."""
    result = {}
    for value in values:
        for line in value.splitlines():
            raw = line.strip()
            if not raw or raw.startswith("#"):
                continue
            if re.fullmatch(r"BV[0-9A-Za-z]{10}", raw):
                raw = "https://www.bilibili.com/video/" + raw
            parsed = urlparse(raw)
            if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.port:
                raise ValueError(f"无效的视频链接：{raw[:120]}")
            host = parsed.hostname
            if host in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
                match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10}|av[0-9]+)/?", parsed.path)
                if not match:
                    raise ValueError("请使用 Bilibili 视频链接，UP 主主页请在清单更新中填写")
                page = (parse_qs(parsed.query).get("p") or [""])[0]
                if page and (not page.isdigit() or int(page) < 1):
                    raise ValueError("视频分 P 参数无效")
                url = "https://www.bilibili.com/video/" + match[1]
                if page and int(page) > 1:
                    url += "?" + urlencode({"p": int(page)})
            elif host == "b23.tv" and re.fullmatch(r"/[A-Za-z0-9]+/?", parsed.path):
                url = "https://b23.tv/" + parsed.path.strip("/")
            else:
                raise ValueError("仅支持 Bilibili 视频或 b23.tv 分享链接")
            result[url] = None
    if not result:
        raise ValueError("请至少填写一个视频链接")
    return list(result)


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
