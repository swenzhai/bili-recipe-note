from __future__ import annotations

import hashlib
import os
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from .data_paths import data_root
from .storage import StorageError, atomic_write_bytes, file_lock


BUCKET_BYTES = 2 * 1024**2


def variant(project: Path, source: Path, digest: str, size: int) -> bytes:
    if size not in (320, 800):
        raise ValueError('不支持的展示图片尺寸')
    key = hashlib.sha256(f'{digest.lower()}-{size}'.encode()).hexdigest()
    bucket = data_root(project) / 'cache/image-variants' / key[:2]
    target = bucket / f'{key}.webp'
    try:
        content = target.read_bytes()
        os.utime(target, None)
        if content:
            return content
    except OSError:
        pass
    with Image.open(source) as image, BytesIO() as output:
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(image).save(output, 'WEBP', quality=83)
        content = output.getvalue()
    try:
        with file_lock(bucket / 'trim', timeout=1):
            atomic_write_bytes(target, content, backup=False)
            used = 0
            for path in sorted(bucket.glob('*.webp'), key=lambda item: item.stat().st_mtime_ns, reverse=True):
                used += path.stat().st_size
                if used > BUCKET_BYTES:
                    path.unlink(missing_ok=True)
    except (StorageError, OSError):
        pass
    return content
