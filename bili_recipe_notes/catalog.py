from __future__ import annotations

import json
import re
import sqlite3

from .cover_policy import MANUALLY_APPROVED_COVER_STATUSES
from .file_cache import file_fingerprint
from .quality import browsing_quality
from .review_policy import pending_item_ids


COVER_DECIDED = MANUALLY_APPROVED_COVER_STATUSES | {'no_suitable', 'unavailable'}
REVIEW_FOCUS = {'invalid', 'classification', 'missing', 'original', 'questions', 'reading'}
COOKING_STATUS = {'cook_ready': 'ready', 'cook_reference': 'reference'}
ALIASES = {'西红柿': '番茄', '洋芋': '土豆', '马铃薯': '土豆', '青葱': '小葱', '芫荽': '香菜',
           '包菜': '卷心菜', '圆白菜': '卷心菜', '花椰菜': '菜花', '凤梨': '菠萝'}


def initialize(connection: sqlite3.Connection) -> None:
    existing = {row[1] for row in connection.execute('PRAGMA table_info(admin_recipe_cards)')}
    for name, kind in {'title': 'TEXT', 'category': 'TEXT', 'creator': 'TEXT', 'confirmed': 'INTEGER',
                       'pending': 'INTEGER', 'review_focus': 'TEXT', 'covered': 'INTEGER', 'cover_verdict': 'TEXT',
                       'ai_corrected_count': 'INTEGER NOT NULL DEFAULT 0',
                       'score': 'INTEGER', 'minutes': 'INTEGER', 'cooking_verdict': 'TEXT',
                       'search_text': 'TEXT', 'updated': 'TEXT', 'published': 'INTEGER', 'source_hash': 'TEXT'}.items():
        if name not in existing:
            connection.execute(f'ALTER TABLE admin_recipe_cards ADD COLUMN {name} {kind}')
    connection.executescript('''
        CREATE INDEX IF NOT EXISTS cards_title ON admin_recipe_cards(hidden,title,id);
        CREATE INDEX IF NOT EXISTS cards_category ON admin_recipe_cards(category,hidden,title,id);
        CREATE INDEX IF NOT EXISTS cards_recent ON admin_recipe_cards(hidden,updated DESC,id);
        CREATE INDEX IF NOT EXISTS cards_review ON admin_recipe_cards(hidden,confirmed,title,id);
        CREATE INDEX IF NOT EXISTS cards_pending ON admin_recipe_cards(pending,title,id);
        CREATE INDEX IF NOT EXISTS cards_corrected ON admin_recipe_cards(title,id) WHERE ai_corrected_count>0;
        CREATE INDEX IF NOT EXISTS cards_review_focus ON admin_recipe_cards(review_focus,title,id);
        CREATE INDEX IF NOT EXISTS cards_cooking ON admin_recipe_cards(cooking_verdict,hidden,title,id);
        CREATE INDEX IF NOT EXISTS cards_coverage ON admin_recipe_cards(hidden,covered,published,pending);
        CREATE INDEX IF NOT EXISTS cards_quality ON admin_recipe_cards(hidden,score);
        CREATE INDEX IF NOT EXISTS cards_author ON admin_recipe_cards(creator,hidden,title,id);
        CREATE INDEX IF NOT EXISTS cards_ready ON admin_recipe_cards(title);
        CREATE INDEX IF NOT EXISTS cards_folder ON admin_recipe_cards(output_folder);
        CREATE INDEX IF NOT EXISTS recipes_folder ON recipes(output_folder);
        CREATE INDEX IF NOT EXISTS assets_owner ON assets(recipe_id);
        CREATE TABLE IF NOT EXISTS ingredients(name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS recipe_ingredients(
            recipe_id TEXT REFERENCES admin_recipe_cards(id) ON DELETE CASCADE,
            name TEXT REFERENCES ingredients(name), PRIMARY KEY(recipe_id,name));
        CREATE INDEX IF NOT EXISTS ingredient_dishes ON recipe_ingredients(name,recipe_id);
        CREATE TRIGGER IF NOT EXISTS drop_unused_ingredient AFTER DELETE ON recipe_ingredients
        WHEN NOT EXISTS (SELECT 1 FROM recipe_ingredients WHERE name=OLD.name)
        BEGIN
            DELETE FROM ingredients WHERE name=OLD.name;
        END;
        CREATE TABLE IF NOT EXISTS recipe_search_keys(
            search_id INTEGER PRIMARY KEY, recipe_id TEXT UNIQUE NOT NULL REFERENCES admin_recipe_cards(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS index_queue(folder TEXT PRIMARY KEY,token TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS index_folders(folder TEXT PRIMARY KEY,recipe_id TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS folders_by_recipe ON index_folders(recipe_id);
        CREATE TABLE IF NOT EXISTS index_dependencies(
            folder TEXT PRIMARY KEY REFERENCES index_folders(folder) ON DELETE CASCADE,
            paths TEXT NOT NULL, fingerprint BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS index_images(recipe_id TEXT,digest TEXT,path TEXT,kind TEXT,mime TEXT,bytes INTEGER,
            PRIMARY KEY(recipe_id,digest));
        CREATE INDEX IF NOT EXISTS shared_images ON index_images(digest);
        CREATE TRIGGER IF NOT EXISTS update_card_menu AFTER UPDATE OF published,updated_at ON recipes
        BEGIN
            UPDATE admin_recipe_cards SET published=NEW.published,updated=NEW.updated_at WHERE id=NEW.id;
        END;
    ''')
    if not any(row[0] == 'fts5' for row in connection.execute('PRAGMA module_list')):
        connection.execute("INSERT OR REPLACE INTO meta VALUES('search_disabled','1')")
        return
    disabled = connection.execute("DELETE FROM meta WHERE key='search_disabled'").rowcount
    if disabled or not has_search(connection):
        connection.execute('DROP TABLE IF EXISTS recipe_search')
        connection.execute('CREATE VIRTUAL TABLE recipe_search USING fts5(terms,detail=none,columnsize=0)')
        for identity, text in connection.execute('SELECT id,search_text FROM admin_recipe_cards WHERE search_text IS NOT NULL'):
            _index_text(connection, identity, text)


