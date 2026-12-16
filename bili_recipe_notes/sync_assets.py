from __future__ import annotations

import sqlite3


def reconcile_assets(connection: sqlite3.Connection, chosen: dict, protected_ids: set[str], now: str) -> None:
    """Resolve shared images independently of which recipe payloads changed."""
    indexed = {row['sha256']: row for row in connection.execute('SELECT sha256,recipe_id,path,kind FROM assets')}
    owners = {}
    for recipe_id, candidate in chosen.items():
        if recipe_id in protected_ids:
            continue
        for asset in candidate.assets:
            digest = asset['sha256']
            previous = indexed.get(digest)
            if previous and previous['kind'] == 'practice_photo':
                continue
            if digest not in owners or (previous and previous['path'] == asset['_path']):
                owners[digest] = asset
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
