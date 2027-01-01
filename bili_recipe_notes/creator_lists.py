"""Save public creator links, including uploads checked on the author's page."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .creator_paths import creator_directory
from .data_paths import creators_dir
from .storage import atomic_write_bytes, atomic_write_json, atomic_write_text, file_lock, read_json
from .video_sources import parse_source


class CookingChapter(BaseModel):
    """A cue for the viewer, never a cut point for the recipe pipeline."""

    model_config = ConfigDict(strict=True, extra="forbid")
    duration: int = Field(gt=0)
    start: int = Field(ge=0)

    @model_validator(mode="after")
    def check_time(self):
        if self.start >= self.duration:
            raise ValueError("做菜时间点必须在视频时长内")
        return self


class CheckedCollection(BaseModel):
    """Douyin series in episode order, with optional cues for the whole selection."""

    model_config = ConfigDict(strict=True, extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(pattern=r"^https://www\.douyin\.com/collection/[0-9]{1,24}/1$")
    total: int = Field(gt=0, le=10000)
    episodes: list[str] = Field(min_length=1, max_length=10000)
    chapters: dict[str, CookingChapter] = Field(default_factory=dict)

    def check_selection(self, ids: set[str]) -> None:
        if not self.name.strip() or not self.name.isprintable():
            raise ValueError("请提供有效的合集名称")
        episodes = set(self.episodes)
        if len(self.episodes) != self.total or len(episodes) != self.total or not episodes <= ids:
            raise ValueError("请按集数顺序提供完整且无重复的合集编号，并在清单中保留每一集")
        if not ids.issuperset(self.chapters):
            raise ValueError("做菜时间点与视频清单不符")


class CheckedUploads(BaseModel):
    """Newest first. A collection is checked separately from its host profile."""

    model_config = ConfigDict(strict=True, extra="forbid")
    uploader: str = Field(min_length=1, max_length=100)
    total: int = Field(gt=0)
    video_ids: list[str] = Field(min_length=1, max_length=10000)
    titles: dict[str, str] = Field(default_factory=dict)
    excluded: dict[str, str] = Field(default_factory=dict)
    collection: CheckedCollection | None = None

    def identify(self, url: str) -> tuple[str, str]:
        if match := re.fullmatch(r"https://space\.bilibili\.com/([0-9]+)/video", url):
            platform, pattern = "bilibili", r"BV[A-Za-z0-9]{10}"
            if self.excluded:
                raise ValueError("B 站投稿清单必须保留全部来源")
        elif match := re.fullmatch(r"https://www\.douyin\.com/user/(MS4[A-Za-z0-9_-]{1,117})", url):
            platform, pattern = "douyin", r"[0-9]{1,24}"
        else:
            raise ValueError("请使用不含跟踪参数的作者主页地址")
        ids = set(self.video_ids)
        if len(ids) != len(self.video_ids) or any(not re.fullmatch(pattern, v) for v in ids):
            raise ValueError("作品编号无效或重复")
        if not ids.issuperset(self.titles) or not ids.issuperset(self.excluded) or len(self.excluded) == len(ids):
            raise ValueError("标题或排除说明与作品清单不符")
        if self.collection:
            if platform != "douyin" or self.excluded or len(ids) > self.total:
                raise ValueError("合集仅支持抖音已核对的选集和主页补充作品")
            self.collection.check_selection(ids)
        for field in (self.uploader, *self.titles.values(), *self.excluded.values()):
            if not field.strip() or len(field) > 500 or not field.isprintable():
                raise ValueError("请提供简短的作者名、标题或排除说明")
        return platform, match[1]


def _write_pair(folder: Path, manifest: dict) -> None:
    links = folder / "video_links.txt"
    previous = links.read_bytes() if links.exists() else None
    atomic_write_text(links, "".join(row["url"] + "\n" for row in manifest["videos"]))
    try:
        atomic_write_json(folder / "creator.json", manifest)
    except Exception:
        if previous is None:
            links.unlink(missing_ok=True)
        else:
            atomic_write_bytes(links, previous, backup=False)
        raise


def save_creator_list(folder: Path, manifest: dict) -> None:
    with file_lock(folder / "creator.json"):
        if (not manifest.get("complete") or not manifest["videos"]) and (folder / "video_links.txt").exists():
            raise ValueError("本次抓取不完整或没有视频，已保留原清单，请稍后重试")
        _write_pair(folder, manifest)


def _previous(folder: Path, uid: str, key: str, prefix: str) -> dict:
    path, links = folder / "creator.json", folder / "video_links.txt"
    if path.is_symlink() or links.is_symlink():
        raise ValueError("清单不能使用符号链接")
    if not path.exists() and not links.exists():
        return {}
    old = read_json(path, expected_type=dict)
    videos = old["videos"]
    urls = [row["url"] for row in videos]
    if (str(old.get("uid")) != uid or old.get("complete") is not True or old.get("warnings")
            or old.get("video_count") != len(videos) or len(set(urls)) != len(urls)
            or urls != links.read_text(encoding="utf-8-sig").splitlines()
            or any(row["url"] != prefix + row[key] or parse_source(row["url"]).url != row["url"]
                   for row in videos)):
        raise ValueError("旧清单不完整或与作者、链接文件不一致")
    return old


def _collection(previous: dict, checked: CheckedUploads, titles: dict[str, str]) -> dict:
    selection = checked.collection
    if previous and (previous.get("method") == "checked_collection") != bool(selection):
        raise ValueError("抖音整页清单与合集清单不能相互覆盖")
    if not selection:
        if len(checked.video_ids) != checked.total:
            raise ValueError("抖音作品总数不符或缺少旧清单中的作品")
        return {"method": "checked_profile", "excluded": checked.excluded}
    if not all(titles.get(v) for v in checked.video_ids):
        raise ValueError("合集和补充视频都需要已核对的标题")
    current = selection.model_dump()
    if previous:
        old = CheckedCollection.model_validate(previous.get("collection"))
        old.check_selection({row["video_id"] for row in previous["videos"]})
        if selection.url != old.url or selection.episodes[:old.total] != old.episodes:
            raise ValueError("合集地址或既有集数顺序发生变化，请核对原清单")
        current["chapters"] = {**old.model_dump()["chapters"], **current["chapters"]}
    return {"method": "checked_collection", "profile_complete": False, "collection": current}


def douyin_guide(manifest: dict, urls: list[str]) -> dict | None:
    """Only attach episode titles and cues when both saved lists agree."""
    uid = str(manifest.get("uid") or "")
    profile = f"https://www.douyin.com/user/{uid}"
    if (manifest.get("platform") != "douyin" or not re.fullmatch(r"MS4[A-Za-z0-9_-]{1,117}", uid)
            or manifest.get("profile_url") != profile or manifest.get("complete") is not True
            or manifest.get("method") not in ("checked_profile", "checked_collection")):
        return None
    rows = manifest.get("videos")
    if not isinstance(rows, list) or len(rows) != len(urls) or manifest.get("video_count") != len(rows):
        return None
    videos = []
    for row, url in zip(rows, urls):
        if not isinstance(row, dict) or not isinstance(row.get("title"), str):
            return None
        video_id = row.get("video_id")
        if (not isinstance(video_id, str) or not re.fullmatch(r"[0-9]{1,24}", video_id)
                or url != row.get("url") or url != f"https://www.douyin.com/video/{video_id}"):
            return None
        videos.append({"url": url, "title": row["title"]})
    guide = {"profile_url": profile, "videos": videos}
    if manifest["method"] == "checked_collection":
        try:
            series = CheckedCollection.model_validate(manifest.get("collection"))
            series.check_selection({row["video_id"] for row in rows})
        except ValueError:
            return None
        guide["collection"] = series.model_dump(include={"name", "url", "total"})
        episodes = {vid: index for index, vid in enumerate(series.episodes, 1)}
        for item, row in zip(videos, rows):
            vid = row["video_id"]
            item["episode"] = episodes.get(vid)
            if chapter := series.chapters.get(vid):
                item["chapter"] = chapter.model_dump()
    return guide


def checked_collection_author(info: dict, url: str) -> str | None:
    """Match a public post to both its checked creator and the archived selection."""
    from .creator_paths import creator_uid

    uid = creator_uid(info)
    if info.get("platform") != "douyin" or not uid:
        return None
    root = creators_dir()
    folder = creator_directory(root, info)
    item = _collection_item(root, folder, uid, url)
    return item["uploader"] if item else None


def checked_collection_video(url: str) -> dict | None:
    """An embedded post must uniquely match a checked creator, link and duration."""
    root = creators_dir()
    if root.is_symlink():
        return None
    items = []
    for folder in root.glob("douyin-*--*"):
        if not (match := re.fullmatch(r"douyin-(MS4[A-Za-z0-9_-]{1,117})--.+", folder.name)):
            continue
        if item := _collection_item(root, folder, match[1], url):
            items.append(item)
    return items[0] if len(items) == 1 and items[0]["duration"] else None


def _collection_item(root: Path, folder: Path, uid: str, url: str) -> dict | None:
    manifest_path, link_path = folder / "creator.json", folder / "video_links.txt"
    if (root.is_symlink() or folder.parent != root or folder.is_symlink() or manifest_path.is_symlink() or link_path.is_symlink()
            or not manifest_path.is_file() or not link_path.is_file()):
        return None
    try:
        manifest = read_json(manifest_path, expected_type=dict)
        if manifest.get("method") != "checked_collection" or manifest.get("uid") != uid:
            return None
        urls = link_path.read_text(encoding="utf-8-sig").splitlines()
        name = manifest.get("uploader")
        guide = douyin_guide(manifest, urls) if url in urls else None
        if (guide and isinstance(name, str)
                and name.strip() and name.isprintable() and len(name) <= 100):
            matches = [v for v in guide["videos"] if v["url"] == url]
            if len(matches) == 1:
                return {"uploader": name, "uploader_id": uid,
                        "duration": matches[0].get("chapter", {}).get("duration")}
    except (OSError, ValueError):
        pass
    return None


def archive_checked_uploads(project_root: Path, url: str, checked: CheckedUploads) -> dict:
    platform, uid = checked.identify(url)
    root = creators_dir(project_root)
    folder = creator_directory(root, {"platform": platform, "creator_uid": uid, "uploader": checked.uploader})
    if root.is_symlink() or folder.is_symlink():
        raise ValueError("清单目录不能使用符号链接")
    bili = platform == "bilibili"
    key = "bvid" if bili else "video_id"
    prefix = f"https://www.{platform}.com/video/"
    with file_lock(folder / "creator.json"):
        previous = _previous(folder, uid, key, prefix)
        old = previous.get("videos", [])
        before = [row[key] for row in old]
        ids = checked.video_ids
        titles = {row[key]: row["title"] for row in old if row.get("title")}
        titles.update(checked.titles)
        metadata = {"uid": uid, "uploader": checked.uploader, "platform": platform,
                    "crawled_at": datetime.now(timezone.utc).isoformat(), "profile_total": checked.total}
        if bili:
            added = checked.total - len(old)
            if (not old or not 0 <= added < len(ids) or ids[added:] != before[:len(ids) - added]
                    or set(ids[:added]).intersection(before)):
                raise ValueError("新增投稿数或与旧清单衔接的编号不一致")
            metadata.update(source_url=url, method="checked_increment", overlap_count=len(ids) - added)
            ids = ids[:added]
        else:
            if not set(before) <= set(ids) - checked.excluded.keys():
                raise ValueError("抖音作品总数不符或缺少旧清单中的作品")
            # Only source_url enables a refresh button. Douyin profiles are checked manually.
            metadata.update(profile_url=url, **_collection(previous, checked, titles))
        videos = [{key: v, "title": titles.get(v, v), "url": prefix + v}
                  for v in ids if v not in checked.excluded]
        if bili:
            videos.extend(old)
        metadata.update(complete=True, warnings=[], video_count=len(videos), videos=videos)
        _write_pair(folder, metadata)
        return metadata
