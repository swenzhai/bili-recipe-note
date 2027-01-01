from __future__ import annotations

import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .automation import resource_slot
from .data_paths import data_root
from .storage import read_json
from .video_sources import douyin_source, resolve_video_url

# Only an individual browser response is buffered. Complete, verified ranges stream to disk.
MAX_VIDEO_BYTES = 96 * 1024 * 1024
MAX_TRACK_BYTES = 512 * 1024 * 1024
INSTALL_HELP = "请在服务环境安装 Playwright 并运行 python -m playwright install chromium，或配置 BILI_RECIPE_CHROMIUM"


@contextmanager
def workspace(url: str):
    if not douyin_source(url):
        yield None
        return
    parent = data_root() / "tmp" / "douyin"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        yield Path(directory) / "video.mp4"


def _complete_length(response, limit: int) -> int:
    headers = response.headers
    size = headers.get("content-length", "")
    if (not size.isascii() or not size.isdecimal() or len(size) > 12 or int(size) <= 0
            or headers.get("content-type", "").split(";")[0] != "video/mp4"
            or headers.get("content-encoding", "identity") != "identity"):
        raise ValueError("抖音播放器未提供可校验的 MP4 文件")
    length = int(size)
    if length > limit:
        raise ValueError(f"抖音单条视频超过 {limit // 1024**2} MiB 限制")
    complete_range = f"bytes 0-{length - 1}/{length}"
    if not (response.status == 200 and not headers.get("content-range")
            or response.status == 206 and headers.get("content-range") == complete_range):
        raise ValueError("抖音仅提供部分视频，或声明范围不完整")
    return length


def _complete_media(response) -> bytes:
    length = _complete_length(response, MAX_VIDEO_BYTES)
    data = response.body()
    if len(data) != length:
        raise ValueError("抖音视频接收不完整，请重试")
    return data


_PUBLIC_CDN = re.compile(r'[a-z0-9-]+\.douyinvod\.com')
_VERSION_HEADERS = ('etag', 'last-modified', 'content-md5')


def _file_hint(media, matching) -> str:
    """Report delivery constraints without logging a media URL, header or token."""
    player = '公开嵌入页' if media.get('embedded') else '作品页'
    service = 'douyinvod.com' if _PUBLIC_CDN.fullmatch(urlsplit(media['src']).netloc) else '其他媒体域'
    parts = [player, service]
    if len(matching) == 1:
        response = matching[0]
        try:
            _complete_length(response, MAX_TRACK_BYTES)
            parts.append('完整长度')
        except ValueError:
            parts.append('未核实完整长度')
        parts.append('有版本' if any(response.headers.get(k) for k in _VERSION_HEADERS) else '无版本')
    return '、'.join(parts)