def has_search(connection):
    return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE name='recipe_search' AND NOT EXISTS "
                                   "(SELECT 1 FROM meta WHERE key='search_disabled')").fetchone())


def normalize(value: str) -> str:
    value = value.strip().casefold()
    for alias, standard in ALIASES.items():
        value = value.replace(alias, standard)
    return value


_OCTOPUS = re.compile(r'章鱼|八带(?:鱼|蛸|鮹)?')


def menu_search_name(value: str) -> str:
    """Fold regional names on lookup without re-labelling ingredients or old index entries."""
    return _OCTOPUS.sub('八爪鱼', value)


def _tokens(value: str) -> set[str]:
    return {word[index:index+2] for word in re.findall(r'[a-z0-9\u3400-\u9fff]+', value)
            for index in range(len(word) - 1)}


def _minutes(value) -> int | None:
    match = re.fullmatch(r'约?\s*(?:(\d{1,4})\s*小时)?\s*(?:(\d{1,4})\s*分(?:钟)?)?', str(value or '').strip())
    if match and any(match.groups()):
        return int(match[1] or 0) * 60 + int(match[2] or 0)
    return None


def _index_text(connection, identity, text):
    connection.execute('INSERT OR IGNORE INTO recipe_search_keys(recipe_id) VALUES(?)', (identity,))
    connection.execute('INSERT OR REPLACE INTO recipe_search(rowid,terms) SELECT search_id,? FROM recipe_search_keys WHERE recipe_id=?',
                       (' '.join(sorted(_tokens(text))), identity))


