from __future__ import annotations

import os
import json
import stat
from collections import defaultdict
from pathlib import Path


def storage_usage(data: Path, library: Path) -> dict:
    data, library = data.resolve(), library.resolve()
    groups = defaultdict(lambda: {"bytes": 0, "files": 0})
    seen_links = set()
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
                if info.st_nlink > 1:
                    identity = (info.st_dev, info.st_ino)
                    if identity in seen_links:
                        continue
                    seen_links.add(identity)
                group = groups[category(path)]
                group['bytes'] += info.st_blocks * 512 if hasattr(info, 'st_blocks') else info.st_size
                group['files'] += 1
    return {'total': sum(group['bytes'] for group in groups.values()), 'errors': errors,
            'groups': sorted(({'name': name, **group} for name, group in groups.items()), key=lambda group: -group['bytes'])}