def _stream_public_file(page, player, source, media, response, destination, *, post_author=None):
    """Stream only the exact public MP4 playing on a checked post or embed.

    Chromium buffers a moving window of a long recording. Waiting for the end
    of the buffer and asking Playwright to copy the entire body is unreliable.
    """
    from http.client import HTTPException, HTTPSConnection

    address = urlsplit(response.url)
    if (media["restricted"] or response.request.resource_type != "media"
            or response.url != media["src"] or address.scheme != 'https'
            or not _PUBLIC_CDN.fullmatch(address.netloc)
            or not address.path.startswith('/') or address.path.startswith('//') or address.fragment):
        raise ValueError("未核对到当前抖音作品的公开单文件")
    length = _complete_length(response, MAX_TRACK_BYTES)
    version = {key: response.headers[key] for key in _VERSION_HEADERS if response.headers.get(key)}
    if not version:
        raise ValueError("抖音公开单文件缺少可核对的版本标识")
    if shutil.disk_usage(destination.parent).free < length + 64 * 1024**2:
        raise ValueError("临时目录空间不足，无法完整保存抖音视频")
    _check_player(page, player, source, media)
    _check_landing(page, None)
    details = None
    if not media.get("embedded"):
        if post_author is None or page.url != source.url:
            raise ValueError("抖音公开单文件需要核对作品页")
        item = _matching_collection_item(source, media, post_author)
        if not item:
            raise ValueError("抖音公开单文件与已核对清单的作者或时长不符")
        details = _embed_details(source, item)
        _check_dimensions(media, details)
        _check_player(page, player, source, media)
        _check_landing(page, None)
    client = HTTPSConnection(address.netloc, timeout=25)
    try:
        # No credentials, no redirects, no synthetic byte ranges or other URLs.
        try:
            client.request("GET", address.path + ("?" + address.query if address.query else ""))
            stream = client.getresponse()
        except (OSError, HTTPException, ValueError):
            raise RuntimeError("抖音公开单文件连接失败") from None
        if stream.status != 200 or _complete_length(stream, MAX_TRACK_BYTES) != length:
            raise ValueError("抖音公开单文件与播放器所示长度或响应不符")
        if any(value != stream.headers.get(key) for key, value in version.items()):
            raise ValueError("抖音公开单文件与播放器所示版本不符")
        deadline = time.monotonic() + 600
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            path = Path(temp) / "public.mp4"
            with path.open("xb") as out:
                next_check = 0
                while out.tell() < length:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("抖音公开单文件接收超时")
                    if out.tell() >= next_check:
                        next_check = out.tell() + 8 * 1024**2
                        _check_player(page, player, source, media)
                        _check_landing(page, None)
                    chunk = stream.read(min(length - out.tell(), 1024**2))
                    if not chunk or len(chunk) > length - out.tell():
                        raise ValueError("抖音公开单文件接收不完整")
                    out.write(chunk)
                if stream.read(1):
                    raise ValueError("抖音公开单文件长度超过声明")
            _check_player(page, player, source, media)
            _check_landing(page, None)
            _validate_public_file(path, media)
            path.replace(destination)
    except (OSError, HTTPException):
        raise RuntimeError("抖音公开单文件接收或保存失败") from None
    finally:
        client.close()
    return details


def _validate_public_file(path, media):
    import av

    with av.open(str(path), format="mp4") as video:
        if (len(video.streams.video) != 1 or len(video.streams.audio) != 1 or not video.duration
                or abs(video.duration / av.time_base - media["duration"]) > 0.5):
            raise ValueError("抖音单文件的音视频或时长与播放器不符")
        track = video.streams.video[0]
        if (track.width, track.height) != (media["width"], media["height"]):
            raise ValueError("抖音单文件的画面尺寸与播放器不符")
        if next(video.decode(video=0), None) is None:
            raise ValueError("抖音单文件画面无法解码")
        video.seek(0)
        if next(video.decode(audio=0), None) is None:
            raise ValueError("抖音单文件音频无法解码")


def _validate_media(path: Path, expected_duration: float) -> None:
    import av

    with av.open(str(path), format="mp4") as container:
        if not container.streams.video or not container.duration or not math.isfinite(expected_duration):
            raise ValueError("抖音视频缺少有效画面或时长")
        if abs(container.duration / av.time_base - expected_duration) > 0.5:
            raise ValueError("抖音视频时长与播放器不符")
        if next(container.decode(video=0), None) is None:
            raise ValueError("抖音视频无法解码")


def saved_video(folder: Path, url: str) -> Path | None:
    video = folder / 'media' / 'video.mp4'
    source_path = folder / 'source.json'
    if (not douyin_source(url) or video.is_symlink() or video.parent.is_symlink() or not video.is_file()
            or source_path.is_symlink() or not source_path.is_file()):
        return None
    source = read_json(source_path, expected_type=dict)
    if source.get('source_url') != url or not source.get('duration'):
        return None
    _validate_media(video, float(source['duration']))
    return video