def review_status(state: dict) -> str:
    """One primary status per card. The corrected filter also includes pending cards."""
    if state['manual_completed']:
        return 'confirmed'
    if state['needs_confirmation']:
        return 'needs_review'
    return 'ai_corrected' if state.get('ai_corrected_count') else 'reviewed'


def review_attention(state: dict, reading: dict | None) -> dict:
    """Partition the pending queue without changing any AI or human verdict."""
    if not state['needs_confirmation']:
        return {}
    if not state.get('ai_valid'):
        return {'review_focus': 'invalid'}
    if state['classification'] != 'recipe':
        return {'review_focus': 'classification'}
    issues = len(pending_item_ids(state))
    if not state['has_transcript']:
        focus = 'missing'
    elif not reading or not reading.get('steps'):
        focus = 'original'
    elif reading.get('uncertain_points'):
        focus = 'questions'
    else:
        focus = 'reading'
    return {'review_focus': focus, 'review_issues': issues}


def update_card(connection, identity, folder, hidden, document, payload, score, content_hash, use_fts):
    card = json.loads(document)
    review = card['review_state'] or {}
    ingredients = {normalize(str(item.get('name') or '')) for field in ('ingredients', 'seasonings')
                   for item in payload.get(field) or [] if isinstance(item, dict) and item.get('name')}
    steps = [str(step.get('action') or '') for step in payload.get('steps') or [] if isinstance(step, dict)]
    text = normalize(' '.join([card['title'], card['creator_name'], card['category'], card['ingredients'],
                               str(payload.get('summary', '')), str(payload.get('seasonings', [])),
                               str(card['payload'].get('tags', [])), str(payload.get('cuisine', '')),
                               *sorted(ingredients), *steps]))
    connection.execute('''
        INSERT INTO admin_recipe_cards(id,output_folder,hidden,card_json,title,category,creator,confirmed,
            pending,review_focus,ai_corrected_count,covered,cover_verdict,cooking_verdict,score,minutes,
            search_text,source_hash,updated,published)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,COALESCE((SELECT updated_at FROM recipes WHERE id=?),''),
            COALESCE((SELECT published FROM recipes WHERE id=?),1))
        ON CONFLICT(id) DO UPDATE SET output_folder=excluded.output_folder,hidden=excluded.hidden,
            card_json=excluded.card_json,title=excluded.title,category=excluded.category,creator=excluded.creator,
            confirmed=excluded.confirmed,pending=excluded.pending,review_focus=excluded.review_focus,
            ai_corrected_count=excluded.ai_corrected_count,covered=excluded.covered,score=excluded.score,
            cover_verdict=excluded.cover_verdict,cooking_verdict=excluded.cooking_verdict,
            minutes=excluded.minutes,search_text=excluded.search_text,source_hash=excluded.source_hash,
            updated=excluded.updated,published=excluded.published
    ''', (identity, folder, hidden, document, card['title'], card['category'], card['creator_name'],
          review.get('manual_completed'), review.get('needs_confirmation'), card.get('review_focus'),
          review.get('ai_corrected_count', 0),
          card['payload'].get('cover_image_status') in COVER_DECIDED, card.get('cover_verdict'),
          (card.get('cooking_review') or {}).get('verdict'), score, _minutes(payload.get('total_time')),
          text, content_hash, identity, identity))
    previous = {row[0] for row in connection.execute('SELECT name FROM recipe_ingredients WHERE recipe_id=?', (identity,))}
    connection.executemany('DELETE FROM recipe_ingredients WHERE recipe_id=? AND name=?',
                           ((identity, name) for name in previous - ingredients))
    added = ingredients - previous
    connection.executemany('INSERT OR IGNORE INTO ingredients VALUES(?)', ((name,) for name in added))
    connection.executemany('INSERT INTO recipe_ingredients VALUES(?,?)', ((identity, name) for name in added))
    if use_fts:
        _index_text(connection, identity, text)


