"""Persist cheap recipe input checks, never a second copy of the menu or its media."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import dish_info, reading_review, review_policy
from .data_paths import data_root
from .file_cache import file_fingerprint, fingerprint_is_stable
from .output_layout import DISH_PLAN_FILE_NAME, iter_output_folders

# Bump when deriving a different payload or changing which inputs must be watched.
FORMAT_VERSION = 10


def day(now: datetime):
    """The maintenance day starts at 03:00 local time, including across restarts."""
    return (now - timedelta(hours=3)).date()


def _context(connection, root):
    epoch = connection.execute("SELECT value FROM meta WHERE key='restore_epoch'").fetchone()
    return [FORMAT_VERSION, str(root), epoch[0] if epoch else '', review_policy.AI_REVIEW_RULES_VERSION,
            review_policy.AI_REVIEW_PROMPT_VERSION, reading_review.VERSION, dish_info.DISH_INFO_PROMPT_VERSION]


def _meta(connection, key):
    row = connection.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    try:
        value = json.loads(row[0]) if row else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def current(connection, root: Path, now: datetime) -> bool:
    state = _meta(connection, 'index_checkpoint')
    if not state or state.get('retry') or state.get('context') != _context(connection, root):
        return False
    try:
        last = datetime.fromisoformat(state['last_full']).astimezone(now.tzinfo)
    except (ValueError, KeyError, TypeError, OverflowError):
        return False
    return day(last) == day(now) and state.get('links') == link_stamp(root)


def _stamp(path):
    stamp = file_fingerprint(path)
    return list(stamp) if stamp is not None else None


def link_stamp(root):
    return _stamp(root / '.link-only/sources.json')


def root_identity(root):
    stamp = file_fingerprint(root)
    return [str(root), *stamp[:2]] if stamp else None


def same_root(connection, root):
    state = _meta(connection, 'index_checkpoint') or {}
    return state.get('root') == root_identity(root)


@dataclass
class Discovery:
    """Watch parents, raw outputs and multi-dish plans even when they have no recipe."""
    root: Path
    directories: dict = field(default_factory=dict)
    plans: dict = field(default_factory=dict)

    def observe(self, folder, children, files):
        if 'recipe.json' not in files:
            name = folder.relative_to(self.root).as_posix()
            self.directories[name] = _stamp(folder)
            if DISH_PLAN_FILE_NAME in files or 'dishes' in children:
                self.plans[name] = _stamp(folder / DISH_PLAN_FILE_NAME)

    def save(self, connection):
        value = json.dumps({'directories': self.directories, 'plans': self.plans}, ensure_ascii=False)
        connection.execute("INSERT OR REPLACE INTO meta VALUES('index_discovery',?)", (value,))
        connection.execute("DELETE FROM meta WHERE key='index_rediscover'")


def _digest(paths, stamps):
    return hashlib.sha256(paths.encode() + repr(stamps).encode()).digest()


def _dependencies(root, item):
    # Prefix paths local to the dish with ./ to avoid storing the same long
    # creator/title prefix for every file. Book inputs live outside the menu.
    folder = item.folder

    def relative(path):
        if path.is_relative_to(folder):
            return './' + path.relative_to(folder).as_posix()
        if path.is_relative_to(root):
            return path.relative_to(root).as_posix()
        return {'book': path.relative_to(data_root()).as_posix()}

    paths = json.dumps([relative(path) for path in item.dependencies], ensure_ascii=False, separators=(',', ':'))
    return folder.relative_to(root).as_posix(), paths, _digest(paths, item.fingerprint)


def save(connection, root, candidates, protected, *, discovery=None, full=False, errors=False, links=None,
         removed=False):
    # index_folders replacement/deletion cascades to these rows. Retained
    # payloads must be retried, not certified against an unreadable input.
    connection.executemany('INSERT OR REPLACE INTO index_dependencies VALUES(?,?,?)',
                           (_dependencies(root, item) for key, group in candidates.items()
                            if key not in protected for item in group))
    if removed:
        # The removed recipe may now be a raw output. Watch it again even
        # if its parent directory never changes when recipe.json reappears.
        connection.execute("INSERT OR REPLACE INTO meta VALUES('index_rediscover','1')")
    if errors:
        if full:
            # Keep the last good root identity so a later legitimate removal
            # is distinguishable from a missing mount during recovery.
            state = _meta(connection, 'index_checkpoint') or {}
            state['retry'] = True
            connection.execute("INSERT OR REPLACE INTO meta VALUES('index_checkpoint',?)", (json.dumps(state),))
        return
    if discovery is not None:
        discovery.save(connection)
    if full:
        state = dict(context=_context(connection, root), root=root_identity(root), links=links,
                     last_full=datetime.now().astimezone().isoformat())
        connection.execute("INSERT OR REPLACE INTO meta VALUES('index_checkpoint',?)", (json.dumps(state),))


def _safe(name):
    return (isinstance(name, str) and name and not os.path.isabs(name) and not os.path.splitdrive(name)[0]
            and '..' not in name.split('/') and '\\' not in name and '\x00' not in name)


def _unchanged(root, name, paths, digest):
    try:
        names = json.loads(paths)
    except (ValueError, TypeError):
        return False
    if not isinstance(names, list) or not names:
        return False
    folder = os.path.join(root, name)
    external = iter(())
    if not all(map(_safe, names)):
        if not all(_safe(n) or (isinstance(n, dict) and set(n) == {'book'}) for n in names):
            return False
        # Never interpret a saved checkpoint as permission to stat an arbitrary
        # external path. Derive the allowed dependencies from this recipe again.
        from .book_evidence import dependencies
        from .file_cache import read_json_cached

        try:
            allowed = dependencies(read_json_cached(Path(folder) / 'recipe.json'))
            library = data_root()
            if [n for n in names if isinstance(n, dict)] != [{'book': p.relative_to(library).as_posix()} for p in allowed]:
                return False
            external = iter(allowed)
        except (OSError, ValueError, KeyError, TypeError):
            return False
    stamps = tuple(file_fingerprint(next(external) if isinstance(path, dict)
                                    else os.path.join(folder, path[2:]) if path.startswith('./')
                                    else os.path.join(root, path)) for path in names)
    return _digest(paths, stamps) == digest and all(map(fingerprint_is_stable, stamps))


@dataclass
class Changes:
    folders: set[str]
    checked: int
    discovery: Discovery | None


def changes(connection: sqlite3.Connection, root: Path) -> Changes | None:
    """Diff a committed checkpoint. None requests the normal full recovery path."""
    if not root.is_dir() or root.is_symlink():
        raise OSError('菜谱输出目录暂不可用，保留现有菜单')
    if not same_root(connection, root):
        return None
    state = _meta(connection, 'index_discovery') or {}
    directories, plans = state.get('directories'), state.get('plans')
    if (not isinstance(directories, dict) or '.' not in directories or not isinstance(plans, dict)
            or not all(map(_safe, directories)) or not all(map(_safe, plans))):
        return None
    if any(_stamp(root / folder / DISH_PLAN_FILE_NAME) != stamp for folder, stamp in plans.items()):
        return None
    if connection.execute('''SELECT 1 FROM admin_recipe_cards c WHERE NOT EXISTS
            (SELECT 1 FROM index_folders f WHERE f.recipe_id=c.id) LIMIT 1''').fetchone():
        return None
    discovery = None
    found = None
    if (connection.execute("SELECT 1 FROM meta WHERE key='index_rediscover'").fetchone()
            or any(_stamp(root / name) != stamp for name, stamp in directories.items())):
        discovery = Discovery(root)
        found = {folder.relative_to(root).as_posix() for folder in iter_output_folders(root, observe=discovery.observe)
                 if (folder / 'recipe.json').is_file()}
        if discovery.plans != plans:
            return None
    changed = set()
    checked = 0
    for name, paths, digest in connection.execute('''SELECT f.folder,d.paths,d.fingerprint
            FROM index_folders f LEFT JOIN index_dependencies d ON f.folder=d.folder'''):
        if not _safe(name):
            return None
        checked += 1
        if found is not None:
            if name not in found:
                if (root / name / 'recipe.json').exists():
                    # A newly added parent can subsume an older nested output.
                    return None
                changed.add(name)
                continue
            found.remove(name)
        if not _unchanged(str(root), name, paths, digest):
            changed.add(name)
    changed.update(found or ())
    return Changes(changed, checked, discovery)