def _indexed_media_end(header: bytes, total: int) -> int:
    position = 0
    while position + 8 <= len(header):
        length, kind = struct.unpack_from('>I4s', header, position)
        if length < 8 or position + length > len(header):
            break
        position += length
        if kind != b'sidx':
            continue
        index = header[position - length + 8:position]
        if len(index) < 24 or index[0] not in (0, 1):
            break
        entries = 24 if index[0] == 0 else 32
        if len(index) < entries:
            break
        count = int.from_bytes(index[entries - 2:entries], 'big')
        if not count or entries + count * 12 != len(index):
            break
        offset = int.from_bytes(index[16:20] if index[0] == 0 else index[20:28], 'big')
        sizes = [entry[0] for entry in struct.iter_unpack('>III', index[entries:])]
        end = position + offset + sum(sizes)
        if min(sizes) > 0 and max(sizes) < 2**31 and end <= total:
            return end
        raise ValueError('抖音分段索引与媒体大小不一致')
    return total


class _TrackConflict(ValueError):
    """Discard this entire playback. No track may be selected by guesswork."""


def _append_segment(response, tracks, directory, *, defer_gaps=False):
    """Append a verified contiguous segment, returning False only for a deferred gap."""
    parsed = urlsplit(response.url)
    if (parsed.scheme != 'https' or not _PUBLIC_CDN.fullmatch(parsed.netloc)
            or response.status != 206 or response.request.resource_type != 'fetch'
            or response.headers.get('content-type', '').split(';')[0] not in {'video/mp4', 'audio/mp4'}):
        return
    match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('content-range', ''))
    if not match:
        raise ValueError('抖音媒体分段缺少有效范围')
    start, end, total = map(int, match.groups())
    if not start <= end < total:
        raise ValueError('抖音媒体分段超出轨道范围')
    # HTTP/2 and chunked transfers can omit Content-Length. Content-Range
    # and the exact byte count below are mandatory for every response.
    stated = response.headers.get("content-length")
    if stated is not None and stated != str(end - start + 1):
        raise _TrackConflict("抖音媒体分段声明长度与字节范围不符")
    if end - start + 1 > MAX_VIDEO_BYTES:
        raise ValueError("抖音单个媒体分段超过 96 MiB 限制")
    if response.url not in tracks:
        if len(tracks) >= 2:
            raise _TrackConflict('无法唯一确认当前抖音视频的音视频轨道')
        combined = sum(size for _, size, _ in tracks.values()) + total
        if combined > MAX_TRACK_BYTES:
            raise ValueError('抖音音视频轨道合计超过 512 MiB 限制')
        # Allow space for both tracks and the remuxed copy, including container overhead.
        if shutil.disk_usage(directory).free < combined * 2 + 64 * 1024 * 1024:
            raise ValueError('临时目录空间不足，无法完整保存并合并抖音音视频轨道')
        tracks[response.url] = (directory / f'track-{len(tracks)}.mp4', total, total)
    path, size, _ = tracks[response.url]
    offset = path.stat().st_size if path.exists() else 0
    if total != size:
        raise ValueError('抖音媒体轨道总长度不一致')
    if start > offset:
        if defer_gaps:
            return False
        raise ValueError('抖音媒体分段不连续或总长度不一致')
    content = response.body()
    if len(content) != end - start + 1:
        raise ValueError('抖音媒体分段接收不完整')
    # Browser retries can replay a range or begin within the previous one.
    # Verify all duplicate bytes before accepting any suffix.
    if start < offset:
        overlap = min(offset - start, len(content))
        with path.open('rb') as previous:
            previous.seek(start)
            if previous.read(overlap) != content[:overlap]:
                raise ValueError('抖音媒体重叠分段内容不一致')
        if overlap == len(content):
            return
        content = content[overlap:]
    if not offset:
        tracks[response.url] = (path, size, _indexed_media_end(content, total))
    with path.open('ab') as stream:
        stream.write(content)


def _same_post(address, source, media):
    return address == _embed_url(source) if media.get('embedded') else douyin_source(address) == source


