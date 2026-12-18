from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .data_paths import state_dir
from .storage import database_index_lock


def _folder(project_root: Path) -> Path:
    path = state_dir(project_root) / 'database-backups'
    if path.is_symlink():
        raise ValueError('数据库备份目录不能是符号链接')
    return path


def verify_database(connection: sqlite3.Connection) -> None:
    from .sync_common import DATABASE_SCHEMA_VERSION

    version = connection.execute('PRAGMA user_version').fetchone()[0]
    if not 1 <= version <= DATABASE_SCHEMA_VERSION:
        raise ValueError('不支持的数据库版本')
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'recipes', 'meta', 'change_log', 'devices', 'practice_logs'} <= tables:
        raise ValueError('备份缺少同步数据表')
    if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or connection.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('数据库完整性检查未通过')
    if version >= 8 and connection.execute("""
        SELECT 1 FROM change_log AS change WHERE change.payload_json='null' AND NOT EXISTS (
            SELECT 1 FROM recipes AS recipe WHERE change.entity_type='recipe' AND change.action='upsert'
            AND recipe.id=change.entity_id AND recipe.revision=change.revision
            AND recipe.published=1 AND recipe.deleted_at IS NULL
        ) LIMIT 1
    """).fetchone():
        raise ValueError('同步日志中存在无效的菜谱引用')


def backups(project_root: Path) -> list[dict]:
    return [{'name': path.name, 'bytes': path.stat().st_size} for path in sorted(
        _folder(project_root).glob('sync-*.sqlite3'), reverse=True) if path.is_file() and not path.is_symlink()]


def backup_database(project_root: Path, database: Path) -> Path:
    if not database.is_file():
        raise ValueError('未找到同步数据库')
    folder = _folder(project_root)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    target = folder / f'sync-{stamp}-{uuid.uuid4().hex[:8]}.sqlite3'
    temporary = target.with_suffix('.tmp')
    temporary.touch(mode=0o600, exist_ok=False)
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source, closing(sqlite3.connect(temporary)) as destination:
            source.backup(destination)
            destination.execute('PRAGMA journal_mode=DELETE')
            destination.execute('VACUUM')
            verify_database(destination)
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def restore_database(project_root: Path, name: str) -> Path | None:
    from .mobile_sync import DATABASE_FILE_NAME

    if not re.fullmatch(r'sync-\d{8}-\d{6}-[a-f0-9]{8}\.sqlite3', name):
        raise ValueError('请选择现有数据库备份文件名')
    snapshot = _folder(project_root) / name
    if not snapshot.is_file() or snapshot.is_symlink():
        raise ValueError('找不到数据库备份')
    database = state_dir(project_root) / DATABASE_FILE_NAME
    with database_index_lock(database), closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro', uri=True)) as source:
        verify_database(source)
        previous = backup_database(project_root, database) if database.exists() else None
        with closing(sqlite3.connect(database)) as destination:
            source.backup(destination)
            verify_database(destination)
            with destination:
                destination.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('restore_epoch',?)", (uuid.uuid4().hex,))
        return previous
