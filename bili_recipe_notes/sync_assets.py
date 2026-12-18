from __future__ import annotations

import sqlite3
from pathlib import Path


def reconcile_assets(connection: sqlite3.Connection, chosen: dict, protected_ids: set[str], now: str,
                     root, partial=False) -> None:
    """Resolve shared images independently of which recipe payloads changed."""
    scope = ' WHERE recipe_id IN (SELECT id FROM index_scope)' if partial else ''
    indexed = {row['sha256']: row for row in connection.execute('SELECT sha256,recipe_id,path,kind FROM assets' + scope)}
    if not protected_ids:
        connection.execute('DELETE FROM index_images' + scope)
    else:
        connection.executemany('DELETE FROM index_images WHERE recipe_id=?',
                               ((row[0],) for row in connection.execute('SELECT DISTINCT recipe_id FROM index_images' + scope).fetchall()
                                if row[0] not in protected_ids))
    owners = {}
    for recipe_id, candidate in chosen.items():
        if recipe_id in protected_ids:
            continue
        for asset in candidate.assets:
            digest = asset['sha256']
            relative = Path(asset['_path']).relative_to(root).as_posix()
            connection.execute('INSERT OR REPLACE INTO index_images VALUES(?,?,?,?,?,?)',
                               (recipe_id, digest, relative, asset['kind'], asset['mime_type'], asset['byte_size']))
            if partial and digest not in indexed:
                shared = connection.execute('SELECT 1 FROM assets WHERE sha256=?', (digest,)).fetchone()
                if shared:
                    continue
            previous = indexed.get(digest)
            if previous and previous['kind'] == 'practice_photo':
                continue
            if digest not in owners or (previous and previous['path'] == asset['_path']):
                owners[digest] = asset
    for digest in indexed.keys() - owners.keys():
        if not partial or indexed[digest]['recipe_id'] in protected_ids:
            continue
        alternate = connection.execute('SELECT * FROM index_images WHERE digest=? LIMIT 1', (digest,)).fetchone()
        if alternate:
            owners[digest] = dict(recipe_id=alternate['recipe_id'], _path=str(root / alternate['path']),
                                  mime_type=alternate['mime'], byte_size=alternate['bytes'], kind=alternate['kind'])
    connection.executemany(
        'DELETE FROM assets WHERE sha256=?',
        ((digest,) for digest, row in indexed.items() if digest not in owners
         and row['kind'] != 'practice_photo' and row['recipe_id'] not in protected_ids),
    )
    connection.executemany(
        'INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?)',
        ((digest, asset['recipe_id'], asset['_path'], asset['mime_type'], asset['byte_size'], asset['kind'], now)
         for digest, asset in owners.items() if digest not in indexed or indexed[digest]['path'] != asset['_path']
         or indexed[digest]['recipe_id'] != asset['recipe_id']),
    )