def _check_player(page, player, source, media):
    if not _same_post(page.url, source, media) or not player.evaluate("""(video, src) => video.isConnected &&
        video.currentSrc === src && !video.error && !video.mediaKeys && !video.controlsList.contains('nodownload')
        && (""" + _POST_PLAYER + """)() === video""", media['src']):
        raise ValueError('抖音页面切换了视频或播放受限，已停止采集')


def _collect_tracks(page, player, source, media, responses, directory):
    tracks = {}
    page.wait_for_timeout(1500)
    player.evaluate('video => {video.playbackRate = 2}')
    deadline = time.monotonic() + min(media['duration'], 600) + 45
    while time.monotonic() < deadline:
        _check_player(page, player, source, media)
        # HTTP/2 may deliver a later range first. Hold only response handles,
        # never body bytes, and never finish if any range is still missing.
        for _ in range(len(responses)):
            response = responses.pop(0)
            if _append_segment(response, tracks, directory, defer_gaps=True) is False:
                responses.append(response)
        if len(responses) > 32:
            raise ValueError('抖音媒体分段不连续，已停止等待缺段')
        if (not responses and len(tracks) == 2
                and all(path.stat().st_size in (size, end) for path, size, end in tracks.values())):
            return [path for path, _, _ in tracks.values()]
        page.wait_for_timeout(500)
    if responses:
        raise ValueError('抖音媒体分段不连续，未等到缺失的分段')
    raise ValueError('抖音未能完整播放两条媒体轨道')


def _merge_tracks(paths, media, destination):
    import av

    tracks = {}
    for path in paths:
        with av.open(str(path), format='mp4') as container:
            if (len(container.streams) != 1 or not container.duration
                    or abs(container.duration / av.time_base - media['duration']) > 0.5):
                raise ValueError('抖音媒体轨道数量或时长与播放器不符')
            stream = container.streams[0]
            if stream.type == 'video' and (stream.width, stream.height) != (media['width'], media['height']):
                raise ValueError('抖音视频分辨率与播放器不符')
            if next(container.decode(stream), None) is None:
                raise ValueError('抖音媒体轨道无法解码')
            tracks[stream.type] = path
    if tracks.keys() != {'video', 'audio'}:
        raise ValueError('抖音媒体缺少画面或音频')
    command = ['ffmpeg', '-nostdin', '-v', 'error']
    for kind in ('video', 'audio'):
        command.extend(['-protocol_whitelist', 'file', '-f', 'mov', '-i', str(tracks[kind])])
    command.extend(['-map', '0:v:0', '-map', '1:a:0', '-c', 'copy', str(destination)])
    if subprocess.run(command, capture_output=True, timeout=60).returncode:
        raise ValueError('抖音音视频轨道合并失败')
    if destination.stat().st_size > MAX_TRACK_BYTES:
        raise ValueError('抖音合并视频超过 512 MiB 限制')


# A profile decoration may start playing before the actual post (a silent
# 1080p clip displayed at 10 × 10 CSS pixels). Judge the visible player, not
# the encoded resolution or the first video in document order.
_VISIBLE_VIDEOS = """() => Array.from(document.querySelectorAll('video')).filter(video => {
        if (!video.checkVisibility({opacityProperty: true, visibilityProperty: true}))
            return false;
        const rect = video.getBoundingClientRect();
        return Math.min(rect.right, innerWidth) - Math.max(rect.left, 0) >= 100 &&
            Math.min(rect.bottom, innerHeight) - Math.max(rect.top, 0) >= 100;
    })"""
_POST_PLAYER = """() => {
    const visible = (""" + _VISIBLE_VIDEOS + """)().filter(video =>
        !video.paused && video.currentTime > 0 && video.videoWidth && video.videoHeight &&
        Number.isFinite(video.duration));
    return visible.length === 1 ? visible[0] : null;
}"""


