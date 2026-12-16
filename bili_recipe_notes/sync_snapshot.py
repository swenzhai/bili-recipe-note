from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

PAGE_SIZE = 40
SECTIONS = ('recipe', 'practice_log', 'meal_plan')
SUMMARY_FIELDS = ('id', 'title', 'category', 'total_time', 'tags', 'creator_name', 'uploader', 'cuisine', 'summary',
                  'ingredients', 'seasonings', 'cover_image_sha256', 'cover_image_status', 'cover_source_kind',
                  'cover_source_label', 'source_url', 'difficulty', 'servings')


def menu_entry(row: sqlite3.Row, *, details: bool) -> dict:
    recipe = json.loads(row['payload_json'])
    if not details:
        info = recipe.get('dish_info') or {}
        recipe = {key: recipe[key] for key in SUMMARY_FIELDS if key in recipe}
        if info.get('summary'):
            recipe['dish_info'] = {'summary': info['summary']}
        recipe['summary_only'] = True
    return {**recipe, 'published': bool(row['published']), 'recommended': bool(row['recommended']),
            'menu_revision': row['revision']}


def snapshot_page(connection: sqlite3.Connection, requested: set[str], page: dict, practice: Callable) -> tuple:
    watermark = int(connection.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])
    revision = page.get('revision', watermark)
    sections = [name for name in SECTIONS if name in requested]
    section = page.get('section', sections[0])
    after = page.get('after', '')
    if section not in sections or revision > watermark:
        raise ValueError('菜单快照已失效，请重新同步')
    queries = {
        'recipe': 'SELECT id,payload_json,published,recommended,revision FROM recipes WHERE deleted_at IS NULL AND published=1',
        'practice_log': 'SELECT * FROM practice_logs WHERE deleted_at IS NULL',
        'meal_plan': 'SELECT id,payload_json FROM meal_plans WHERE deleted_at IS NULL',
    }
    changes = []
    for name in sections[sections.index(section):]:
        remaining = PAGE_SIZE - len(changes)
        rows = connection.execute(queries[name] + ' AND id>? ORDER BY id LIMIT ?', (after, remaining + 1)).fetchall()
        for row in rows[:remaining]:
            if name == 'recipe':
                payload = menu_entry(row, details=False)
            elif name == 'practice_log':
                payload = practice(row)
            else:
                payload = json.loads(row['payload_json'])
            changes.append({'revision': revision, 'entity_type': name, 'entity_id': row['id'],
                            'action': 'upsert', 'payload': payload})
            after = row['id']
        if len(rows) > remaining:
            return changes, 0, {'revision': revision, 'section': name, 'after': after}
        after = ''
    return changes, revision, None


def recipe_details(connection: sqlite3.Connection, ids: list[str]) -> list[dict]:
    if not 1 <= len(ids) <= PAGE_SIZE:
        raise ValueError('每次可读取 1 至 40 道菜')
    placeholders = ','.join('?' for _ in ids)
    rows = connection.execute('SELECT payload_json,published,recommended,revision FROM recipes '
                              f'WHERE deleted_at IS NULL AND published=1 AND id IN ({placeholders})', ids)
    return [menu_entry(row, details=True) for row in rows]
