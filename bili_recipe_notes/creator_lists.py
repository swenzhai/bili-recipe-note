"""Save public creator links, including uploads checked on the author's page."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field

from .creator_paths import creator_directory
from .data_paths import creators_dir
from .storage import atomic_write_bytes, atomic_write_json, atomic_write_text, file_lock, read_json
from .video_sources import parse_source


class CheckedUploads(BaseModel):
    """Newest first. Bilibili needs an overlap, Douyin needs the whole profile."""

    model_config = ConfigDict(strict=True, extra="forbid")
    uploader: str = Field(min_length=1, max_length=100)
    total: int = Field(gt=0)
    video_ids: list[str] = Field(min_length=1, max_length=10000)
    titles: dict[str, str] = Field(default_factory=dict)
    excluded: dict[str, str] = Field(default_factory=dict)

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


def _previous(folder: Path, uid: str, key: str, prefix: str) -> list[dict]:
    path, links = folder / "creator.json", folder / "video_links.txt"
    if path.is_symlink() or links.is_symlink():
        raise ValueError("清单不能使用符号链接")
    if not path.exists() and not links.exists():
        return []
    old = read_json(path, expected_type=dict)
    videos = old["videos"]
    urls = [row["url"] for row in videos]
    if (str(old.get("uid")) != uid or old.get("complete") is not True or old.get("warnings")
            or old.get("video_count") != len(videos) or len(set(urls)) != len(urls)
            or urls != links.read_text(encoding="utf-8-sig").splitlines()
            or any(row["url"] != prefix + row[key] or parse_source(row["url"]).url != row["url"]
                   for row in videos)):
        raise ValueError("旧清单不完整或与作者、链接文件不一致")
    return videos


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
        old = _previous(folder, uid, key, prefix)
        before = [row[key] for row in old]
        ids = checked.video_ids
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
            if len(ids) != checked.total or not set(before) <= set(ids) - checked.excluded.keys():
                raise ValueError("抖音作品总数不符或缺少旧清单中的作品")
            # Only source_url enables a refresh button. Douyin profiles are checked manually.
            metadata.update(profile_url=url, method="checked_profile", excluded=checked.excluded)
        titles = {row[key]: row["title"] for row in old if row.get("title")}
        titles.update(checked.titles)
        videos = [{key: v, "title": titles.get(v, v), "url": prefix + v}
                  for v in ids if v not in checked.excluded]
        if bili:
            videos.extend(old)
        metadata.update(complete=True, warnings=[], video_count=len(videos), videos=videos)
        _write_pair(folder, metadata)
        return metadata