def _missing_player_reason(page, response) -> str:
    # Never put page text, session data, redirects or signed media URLs in a task log.
    status = getattr(response, "status", None)
    if isinstance(status, int) and 400 <= status <= 599:
        return f"作品页 HTTP {status}"
    state = page.evaluate("""() => {
        const text = document.title + ' ' + (document.body?.innerText || '');
        if (/安全验证|验证码验证|验证后继续|完成验证|验证中|拖动滑块|请进行验证/.test(text)) return 'challenge';
        if (/该作品已删除|作品不存在|作者已设为私密|作品暂时无法查看|该作品无法播放/.test(text)) return 'unavailable';
        if (/登录后(即可|才能|才可)?(观看|播放|查看该作品)|请登录后观看/.test(text)) return 'login';
        if (/网络错误|网络异常|加载失败|请求失败|页面异常/.test(text)) return 'network';
        if (!document.body?.innerText.trim()) return 'empty';
        if (!document.querySelector('video')) return 'no_player';
        return 'hidden';
    }""")
    reasons = {
        "challenge": "作品页要求安全验证",
        "unavailable": "此作品暂不可见",
        "login": "作品页提示需要登录才能观看",
        "network": "作品页提示网络或加载失败",
        "empty": "作品页未显示内容",
        "no_player": "作品页未加载播放器",
    }
    return reasons.get(state, "未显示主视频") if isinstance(state, str) else "未显示主视频"


class _LandingPage(RuntimeError):
    """Fresh guest sessions can land on the recommendations page before playback starts."""


def _check_landing(page, navigation):
    reason = _missing_player_reason(page, navigation)
    if reason not in {"未显示主视频", "作品页未加载播放器", "作品页未显示内容"}:
        raise RuntimeError(f"抖音未打开指定作品，{reason}")


def _embed_url(source):
    return f"https://open.douyin.com/player/video?vid={source.video_id}&autoplay=0"


def _embed_details(source, item):
    """Use the documented public iframe API. Never load HTML or URLs supplied by the response."""
    from http.client import HTTPException, HTTPSConnection

    client = HTTPSConnection("open.douyin.com", timeout=12)
    try:
        client.request("GET", "/api/douyin/v1/video/get_iframe_by_video?video_id=" + source.video_id)
        response = client.getresponse()
        body = response.read(64 * 1024 + 1)
        if response.status != 200 or len(body) > 64 * 1024:
            raise ValueError
        result = json.loads(body)
        data = result["data"]
        title = data["video_title"]
        if (type(result["err_no"]) is not int or result["err_no"] != 0 or not isinstance(title, str) or not title.strip()
                or re.findall(r'\ssrc="([^"]+)"', data["iframe_code"]) != [_embed_url(source)]
                or any(type(data[k]) is not int or data[k] <= 0 for k in ("video_width", "video_height"))):
            raise ValueError
        return {**item, "title": title.strip(), "width": data["video_width"], "height": data["video_height"]}
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        raise RuntimeError("抖音未提供可核对的公开嵌入播放器") from None
    finally:
        client.close()


def _read_embed(page, source, destination, item):
    details = _embed_details(source, item)
    # No active listener or incomplete tracks from the previous page.
    page.goto("about:blank", wait_until="load", timeout=5000)
    return _read_player(page, source, destination, embed=details)


def _public_player(context, source, destination):
    from .creator_lists import checked_collection_video
    page = context.new_page()
    try:
        for attempt in range(2):
            try:
                return _read_player(page, source, destination)
            except _LandingPage:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                page.wait_for_timeout(3000)
                # Sign-in/verification notices can render after initial navigation.
                _check_landing(page, None)
                if attempt == 0:
                    page.goto("about:blank", wait_until="load", timeout=5000)
                    continue
                item = checked_collection_video(source.url)
                if not item:
                    raise
                return _read_embed(page, source, destination, item)
    finally:
        page.close()