_PREFERENCE_JOIN = "LEFT JOIN kitchen_preferences AS pref ON pref.recipe_id=card.id AND pref.profile='owner'"
_RATING = "COALESCE(pref.rating,json_extract(card.card_json,'$.taste_rating'),0)"


def _rows(connection, where, params, order, limit, offset=0):
    rows = connection.execute(f'''SELECT card.id,card.output_folder,card.hidden,card.card_json,card.published,
        card.updated AS updated_at,COALESCE(recipe.recommended,0) AS recommended,card.score,
        {_RATING} AS rating,COALESCE(pref.wanted,0) AS wanted,COALESCE(pref.version,0) AS pref_version
        FROM admin_recipe_cards AS card LEFT JOIN recipes AS recipe ON recipe.id=card.id {_PREFERENCE_JOIN}
        WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?''', (*params, limit, offset))
    return [{**json.loads(row['card_json']), 'id': row['id'], 'output_folder': row['output_folder'],
             'published': bool(row['published']), 'hidden': bool(row['hidden']), 'recommended': bool(row['recommended']),
             'preference': {'rating': row['rating'], 'wanted': bool(row['wanted']), 'version': row['pref_version']},
             'updated_at': row['updated_at'], 'quality_score': row['score']} for row in rows]


def _ready(connection):
    connection.execute('BEGIN')
    return (connection.execute('SELECT 1 FROM admin_recipe_cards LIMIT 1').fetchone() is not None
            and not connection.execute('SELECT 1 FROM admin_recipe_cards WHERE title IS NULL LIMIT 1').fetchone())


def overview(store):
    with store._connect() as connection:
        if not _ready(connection):
            return None
        counts = connection.execute('''SELECT count(*) AS total,sum(hidden) AS hidden,
            sum(published AND NOT hidden) AS published,
            sum(NOT hidden AND NOT covered AND cover_verdict IS NOT 'matched') AS cover_pending,
            CASE WHEN count(pending)=count(*) THEN sum(ai_corrected_count>0) END AS review_corrected,
            CASE WHEN count(pending)=count(*) THEN sum(pending) END AS review_pending FROM admin_recipe_cards''').fetchone()
        return dict(counts), _rows(connection, 'card.hidden=0', [], 'card.updated DESC,card.id', 6)


