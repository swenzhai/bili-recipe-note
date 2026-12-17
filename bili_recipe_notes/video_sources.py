from __future__ import annotations

import re
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class VideoSource:
    platform: str
    url: str
    video_id: str | None = None


def parse_source(value: str) -> VideoSource:
    raw = value.strip()
    if match := re.fullmatch(r"local-video://([a-f0-9]{64})", raw):
        return VideoSource("local", raw, match[1])
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", raw):
        raw = "https://www.bilibili.com/video/" + raw
    links = re.findall(r"https?://[^\s<>\"，。！？、）】]+", raw, re.IGNORECASE)
    if len(links) != 1:
        raise ValueError("请每行填写一个 Bilibili 或抖音视频链接")
    link = links[0]
    parsed = urlsplit(link)
    host = parsed.hostname
    if not host or parsed.netloc.lower() != host or "\\" in link or any(ord(char) < 32 for char in link):
        raise ValueError("视频链接含有无效的域名、端口或用户信息")
    if host in {"www.douyin.com", "douyin.com", "www.iesdouyin.com", "iesdouyin.com"}:
        match = re.fullmatch(r"/(?:share/)?video/([0-9]{1,24})/?", parsed.path)
        if not match:
            raise ValueError("请使用抖音单条视频链接，暂不支持主页、图文或直播")
        video_id = match[1]
        return VideoSource("douyin", f"https://www.douyin.com/video/{video_id}", video_id)
    if host == "v.douyin.com" and re.fullmatch(r"/[A-Za-z0-9_-]{1,64}/?", parsed.path):
        return VideoSource("douyin", f"https://v.douyin.com/{parsed.path.strip('/')}/")
    if raw == link and host in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
        match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10}|av[0-9]+)/?", parsed.path)
        if not match:
            raise ValueError("请使用 Bilibili 视频链接，UP 主主页请在清单更新中填写")
        page = (parse_qs(parsed.query).get("p") or ["1"])[0]
        if not page.isdecimal() or int(page) < 1:
            raise ValueError("视频分 P 参数无效")
        url = "https://www.bilibili.com/video/" + match[1]
        return VideoSource("bilibili", url + (f"?p={int(page)}" if int(page) > 1 else ""), match[1])
    if raw == link and host == "b23.tv" and re.fullmatch(r"/[A-Za-z0-9]+/?", parsed.path):
        return VideoSource("bilibili", "https://b23.tv/" + parsed.path.strip("/"))
    raise ValueError("仅支持 Bilibili、抖音单条视频及其分享短链")


def managed_source(value: str) -> VideoSource | None:
    if "douyin.com" not in value.lower() and not value.startswith("local-video://"):
        return None
    try:
        source = parse_source(value)
    except ValueError:
        return None
    return source if source.platform in {"douyin", "local"} else None


def douyin_source(value: str) -> VideoSource | None:
    source = managed_source(value)
    return source if source and source.platform == "douyin" else None


def resolve_video_url(value: str) -> str:
    source = douyin_source(value)
    if not source or source.video_id:
        return source.url if source else value
    connection = HTTPSConnection("v.douyin.com", timeout=10)
    try:
        connection.request("GET", urlsplit(source.url).path)
        response = connection.getresponse()
        target = response.getheader("Location", "")
        if response.status in {301, 302, 303, 307, 308} and target.startswith("https://"):
            resolved = douyin_source(target)
            if resolved and resolved.video_id:
                return resolved.url
    except (OSError, HTTPException, ValueError):
        raise ValueError("抖音分享链接解析失败，请检查网络或改用视频长链接") from None
    finally:
        connection.close()
    raise ValueError("抖音分享链接未指向可识别的单条视频，请使用视频长链接")


def canonical_video_urls(values: list[str]) -> list[str]:
    result = {}
    for value in values:
        for line in value.splitlines():
            raw = line.strip()
            if raw and (not raw.startswith("#") or douyin_source(raw)):
                result[parse_source(raw).url] = None
    if not result:
        raise ValueError("请至少填写一个视频链接")
    return list(result)


def platform_identity(metadata: dict, source_url: str) -> str | None:
    source = managed_source(source_url)
    if source and source.video_id:
        return f"{source.platform}:{source.video_id}"
    if metadata.get("platform") == "douyin" and re.fullmatch(r"[0-9]{1,24}", str(metadata.get("video_id"))):
        return f"douyin:{metadata['video_id']}"
    return None