def _resume_checked_player(page, source, embed, navigation):
    """Request normal playback once on the sole visible, checked public post."""
    from .creator_lists import checked_collection_video

    if not _same_post(getattr(page, 'url', ''), source, {'embedded': bool(embed)}):
        return False
    item = embed or checked_collection_video(source.url)
    if not item:
        return False
    _check_landing(page, navigation)
    return page.evaluate("""({address, duration}) => {
        const views = (""" + _VISIBLE_VIDEOS + """)();
        if (location.href !== address || views.length !== 1) return false;
        const v = views[0];
        if (!v.paused || v.ended || v.error || v.mediaKeys || v.controlsList.contains('nodownload')
            || !Number.isFinite(v.duration) || Math.abs(v.duration - duration) > 1.5) return false;
        v.play().catch(() => {});
        return true;
    }""", {'address': _embed_url(source) if embed else source.url, 'duration': item['duration']}) is True


def _matching_collection_item(source, media, author):
    from .creator_lists import checked_collection_video

    item = checked_collection_video(source.url)
    if (not item or not math.isfinite(media['duration']) or abs(media['duration'] - item['duration']) > 1.5
            or (author.get('id') and author['id'] != item['uploader_id'])):
        return None
    return item


def _check_dimensions(media, details):
    if (media.get('ended') or media.get('error')
            or not math.isfinite(media['duration']) or abs(media['duration'] - details['duration']) > 1.5
            or not media['width'] or not media['height']
            or abs(media['width'] / media['height'] - details['width'] / details['height']) > 0.01):
        raise ValueError("抖音公开播放器与已核对作品的时长或画面比例不符")


def _read_single_file(page, player, source, media, responses, destination, author, navigation):
    from playwright.sync_api import TimeoutError

    def matching_files():
        return [r for r in responses if r.url == media["src"] and r.request.resource_type == "media"]

    if _PUBLIC_CDN.fullmatch(urlsplit(media["src"]).netloc):
        matching = matching_files()
        if media.get("embedded") or (matching and _complete_length(matching[0], MAX_TRACK_BYTES) > MAX_VIDEO_BYTES):
            if len(matching) != 1:
                raise ValueError("无法唯一确定抖音公开单文件响应")
            _check_landing(page, navigation)
            if media.get("embedded"):
                return _stream_public_file(page, player, source, media, matching[0], destination)
            return _stream_public_file(page, player, source, media, matching[0], destination, post_author=author)
    try:
        page.wait_for_function("""video => video.buffered.length &&
            video.buffered.end(video.buffered.length - 1) >= video.duration - 0.1""", arg=player, timeout=60000)
    except TimeoutError:
        _check_player(page, player, source, media)
        matching = matching_files()
        sizes = set()
        for item in matching:
            size = (item.headers.get('content-range', '').rsplit('/', 1)[-1] if item.status == 206
                    else item.headers.get('content-length', ''))
            if size.isascii() and size.isdecimal() and len(size) < 13:
                sizes.add(int(size))
        total = f'{sizes.pop() / 1024**2:.1f} MiB' if len(sizes) == 1 else '大小未确定'
        raise RuntimeError(f"抖音单文件播放缓冲超时，收到 {len(matching)} 个对应响应，{total}"
                           f"（{_file_hint(media, matching)}）") from None
    matching = matching_files()
    if not matching:
        raise ValueError("未获取到当前抖音视频的公开播放内容")
    destination.write_bytes(_complete_media(matching[0]))


