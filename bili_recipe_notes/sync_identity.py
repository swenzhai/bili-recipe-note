"""Resolve legacy IDs that ignored a PDF page or the case of a Bilibili BV code."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

from .sync_common import _canonical_json


_PREFIX = 'recipe_scope:'


def scope(url):
    parsed = urlparse(str(url or ''))
    if parsed.scheme == 'pdf' or parsed.path.lower().endswith('.pdf'):
        pages = parse_qs(parsed.fragment).get('page', [])
        if len(pages) == 1 and re.fullmatch('[1-9][0-9]*', pages[0]):
            return 'page:' + pages[0]
    if parsed.hostname in ('www.bilibili.com', 'bilibili.com', 'm.bilibili.com'):
        match = re.fullmatch(r'/video/[Bb][Vv]([a-zA-Z0-9]{10})/?', parsed.path)
        if match:
            return 'bv:' + match[1]
    return None


def owners(connection):
    return {key[len(_PREFIX):]: value for key, value in
            connection.execute("SELECT key,value FROM meta WHERE key GLOB ?", (_PREFIX + '*',))}


def resolved_id(owners, original, source_url):
    if original not in owners:
        return original
    key = scope(source_url)
    if not key or key == owners[original]:
        return original
    return str(uuid.uuid5(uuid.UUID(original), key))


def resolve_candidate(known, item):
    # The in-memory file cache still describes the original sync-meta.json.
    # Never mutate it or the archived source when building a distinct payload.
    identity = resolved_id(known, item.recipe_id, item.payload.get('source_url'))
    if identity == item.recipe_id:
        return item
    payload = {**item.payload, 'id': identity,
               'assets': [{**asset, 'recipe_id': identity} for asset in item.payload['assets']]}
    assets = [{**asset, 'recipe_id': identity} for asset in item.assets]
    return replace(item, recipe_id=identity, payload=payload, assets=assets,
                   content_hash=hashlib.sha256(_canonical_json(payload).encode()).hexdigest())


def _conflicting_owner(connection, original, group):
    keys = {scope(item.payload.get('source_url')) for item in group}
    if None in keys:
        return None
    # The previous owner may already have been removed. Its tombstone still
    # owns the ID used by offline orders, favourites and practice notes.
    if len(keys) == 1:
        row = connection.execute('SELECT payload_json FROM recipes WHERE id=? AND content_hash<>?',
                                 (original, group[0].content_hash)).fetchone()
        owner = scope(json.loads(row[0]).get('source_url')) if row else None
        return owner if owner not in keys else None
    row = connection.execute('SELECT payload_json FROM recipes WHERE id=?', (original,)).fetchone()
    owner = scope(json.loads(row[0]).get('source_url')) if row else None
    if owner:
        return owner
    # An already hidden entry can have a management card only.
    card = connection.execute('SELECT output_folder FROM admin_recipe_cards WHERE id=?', (original,)).fetchone()
    previous = next((item for item in group if card and str(item.folder) == card[0]), None)
    return scope((previous or max(group, key=lambda item: item.modified_ns)).payload['source_url'])


def separate_sources(connection, candidates):
    """Leave true duplicate archives together, including all their visibility decisions."""
    known = owners(connection)
    assigned = {}
    result = {}
    for original, group in candidates.items():
        if original not in known and (owner := _conflicting_owner(connection, original, group)):
            known[original] = owner
            assigned[_PREFIX + original] = owner
        for item in group:
            resolved = resolve_candidate(known, item)
            result.setdefault(resolved.recipe_id, []).append(resolved)
    return result, assigned
