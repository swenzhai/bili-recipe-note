from __future__ import annotations

import json
import os
import stat
from collections import defaultdict
from pathlib import Path
from shutil import disk_usage


def media_space_warning(directory: Path, project_root: Path | None = None) -> str | None:
    """Check the actual staging volume between items, including custom output paths."""
    from .automation import read_state

    minimum = read_state(project_root)['policy']['minimum_free_gib']
    if minimum:
        free = disk_usage(directory if directory.is_dir() else directory.parent).free
        if free < minimum * 2**30:
            return (f'任务目录 {directory} 所在磁盘仅剩 {free / 2**30:.2f} GiB，'
                    f'低于设置的 {minimum} GiB。已保留进度，请释放空间后继续任务。')
    return None


def storage_usage(data: Path, library: Path) -> dict:
    data, library = data.resolve(), library.resolve()
    groups = defaultdict(lambda: {"bytes": 0, "files": 0})
    # A shared video belongs to its retained source, then to the original staging area.
    # Directory enumeration order differs across filesystems and must not move bytes between groups.
    shared: dict[tuple[int, int], tuple[int, str, int]] = {}
    staging_order = {'step-media': 2, 'source-recovery': 3, 'frame-review': 4}

    def link_priority(path: Path) -> int:
        if path.is_relative_to(data / "tmp"):
            parts = path.relative_to(data / "tmp").parts
            return staging_order.get(parts[0], 5) if parts else 5
        return int(path.is_relative_to(library / ".frame-selection" / "runs")
                   or path.is_relative_to(library / ".frame-selection" / "tmp"))

    finished_runs = {}
    errors = 0

    def category(path: Path) -> str:
        if path.is_relative_to(library):
            parts = path.relative_to(library).parts
            if parts[:1] == ('.recycle-bin',):
                return '回收站'
            if parts[:1] == ('.frame-selection',):
                if parts[1:2] in [('tmp',), ('runs',)]:
                    if len(parts) >= 6 and parts[4] == 'download':
                        run = library.joinpath(*parts[:4])
                        if run not in finished_runs:
                            try:
                                record = json.loads((run / 'run.json').read_text(encoding='utf-8'))
                                finished_runs[run] = isinstance(record, dict) and bool(record.get('finished_at'))
                            except (OSError, ValueError):
                                finished_runs[run] = False
                        return '已结束选帧任务的下载文件' if finished_runs[run] else '进行中或状态待核实的选帧下载'
                    return '选帧任务过程文件'
                return {'covers': '长期封面', 'candidates': '待审核封面'}.get(parts[1] if len(parts) > 1 else '', '选帧状态和记录')
            return '菜谱与来源记录'
        parts = path.relative_to(data).parts
        if parts[:2] == ('exports', 'backups'):
            return '数据备份包'
        if parts[:1] == ('tmp',) and len(parts) > 1:
            return {'frame-review': '分轮选帧临时文件', 'step-media': '原片与补图临时文件',
                    'source-recovery': '补采临时文件'}.get(parts[1], '临时文件')
        if parts[:1] == ('state',):
            if parts[1:2] == ('database-backups',):
                return '数据库备份'
            if path.suffix == '.bak' or parts[1:2] == ('migrations',):
                return '备份与迁移记录'
            if path.name.startswith('mobile-sync.sqlite3'):
                return '同步数据库'
        return {'exports': '导出包', 'logs': '日志', 'cache': '缓存', 'tmp': '临时文件'}.get(parts[0], '其他数据')

    def scan_error(_error):
        nonlocal errors
        errors += 1

    roots = [library] if data.is_relative_to(library) else [data]
    if not library.is_relative_to(data) and library not in roots:
        roots.append(library)
    for root in roots:
        for parent, _, names in os.walk(root, onerror=scan_error):
            for name in names:
                path = Path(parent) / name
                try:
                    info = path.lstat()
                except OSError as error:
                    scan_error(error)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                label = category(path)
                size = info.st_blocks * 512 if hasattr(info, 'st_blocks') else info.st_size
                if info.st_nlink > 1:
                    identity = (info.st_dev, info.st_ino)
                    owner = (link_priority(path), label, size)
                    shared[identity] = min(owner, shared.get(identity, owner))
                    continue
                groups[label]['bytes'] += size
                groups[label]['files'] += 1
    for _, label, size in shared.values():
        groups[label]['bytes'] += size
        groups[label]['files'] += 1
    return {'total': sum(group['bytes'] for group in groups.values()), 'errors': errors,
            'groups': sorted(({'name': name, **group} for name, group in groups.items()), key=lambda group: -group['bytes'])}