def _read_player(page, source, destination, *, embed=None):
    responses = []

    def on_response(response):
        if response.request.resource_type in {"media", "fetch"} and response.ok:
            responses.append(response)

    page.on("response", on_response)
    from playwright.sync_api import TimeoutError
    try:
        navigation = page.goto(_embed_url(source) if embed else source.url, wait_until="domcontentloaded", timeout=30000)
    except TimeoutError:
        raise RuntimeError("抖音作品页加载超时，请稍后重试") from None
    embed_ready = False
    try:
        if embed:
            if page.url != _embed_url(source):
                raise ValueError("抖音公开播放器跳转，未读取其他页面")
            _check_landing(page, navigation)
            # Wait for metadata before interacting: the visible element can precede
            # the player's controls and even belong to a still-loading video.
            visible = page.wait_for_function("""() => {
                const videos = (""" + _VISIBLE_VIDEOS + """)();
                return videos.length === 1 && Number.isFinite(videos[0].duration) &&
                    videos[0].videoWidth && videos[0].videoHeight && videos[0];
            }""", timeout=15000)
            _check_landing(page, navigation)
            if page.url != _embed_url(source):
                raise ValueError("抖音公开播放器切换了视频")
            metadata = visible.evaluate("""video => ({duration: video.duration, width: video.videoWidth,
                height: video.videoHeight, restricted: !!video.mediaKeys ||
                    video.controlsList.contains('nodownload'), ended: video.ended, error: !!video.error})""")
            if metadata['restricted']:
                raise ValueError("该视频受限或没有公开的完整视频文件")
            _check_dimensions(metadata, embed)
            embed_ready = True
            if visible.evaluate("video => video.paused"):
                # A play overlay may receive the click instead of the video.
                # Don't click through a dialog, a link, or unrelated controls.
                center = visible.evaluate("""(video, address) => {
                    if (location.href !== address || !video.isConnected || !video.paused ||
                        video.mediaKeys || video.error || video.ended || video.controlsList.contains('nodownload'))
                        return null;
                    const r = video.getBoundingClientRect();
                    const x = r.left + r.width / 2, y = r.top + r.height / 2;
                    const hit = document.elementFromPoint(x, y);
                    if (!hit || hit.closest('a, [role=link], form, iframe, input, dialog, [role=dialog], [aria-modal=true]'))
                        return null;
                    const control = hit.closest('button, [role=button]');
                    if (control && !/^(播放|播放视频|play|play video)$/i.test(
                        (control.getAttribute('aria-label') || control.title || control.innerText || '').trim()))
                        return null;
                    return {x, y};
                }""", _embed_url(source))
                if not center or page.url != _embed_url(source):
                    raise ValueError("抖音公开播放器未显示可核对的播放区域")
                page.mouse.click(center['x'], center['y'])
        # Avoid waiting on, or accepting media from, an unrelated recommendation.
        waiting = """() => (location.origin === 'https://www.douyin.com'
            && location.pathname === '/jingxuan') || (""" + _POST_PLAYER + """)()"""
        try:
            player = page.wait_for_function(waiting, timeout=35000)
        except TimeoutError:
            if embed or not _resume_checked_player(page, source, embed, navigation):
                raise
            player = page.wait_for_function(waiting, timeout=12000)
        current = urlsplit(page.url)
        if (current.scheme, current.netloc, current.path) == ("https", "www.douyin.com", "/jingxuan"):
            page.remove_listener("response", on_response)
            _check_landing(page, navigation)
            modal = parse_qs(current.query, keep_blank_values=True).get("modal_id")
            hint = ("作品弹窗仍未进入详情页" if modal == [source.video_id]
                    else "作品编号不符" if modal else "推荐页没有作品编号")
            raise _LandingPage(f"抖音跳转到推荐页，未播放指定作品（{hint}）")
    except TimeoutError:
        videos = page.evaluate("""() => (""" + _VISIBLE_VIDEOS + """)().map(v => v.paused)""")
        if not videos:
            reason = _missing_player_reason(page, navigation)
        elif embed and not embed_ready:
            _check_landing(page, navigation)
            reason = "尚未取得唯一主视频的时长和画面尺寸"
        elif all(videos):
            reason = "主视频处于暂停状态"
        else:
            reason = "不能确定唯一正在播放的主视频"
        location = "公开嵌入播放器" if embed else "作品页"
        raise RuntimeError(f"抖音{location}播放超时，{reason}，请确认可免登录播放") from None
    media = player.evaluate("""video => {
        const track = Array.from(video.textTracks).find(track =>
            ['subtitles', 'captions'].includes(track.kind) && track.cues?.length);
        return {src: video.currentSrc, duration: video.duration, width: video.videoWidth, height: video.videoHeight,
            restricted: !!video.mediaKeys || video.controlsList.contains('nodownload'),
            cues: Array.from(track?.cues || [], cue => ({start: cue.startTime, end: cue.endTime, text: cue.text}))};
    }""")
    if embed:
        _check_dimensions(media, embed)
        media['embedded'] = True
    origin = 'open.douyin.com' if embed else 'www.douyin.com'
    segmented = media['src'].startswith(f'blob:https://{origin}/')
    if media["restricted"] or (not segmented and urlsplit(media["src"]).scheme != "https"):
        raise ValueError("该视频受限或没有公开的完整视频文件")
    if not _same_post(page.url, source, media):
        raise ValueError('抖音页面切换了视频，已停止采集')
    author = page.evaluate("""() => {
        const link = Array.from(document.querySelectorAll('[data-e2e="video-author-info"] a, [data-e2e="user-info"] a'))
            .find(link => link.pathname?.startsWith('/user/') && link.pathname !== '/user/self' && link.innerText.trim());
        return link ? {name: link.innerText.trim().split('\\n')[0], id: link.pathname.split('/')[2]} : {};
    }""")
    if embed and author.get("id") and author["id"] != embed["uploader_id"]:
        raise ValueError("抖音公开播放器作者与已核对清单不符")
    details = embed
    if segmented:
        try:
            with tempfile.TemporaryDirectory(dir=destination.parent) as tracks:
                paths = _collect_tracks(page, player, source, media, responses, Path(tracks))
                _merge_tracks(paths, media, destination)
        except _TrackConflict:
            if embed:
                raise
            _check_player(page, player, source, media)
            _check_landing(page, navigation)
            item = _matching_collection_item(source, media, author)
            if not item:
                raise
            page.remove_listener("response", on_response)
            return _read_embed(page, source, destination, item)
    else:
        details = _read_single_file(page, player, source, media, responses, destination, author, navigation) or embed
    _check_player(page, player, source, media)
    info = {
        "id": source.video_id, "platform": "douyin", "duration": media["duration"],
        "title": page.title().removesuffix(" - 抖音").strip() or f"抖音视频 {source.video_id}",
        "uploader": (author.get("name") or "").removeprefix("@")[:100] or None,
        "uploader_id": author.get("id"), "captions": media["cues"],
    }
    if details:
        info.update({key: details[key] for key in ("uploader_id", "uploader", "title")})
    return info


