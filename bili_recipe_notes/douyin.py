from __future__ import annotations

import math
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .automation import resource_slot
from .data_paths import data_root
from .video_sources import douyin_source, resolve_video_url

MAX_VIDEO_BYTES = 96 * 1024 * 1024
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


def _complete_media(response) -> bytes:
    headers = response.headers
    size = headers.get("content-length", "")
    if not size.isdecimal() or int(size) <= 0 or headers.get("content-type", "").split(";")[0] != "video/mp4":
        raise ValueError("抖音播放器未提供可校验的 MP4 文件")
    length = int(size)
    if length > MAX_VIDEO_BYTES:
        raise ValueError("抖音单条视频超过 96 MiB 限制")
    complete_range = f"bytes 0-{length - 1}/{length}"
    if response.status != 200 and not (response.status == 206 and headers.get("content-range") == complete_range):
        raise ValueError("抖音仅提供部分视频，无法确认完整性")
    data = response.body()
    if len(data) != length:
        raise ValueError("抖音视频接收不完整，请重试")
    return data


def _validate_media(path: Path, expected_duration: float) -> None:
    import av

    with av.open(str(path), format="mp4") as container:
        if not container.streams.video or not container.duration or not math.isfinite(expected_duration):
            raise ValueError("抖音视频缺少有效画面或时长")
        if abs(container.duration / av.time_base - expected_duration) > 0.5:
            raise ValueError("抖音视频时长与播放器不符")
        if next(container.decode(video=0), None) is None:
            raise ValueError("抖音视频无法解码")


def _read_player(page, source):
    responses = []

    def on_response(response):
        if response.request.resource_type == "media" and response.ok:
            responses.append(response)

    page.on("response", on_response)
    page.goto(source.url, wait_until="domcontentloaded", timeout=30000)
    player = page.wait_for_function("""() => Array.from(document.querySelectorAll('video')).find(video =>
        video.currentTime > 0 && !video.paused && video.videoWidth && video.videoHeight &&
        Number.isFinite(video.duration) && video.getBoundingClientRect().width > 0)""", timeout=35000)
    media = player.evaluate("""video => {
        const track = Array.from(video.textTracks).find(track =>
            ['subtitles', 'captions'].includes(track.kind) && track.cues?.length);
        return {src: video.currentSrc, duration: video.duration,
            restricted: !!video.mediaKeys || video.controlsList.contains('nodownload'),
            cues: Array.from(track?.cues || [], cue => ({start: cue.startTime, end: cue.endTime, text: cue.text}))};
    }""")
    if media["restricted"] or urlsplit(media["src"]).scheme != "https":
        raise ValueError("该视频受限或没有公开的完整视频文件")
    page.wait_for_function("""video => video.buffered.length &&
        video.buffered.end(video.buffered.length - 1) >= video.duration - 0.1""", arg=player, timeout=60000)
    if douyin_source(page.url) != source or player.evaluate("video => video.currentSrc") != media["src"]:
        raise ValueError("抖音页面切换了视频，已停止采集")
    response = next((item for item in responses if item.url == media["src"]), None)
    if response is None:
        raise ValueError("未获取到当前抖音视频的公开播放内容")
    author = page.evaluate("""() => {
        const link = Array.from(document.querySelectorAll('[data-e2e="video-author-info"] a, [data-e2e="user-info"] a'))
            .find(link => link.pathname?.startsWith('/user/') && link.pathname !== '/user/self' && link.innerText.trim());
        return link ? {name: link.innerText.trim().split('\\n')[0], id: link.pathname.split('/')[2]} : {};
    }""")
    info = {
        "id": source.video_id, "platform": "douyin", "duration": media["duration"],
        "title": page.title().removesuffix(" - 抖音").strip() or f"抖音视频 {source.video_id}",
        "uploader": (author.get("name") or "").removeprefix("@")[:100] or None,
        "uploader_id": author.get("id"), "captions": media["cues"],
    }
    return info, _complete_media(response)


def download(url: str, destination: Path) -> dict:
    source = douyin_source(resolve_video_url(url))
    if not source or not source.video_id:
        raise ValueError("请使用抖音单条视频链接")
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError:
        raise RuntimeError(INSTALL_HELP) from None

    with resource_slot("download"), sync_playwright() as playwright:
        try:
            bundled = Path(sys.executable).parent / "chromium"
            executable = os.environ.get("BILI_RECIPE_CHROMIUM") or (str(bundled) if bundled.is_file() else None)
            browser = playwright.chromium.launch(executable_path=executable)
        except Error:
            raise RuntimeError(f"无法启动 Chromium。{INSTALL_HELP}") from None
        try:
            page = browser.new_page(locale="zh-CN", accept_downloads=False)
            info, content = _read_player(page, source)
        except TimeoutError:
            raise RuntimeError("抖音播放超时，请确认视频可免登录完整播放，稍后重试") from None
        except Error:
            raise RuntimeError("无法读取抖音公开播放内容，请检查网络或视频可见性") from None
        finally:
            browser.close()

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        video = Path(staging) / "video.mp4"
        video.write_bytes(content)
        _validate_media(video, info["duration"])
        video.replace(destination)
    return info
