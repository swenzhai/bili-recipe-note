from __future__ import annotations

import hashlib
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .data_paths import data_root
from .storage import atomic_write_json, file_lock, read_json
from .video_sources import parse_source

MAX_BYTES = 512 * 1024 * 1024


@contextmanager
def staging(root=None):
    parent = data_root(root) / "tmp" / "video-import"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as temporary:
        yield Path(temporary) / "upload.mp4"


def _path(url: str, root=None) -> Path:
    source = parse_source(url)
    if source.platform != "local":
        raise ValueError("无效的本地视频标识")
    parent = data_root(root) / "sources" / "videos"
    path = parent / f"{source.video_id}.mp4"
    if parent.resolve() != parent or path.is_symlink() or path.with_suffix(".json").is_symlink():
        raise ValueError("本地视频存储路径不能使用符号链接")
    return path


def stored_path(url: str) -> Path:
    path = _path(url)
    if not path.is_file():
        raise ValueError("本地源视频已移除，请重新上传同一份 MP4 文件")
    return path


def store(upload: Path, name: str, root=None) -> str:
    import av

    if not 0 < upload.stat().st_size <= MAX_BYTES or Path(name).suffix.lower() != ".mp4":
        raise ValueError("请使用不超过 512 MiB 的 MP4 视频")
    digest = hashlib.sha256()
    with upload.open("rb") as stream:
        if stream.read(12)[4:8] != b"ftyp":
            raise ValueError("文件不是有效的 MP4 视频")
        stream.seek(0)
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    try:
        with av.open(str(upload), format="mp4") as media:
            if not media.duration or not media.streams.video or next(media.decode(video=0), None) is None:
                raise ValueError("视频缺少时长或可解码画面")
            duration = media.duration / av.time_base
            has_audio = bool(media.streams.audio)
    except av.error.FFmpegError:
        raise ValueError("无法解码上传的 MP4 视频") from None
    url = f"local-video://{digest.hexdigest()}"
    destination = _path(url, root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    metadata = destination.with_suffix(".json")
    with file_lock(metadata):
        if not destination.exists():
            upload.replace(destination)
        if not metadata.exists():
            title = Path(name.replace("\\", "/")).stem[:70].strip() or "本地视频"
            atomic_write_json(metadata, {"platform": "local", "title": title, "duration": duration,
                                         "has_audio": has_audio, "id": digest.hexdigest()}, backup=False)
    return url


def info(video: Path) -> dict:
    return read_json(video.with_suffix(".json"), expected_type=dict)


def import_file(path: Path) -> str:
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("请选择不超过 512 MiB 的本地 MP4 文件")
    with staging() as upload:
        shutil.copyfile(path, upload)
        return store(upload, path.name)