def browse(store, query, category, visibility, published, page, page_size, review_status, cover_status, quality,
           rating="", sort="title", wanted=False, changes=""):
    with store._connect() as connection:
        if not _ready(connection):
            return None
        clauses = ['1']
        params = []
        if changes:
            field = "kitchen_conflicts" if changes == "conflict" else "kitchen_edition"
            clauses.append(f"json_extract(card.card_json,'$.{field}') IS NOT NULL")
        if wanted:
            clauses.append("pref.wanted=1")
        if rating:
            clauses.append(_RATING + (">=?" if rating == "4+" else "=?"))
            params.append(4 if rating == "4+" else int(rating))
        if review_status in COOKING_STATUS:
            clauses.append('card.cooking_verdict=? AND card.hidden=0')
            clauses.append("json_extract(card.card_json,'$.kitchen_conflicts') IS NULL")
            params.append(COOKING_STATUS[review_status])
        if review_status == 'corrected':
            clauses.append('card.ai_corrected_count>0')
        elif review_status == 'reviewed':
            clauses.append('card.ai_corrected_count=0')
        if review_status in REVIEW_FOCUS:
            if connection.execute("SELECT 1 FROM admin_recipe_cards WHERE pending=1 AND review_focus IS NULL LIMIT 1").fetchone():
                return None  # Pre-upgrade cards awaiting the first full index.
            clauses.append('card.review_focus=?')
            params.append(review_status)
        for column, value in [('hidden', None if visibility == 'all' else visibility == 'hidden'),
                              ('category', category or None), ('published', None if published == 'all' else published == 'true'),
                              ('pending', review_status == 'pending' if review_status in ('pending', 'reviewed') else None),
                              ('confirmed', review_status == 'confirmed' if review_status in ('unconfirmed', 'confirmed', 'reviewed') else None),
                              ('covered', cover_status == 'confirmed' if cover_status else None)]:
            if value is not None:
                clauses.append(f'card.{column}=?')
                params.append(value)
        if cover_status == 'pending':
            clauses.append("card.cover_verdict IS NOT 'matched'")
        elif cover_status in ('reviewed', 'flagged'):
            clauses.append('card.cover_verdict=?')
            params.append('matched' if cover_status == 'reviewed' else 'needs_review')
        tokens = set()
        # Existing FTS tokens use the author's spelling. Only expand affected search terms
        # and keep the other tokens eligible for the index, even in a mixed query.
        for term in normalize(query).split():
            aliases = any(part in term for part in ('八带', '八爪', '章鱼', '带鱼'))
            if aliases:
                connection.create_function('menu_search_name', 1, menu_search_name, deterministic=True)
            text = 'menu_search_name(card.search_text)' if aliases else 'card.search_text'
            minutes = re.fullmatch(r'(\d{1,4})分钟以内', term)
            if minutes:
                clauses.append('card.minutes<=?')
                params.append(int(minutes[1]))
            elif term.startswith('作者:'):
                clauses.append('card.creator=?')
                params.append(term[3:])
            elif term.startswith('食材:'):
                field = 'menu_search_name(name)' if aliases else 'name'
                clauses.append(f'card.id IN (SELECT recipe_id FROM recipe_ingredients WHERE {field}=?)')
                params.append(menu_search_name(term[3:]))
            elif term.startswith('-') and len(term) > 1:
                clauses.append(f'instr({text},?)=0')
                params.append(menu_search_name(term[1:]))
            else:
                clauses.append(f'instr({text},?)>0')
                params.append(menu_search_name(term))
                if not aliases:
                    tokens.update(_tokens(term))
        if tokens and has_search(connection):
            clauses.append('card.id IN (SELECT recipe_id FROM recipe_search JOIN recipe_search_keys '
                           'ON search_id=recipe_search.rowid WHERE recipe_search MATCH ?)')
            params.append(' AND '.join(f'"{token}"' for token in sorted(tokens)[:32]))
        if quality:
            lower, upper = {'low': (0, 64), 'medium': (65, 84), 'high': (85, 100)}[quality]
            overrides = {}
            for folder, candidate in list(store._recipe_candidates.items()):
                if any(file_fingerprint(path) != stamp for path, stamp in zip(candidate.dependencies, candidate.fingerprint)
                       if path.name in {'quality.json', 'transcript.json'}):
                    overrides[str(folder)] = browsing_quality(folder).score
            if overrides:
                connection.create_function('live_score', 2, lambda folder, score: overrides.get(folder, score))
            clauses.append(('live_score(card.output_folder,card.score)' if overrides else 'card.score') + ' BETWEEN ? AND ?')
            params.extend([lower, upper])
        where = ' AND '.join(clauses)
        join = _PREFERENCE_JOIN if rating or wanted else ""
        total = connection.execute(f'SELECT count(*) FROM admin_recipe_cards AS card {join} WHERE {where}', params).fetchone()[0]
        order = {"rating": _RATING + " DESC,", "updated": "card.updated DESC,"}.get(sort, "")
        rows = _rows(connection, where, params, order + 'card.title,card.id', page_size, (page-1)*page_size)
        if quality:
            for row in rows:
                row['quality_score'] = overrides.get(row['output_folder'], row['quality_score'])
        categories = [row[0] for row in connection.execute("SELECT DISTINCT category FROM admin_recipe_cards WHERE category<>'' ORDER BY category")]
        return rows, total, categories
