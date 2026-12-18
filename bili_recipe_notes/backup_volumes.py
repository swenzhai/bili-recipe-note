from __future__ import annotations

import hashlib
import re
import shutil
from contextlib import ExitStack, nullcontext
from io import BytesIO
from pathlib import Path, PurePosixPath

from .deployment import DeploymentBundleResult, private_sources, stream_sha256
from .storage import atomic_write_json, atomic_write_text, read_json


STAMP = r'\d{8}T\d{12}Z-[0-9a-f]{8}'
SNAPSHOT = re.compile(rf'recipe-backup-{STAMP}\.json')
VOLUME = re.compile(rf'recipe-{STAMP}-\d{{6}}\.pack')
MAX_BYTES = 256 * 1024**3
CHUNK = 8 * 1024**2


def snapshots(directory: Path) -> list[Path]:
    return sorted((path for path in directory.glob('recipe-backup-*.json') if SNAPSHOT.fullmatch(path.name)
                   and all(item.is_file() and not item.is_symlink() for item in (path, path.with_suffix('.json.sha256')))),
                  reverse=True)


def _manifest(path: Path) -> dict:
    if path.is_symlink() or path.with_suffix('.json.sha256').is_symlink() or path.stat().st_size > 768 * 1024**2:
        raise ValueError('分卷清单无效或过大')
    with path.open('rb') as stream, path.with_suffix('.json.sha256').open(encoding='utf-8') as checksum:
        if stream_sha256(stream) != checksum.read(64):
            raise ValueError('分卷清单校验失败')
    data = read_json(path, expected_type=dict)
    if (data.get('format') != 'recipe-volumes-1' or not isinstance(data.get('files'), dict)
            or not isinstance(data.get('blocks'), dict) or len(data['files']) > 2_000_000):
        raise ValueError('分卷清单格式错误')
    for block in data['blocks'].values():
        if (not isinstance(block, list) or len(block) != 3 or not isinstance(block[0], str) or not VOLUME.fullmatch(block[0])
                or not isinstance(block[1], int) or not 0 <= block[1] < 4 * 1024**3
                or not isinstance(block[2], int) or not 0 < block[2] <= CHUNK or block[1] + block[2] > 4 * 1024**3):
            raise ValueError('分卷引用无效')
    return data


def _volumes(data):
    return {item[0] for item in data['blocks'].values()}


def verify(source: Path, staged: Path | None = None):
    data = _manifest(source)
    blocks = data['blocks']
    total = 0
    for name, digests in data['files'].items():
        path = PurePosixPath(name)
        if (len(path.parts) < 2 or path.parts[0] not in {'recipes', 'state', 'creators', 'sources', 'exports'}
                or path.as_posix() != name or '..' in path.parts or '\\' in name or ':' in name or '\0' in name
                or not isinstance(digests, list)):
            raise ValueError('分卷文件路径或索引无效')
        for digest in digests:
            if not isinstance(digest, str) or digest not in blocks:
                raise ValueError('清单缺少数据块')
            total += blocks[digest][2]
            if total > MAX_BYTES:
                raise ValueError('分卷恢复大小超过上限')
    if staged:
        if shutil.disk_usage(staged.parent).free < total:
            raise ValueError('恢复目标磁盘空间不足')
        staged.mkdir(mode=0o700)
    current = None
    with ExitStack() as streams:
        for name, digests in data['files'].items():
            if staged:
                target = staged / name
                target.parent.mkdir(parents=True, exist_ok=True)
            with (target.open('xb') if staged else nullcontext()) as output:
                for digest in digests:
                    volume, offset, size = blocks[digest]
                    if current != volume:
                        streams.close()
                        path = source.parent / volume
                        if path.is_symlink() or not path.is_file():
                            raise ValueError(f'缺少备份分卷 {volume}')
                        stream = streams.enter_context(path.open('rb'))
                        current = volume
                    stream.seek(offset)
                    chunk = stream.read(size)
                    if len(chunk) != size or hashlib.sha256(chunk).hexdigest() != digest:
                        raise ValueError(f'分卷校验失败 {volume}')
                    if output:
                        output.write(chunk)
    return total


def _rotate(previous, current, keep):
    if not keep or len(previous) < keep:
        return
    reserved = _volumes(current)
    for path in previous[:keep-1]:
        reserved.update(_volumes(_manifest(path)))
    retired = set()
    for path in previous[keep-1:]:
        retired.update(_volumes(_manifest(path)))
    for path in previous[keep-1:]:
        path.unlink()
        path.with_suffix('.json.sha256').unlink()
    for name in retired - reserved:
        (previous[0].parent / name).unlink(missing_ok=True)


def create(project: Path, root: Path, directory: Path, stamp: str, keep: int, incremental: bool, volume_mib: int):
    if not 1 <= volume_mib <= 4096:
        raise ValueError('每卷大小应为 1 至 4096 MiB')
    previous = snapshots(directory)
    known = _manifest(previous[0])['blocks'] if incremental and previous else {}
    capacity = volume_mib * 1024**2
    target = directory / f'recipe-backup-{stamp}.json'
    checksum = target.with_suffix('.json.sha256')
    temporary = directory / f'.{target.name}'
    temporary_checksum = temporary.with_suffix('.json.sha256')
    blocks, files = {}, {}
    data = {'format': 'recipe-volumes-1', 'full': not known, 'blocks': blocks, 'files': files}
    created = []
    written = 0
    total = 0
    available = shutil.disk_usage(directory).free
    try:
        with ExitStack() as outputs:
            output = None
            for name, content in private_sources(project, root / 'recipes'):
                if name in files:
                    raise ValueError(f'重复的文件路径 {name}')
                if len(files) >= 2_000_000:
                    raise ValueError('分卷文件数量超过上限')
                files[name] = []
                with (content.open('rb') if isinstance(content, Path) else BytesIO(content)) as stream:
                    while chunk := stream.read(min(CHUNK, capacity)):
                        total += len(chunk)
                        if total > MAX_BYTES:
                            raise ValueError('分卷数据大小超过上限')
                        digest = hashlib.sha256(chunk).hexdigest()
                        files[name].append(digest)
                        if digest in blocks:
                            continue
                        if digest in known:
                            blocks[digest] = known[digest]
                            continue
                        written += len(chunk)
                        if written > available:
                            raise ValueError('备份磁盘可用空间不足')
                        if output is None or output.tell() + len(chunk) > capacity:
                            outputs.close()
                            path = directory / f'recipe-{stamp}-{len(created):06}.pack'
                            output = outputs.enter_context(path.open('xb'))
                            created.append(path)
                        blocks[digest] = [path.name, output.tell(), len(chunk)]
                        output.write(chunk)
        atomic_write_json(temporary, data, backup=False)
        with temporary.open('rb') as stream:
            digest = stream_sha256(stream)
        atomic_write_text(temporary_checksum, f'{digest}  {target.name}\n', backup=False)
        verify(temporary)
        temporary_checksum.replace(checksum)
        temporary.replace(target)
    except BaseException:
        for path in [temporary, temporary_checksum, target, checksum, *created]:
            path.unlink(missing_ok=True)
        raise
    _rotate(previous, data, keep)
    state_count = sum(name.startswith('state/') for name in files)
    return DeploymentBundleResult(target, checksum, digest, 0, len(files)-state_count, state_count,
                                  len(files), total, written + target.stat().st_size)
