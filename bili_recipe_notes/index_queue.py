from __future__ import annotations

import logging
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from .output_layout import load_dish_plan


def enqueue(connection, folder: str) -> None:
    connection.execute('INSERT OR REPLACE INTO index_queue VALUES(?,?)', (folder, uuid.uuid4().hex))


def notify(path: Path, data) -> None:
    step_media = path.name == 'steps.json' and path.parent.name == '.step-media'
    if not step_media and path.name not in {'recipe.json', 'recipe.ai-review.json', 'transcript.json', 'recipe.dish-info.json',
                         'recipe.reading-info.json', 'quality.json', 'dish-plan.json', 'source.json', 'job.json'} and path.parent.name != 'candidates':
        return
    try:
        folder = path.resolve().parent
        if step_media:
            folder = folder.parent
        if folder.name == 'candidates' and folder.parent.name == '.frame-selection' and isinstance(data, dict):
            output = folder.parent.parent
            folder = (output / str(data.get('folder') or '')).resolve()
            if folder == output or not folder.is_relative_to(output):
                return
        for root in folder.parents:
            if root.name != 'recipes':
                continue
            database = root.parent / 'state/mobile-sync.sqlite3'
            if not database.is_file():
                return
            relative = folder.relative_to(root)
            if any(part.startswith('.') for part in relative.parts):
                return
            with closing(sqlite3.connect(database.as_uri()+'?mode=rw', uri=True, timeout=5)) as connection:
                if connection.execute('PRAGMA user_version').fetchone()[0] >= 9:
                    with connection:
                        enqueue(connection, relative.as_posix())
            return
    except (sqlite3.Error, OSError, ValueError):
        logging.getLogger(__name__).exception('排队失败，将在下一轮全量检查补录 %s', path)


def _collection_scan_required(connection, folder: Path, name: str) -> bool:
    if (folder / 'dishes').exists() or (folder / 'dishes').is_symlink():
        return True
    # The generator also writes a plan for a single dish stored in the source
    # folder. Only real collections and ambiguous plans need full discovery.
    try:
        plan = load_dish_plan(folder)
    except (OSError, ValueError, TypeError):
        return True
    if plan is None:
        return False
    if any(dish.get('output_folder') != '.' for dish in plan['dishes']):
        return True
    # An earlier collection may have been replaced by one root-level recipe.
    # Use a prefix lookup without treating characters in the title as wildcards.
    prefix = name + '/'
    first = connection.execute('SELECT folder FROM index_folders WHERE folder>=? ORDER BY folder LIMIT 1',
                               (prefix,)).fetchone()
    return first is not None and first[0].startswith(prefix)


def scoped_folders(connection, root: Path, pending) -> list[Path] | None:
    paths = set(pending)
    if '*' in paths:
        return None
    for relative in pending:
        paths.update(row[0] for row in connection.execute('''SELECT folder FROM index_folders WHERE recipe_id=
            (SELECT recipe_id FROM index_folders WHERE folder=?)''', (relative,)))
    folders = []
    for name in sorted(paths):
        folder = root / name
        # Missing leaves are valid deletions. A missing root, symlink or
        # collection needs the full discovery and retention checks.
        if (folder.resolve() != folder or not folder.is_relative_to(root) or folder == root
                or any(part.startswith('.') for part in Path(name).parts)
                or 'dishes' in Path(name).parts or _collection_scan_required(connection, folder, name)):
            return None
        folders.append(folder)
    return folders


def set_scope(connection, root, folders, candidates, failed, partial):
    names = [(folder.relative_to(root).as_posix(),) for folder in folders if folder not in failed]
    if partial:
        connection.execute('CREATE TEMP TABLE index_scope(id TEXT PRIMARY KEY)')
        connection.executemany('INSERT OR IGNORE INTO index_scope SELECT recipe_id FROM index_folders WHERE folder=?',
                               ((folder.relative_to(root).as_posix(),) for folder in folders))
        connection.executemany('INSERT OR IGNORE INTO index_scope VALUES(?)', ((key,) for key in candidates))
        connection.executemany('DELETE FROM index_folders WHERE folder=?', names)
    elif not failed:
        connection.execute('DELETE FROM index_folders')
    connection.executemany('INSERT OR REPLACE INTO index_folders VALUES(?,?)',
                           ((item.folder.relative_to(root).as_posix(), identity)
                            for identity, group in candidates.items() for item in group))
    return ' WHERE id IN (SELECT id FROM index_scope)' if partial else ''