_MAC_EDGE = Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")


def _launch_browser(chromium):
    from playwright.sync_api import Error

    bundled = Path(sys.executable).parent / "chromium"
    executable = os.environ.get("BILI_RECIPE_CHROMIUM") or (str(bundled) if bundled.is_file() else None)
    try:
        return chromium.launch(executable_path=executable)
    except Error as exc:
        if (executable or sys.platform != "darwin" or "Executable doesn't exist" not in str(exc)
                or not _MAC_EDGE.is_file()):
            raise
        # launch() creates an isolated, temporary profile. Never attach to a signed-in browser.
        return chromium.launch(executable_path=str(_MAC_EDGE))


def download(url: str, destination: Path) -> dict:
    source = douyin_source(resolve_video_url(url))
    if not source or not source.video_id:
        raise ValueError("请使用抖音单条视频链接")
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError:
        raise RuntimeError(INSTALL_HELP) from None

    destination.parent.mkdir(parents=True, exist_ok=True)
    with resource_slot("download"), sync_playwright() as playwright, tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        video = Path(staging) / "video.mp4"
        try:
            browser = _launch_browser(playwright.chromium)
        except Error:
            raise RuntimeError(f"无法启动 Chromium。{INSTALL_HELP}") from None
        try:
            context = browser.new_context(locale="zh-CN", accept_downloads=False)
            try:
                info = _public_player(context, source, video)
            finally:
                context.close()
        except TimeoutError:
            raise RuntimeError("抖音播放超时，请确认视频可免登录完整播放，稍后重试") from None
        except Error:
            raise RuntimeError("无法读取抖音公开播放内容，请检查网络或视频可见性") from None
        finally:
            browser.close()

        _validate_media(video, info["duration"])
        video.replace(destination)
    return info
