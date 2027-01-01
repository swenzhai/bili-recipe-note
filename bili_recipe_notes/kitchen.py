"""Personal preferences and owner edits, independent of recipes and audit evidence."""
from __future__ import annotations

import hashlib
import json
import shutil
from contextlib import contextmanager
from dataclasses import replace
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import catalog, sync_identity
from .storage import FileLockTimeout
from .sync_common import _canonical_json, utc_now

OWNER = "owner"


def initialize(connection):
    # Additive application tables, like the catalog. Keep the recipe wire protocol unchanged.
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS kitchen_preferences(
            profile TEXT NOT NULL, recipe_id TEXT NOT NULL, rating INTEGER NOT NULL CHECK(rating BETWEEN 0 AND 5),
            wanted INTEGER NOT NULL, version INTEGER NOT NULL, changed INTEGER NOT NULL, PRIMARY KEY(profile, recipe_id)
        );
        CREATE TABLE IF NOT EXISTS kitchen_editions(
            recipe_id TEXT NOT NULL, version INTEGER NOT NULL, saved_at TEXT NOT NULL,
            base_json TEXT NOT NULL, edited_json TEXT NOT NULL, PRIMARY KEY(recipe_id, version)
        );
        CREATE TABLE IF NOT EXISTS kitchen_answers(
            sequence INTEGER PRIMARY KEY, recipe_id TEXT NOT NULL, item TEXT NOT NULL,
            binding TEXT NOT NULL, choice TEXT NOT NULL, answered_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS kitchen_answer_index ON kitchen_answers(recipe_id,item,sequence);
        INSERT OR IGNORE INTO meta(key,value) VALUES ('kitchen_index','0');
        CREATE TRIGGER IF NOT EXISTS kitchen_menu_changed
            AFTER UPDATE OF published,revision,deleted_at ON recipes
            WHEN OLD.published IS NOT NEW.published OR OLD.revision IS NOT NEW.revision
                 OR OLD.deleted_at IS NOT NEW.deleted_at
            BEGIN UPDATE meta SET value=value+1 WHERE key='kitchen_index'; END;
        CREATE TRIGGER IF NOT EXISTS kitchen_card_added AFTER INSERT ON admin_recipe_cards
            BEGIN UPDATE meta SET value=value+1 WHERE key='kitchen_index'; END;
        CREATE TRIGGER IF NOT EXISTS kitchen_card_changed AFTER UPDATE ON admin_recipe_cards
            BEGIN UPDATE meta SET value=value+1 WHERE key='kitchen_index'; END;
        CREATE TRIGGER IF NOT EXISTS kitchen_card_removed AFTER DELETE ON admin_recipe_cards
            BEGIN UPDATE meta SET value=value+1 WHERE key='kitchen_index'; END;
    """)


class Preference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    rating: int = Field(ge=0, le=5)
    wanted: bool
    version: int = Field(ge=0)
    owner: bool
    epoch: str | None = Field(default=None, min_length=64, max_length=64)


def _epoch(connection):
    # Counters may repeat after restoring an earlier backup. Do not replay an offline change onto that copy.
    return _digest(dict(connection.execute("SELECT key,value FROM meta WHERE key IN ('server_id','restore_epoch')")))


def _preference(row):
    return {"rating": row["rating"], "wanted": bool(row["wanted"]), "version": row["version"]}


def write_preference(store, profile, identity, data: Preference, *, published=True):
    if data.owner != (profile == OWNER):
        raise HTTPException(409, "登录身份已变化，请重新查看当前星级")
    with store._write_connection() as connection:
        if data.epoch is not None and data.epoch != _epoch(connection):
            raise HTTPException(409, "厨房已恢复过备份，请核对最新星级")
        if not connection.execute(
            "SELECT 1 FROM recipes WHERE id=? AND deleted_at IS NULL AND (published=1 OR ?)", (identity, not published)
        ).fetchone():
            raise HTTPException(404, "这道菜暂不可用")
        row = connection.execute("SELECT * FROM kitchen_preferences WHERE profile=? AND recipe_id=?",
                                 (profile, identity)).fetchone()
        if row and row["rating"] == data.rating and row["wanted"] == data.wanted:
            return _preference(row)  # An acknowledgement may have been lost.
        if data.version != (row["version"] if row else 0):
            raise HTTPException(409, "另一台设备已经修改了偏好，请核对最新星级")
        key = "kitchen_profile:" + profile
        connection.execute("INSERT INTO meta(key,value) VALUES(?,1) ON CONFLICT(key) DO UPDATE SET value=value+1", (key,))
        connection.execute("""INSERT OR REPLACE INTO kitchen_preferences
                             VALUES(?,?,?,?,?,(SELECT value FROM meta WHERE key=?))""",
                           (profile, identity, data.rating, int(data.wanted), data.version + 1, key))
        return dict(rating=data.rating, wanted=data.wanted, version=data.version + 1)


def library_state(store, profile, since=""):
    """No audit quotations or personal practices in the public menu. Recheck visibility on every change."""
    owner = profile == OWNER
    with store._connect() as connection:
        connection.execute("BEGIN")
        counters = dict(connection.execute(
            "SELECT key,value FROM meta WHERE key IN ('server_id','restore_epoch','kitchen_index',?)",
            ("kitchen_profile:" + profile,)))
        tick = int(counters.pop("kitchen_profile:" + profile, 0))
        catalog_version = _digest([counters, profile])
        stamp = f"{catalog_version}:{tick}"
        if stamp == since:
            return {"unchanged": True, "stamp": stamp, "owner": owner}
        prior, _, value = since.partition(":")
        if prior == catalog_version and value.isdecimal() and len(value) <= 19 and int(value) < tick:
            # No visibility or source changes since the previous read. Personal changes need no menu transfer.
            changes = {row["recipe_id"]: _preference(row) for row in connection.execute("""
                SELECT p.* FROM kitchen_preferences p JOIN recipes r ON p.recipe_id=r.id
                JOIN admin_recipe_cards c ON c.id=r.id
                WHERE p.profile=? AND p.changed>? AND c.hidden=0 AND r.deleted_at IS NULL AND r.published=1
            """, (profile, int(value)))}
            return {"patch": changes, "stamp": stamp, "owner": owner}
        records = {}
        prefs = {}
        for row in connection.execute("""
            SELECT c.id, c.cooking_verdict, c.updated, r.revision, c.pending,
                   CASE WHEN c.cooking_verdict IS NULL THEN
                       (c.review_focus='classification' OR coalesce(json_array_length(r.payload_json,'$.steps'),0)=0)
                       ELSE 0 END AS excluded,
                   p.rating, p.wanted, p.version,
                   json_extract(c.card_json,'$.taste_rating') AS legacy
            FROM admin_recipe_cards c JOIN recipes r ON r.id=c.id
            LEFT JOIN kitchen_preferences p ON p.profile=? AND p.recipe_id=c.id
            WHERE c.hidden=0 AND r.deleted_at IS NULL AND r.published=1
        """, (profile,)):
            records[row["id"]] = [row["cooking_verdict"], row["updated"], row["revision"],
                                  bool(owner and row["pending"]), bool(row["excluded"])]
            if row["version"]:
                prefs[row["id"]] = _preference(row)
            elif owner and row["legacy"] in range(1, 6):
                prefs[row["id"]] = dict(rating=row["legacy"], wanted=False, version=0)
        return {"records": records, "preferences": prefs, "stamp": stamp, "owner": owner, "epoch": _epoch(connection)}


# The editor receives just the editable text, never IDs, audit fields, file names or timing provenance.
_FIELDS = {"title": 200, "servings": 100, "total_time": 120}
_MATERIAL = {"name": 200, "amount": 240, "stage": 200, "note": 800}
_GROUPS = {"ingredients": _MATERIAL, "seasonings": _MATERIAL,
           "steps": {"title": 300, "action": 6000, "heat": 200, "duration": 200, "tips": 1500}}


def _digest(value):
    return hashlib.sha256(_canonical_json(value).encode()).hexdigest()


def _text(value):
    return str(value or "").strip()


def editable(payload):
    result = {key: _text(payload.get(key)) for key in _FIELDS}
    for group, keys in _GROUPS.items():
        result[group] = [{key: _text(item.get(key)) for key in keys} for item in payload.get(group) or []
                         if isinstance(item, dict)]
    return result


def _validate(document, source):
    def check(item, fields):
        if not isinstance(item, dict) or item.keys() != fields.keys():
            raise HTTPException(422, "请仅修改菜谱正文")
        if any(not isinstance(v, str) or len(v) > fields[k] or "\0" in v for k, v in item.items()):
            raise HTTPException(422, "菜谱内容过长或格式错误")
        return {k: v.strip() for k, v in item.items()}

    if document.keys() != source.keys():
        raise HTTPException(422, "请填写完整的菜谱正文")
    result = check({k: document[k] for k in _FIELDS}, _FIELDS)
    if not result["title"]:
        raise HTTPException(422, "请填写菜名")
    for group, fields in _GROUPS.items():
        rows = document[group]
        if not isinstance(rows, list) or len(rows) > 300:
            raise HTTPException(422, "用料或步骤列表无效")
        if group == "steps" and len(rows) != len(source[group]):
            raise HTTPException(422, "请保留每一步的原片位置")
        result[group] = [check(item, fields) for item in rows]
        for index, item in enumerate(result[group]):
            key = "action" if group == "steps" else "name"
            if not item[key] and (index >= len(source[group]) or source[group][index][key]):
                raise HTTPException(422, "请补全用料名称或步骤做法")
    if len(_canonical_json(result)) > 150000:
        raise HTTPException(422, "菜谱内容过长")
    return result


def _combine(source, base, edited):
    """Carry human changes forward. Never reattach a quantity or image by position after a reorder."""
    result = dict(source)
    conflicts = []
    for key in _FIELDS:
        if edited[key] != base[key]:
            if source[key] not in (edited[key], base[key]):
                conflicts.append(key)
            result[key] = edited[key]
    for group in _GROUPS:
        before, after, fresh = base[group], edited[group], source[group]
        if before == after:
            continue
        anchor = "title" if group == "steps" else "name"
        anchors = [row[anchor] for row in before]
        ambiguous = (not all(anchors) or len(set(anchors)) < len(anchors)) and fresh != before
        if (ambiguous or len(before) != len(after) or anchors != [row[anchor] for row in fresh]
                or anchors != [row[anchor] for row in after]):
            result[group] = after
            if fresh != before and fresh != after:
                conflicts.append(group)
            continue
        rows = []
        for original, mine, latest in zip(before, after, fresh):
            changes = {k: v for k, v in mine.items() if v != original[k]}
            if any(latest[k] not in (original[k], v) for k, v in changes.items()):
                conflicts.append(group)
            rows.append({**latest, **changes})
        result[group] = rows
    return result, sorted(set(conflicts))


def _latest(connection, identity):
    return connection.execute("SELECT * FROM kitchen_editions WHERE recipe_id=? ORDER BY version DESC LIMIT 1",
                              (identity,)).fetchone()


def _same_steps_after_rename(base, edited):
    """Recognize old step anchors with one material renamed, independent of the dish's display name."""
    pairs = set()
    for group in ("ingredients", "seasonings"):
        if len(base[group]) != len(edited[group]):
            return False
        for old, new in zip(base[group], edited[group]):
            if old["name"] != new["name"]:
                pairs.add((old["name"], new["name"]))
    if len(pairs) != 1:
        return False
    before, after = pairs.pop()
    if not before or not after or before in after:
        return False
    anchors = [row["title"].replace(before, after) for row in base["steps"]]
    if anchors != [row["title"] for row in edited["steps"]]:
        return False
    if all(anchors) and len(set(anchors)) == len(anchors):
        return True
    # Repeated or missing headings are ambiguous. Require the entire action sequence to agree.
    return [row["action"].replace(before, after) for row in base["steps"]] == [
        row["action"] for row in edited["steps"]]


def project(candidate, row):
    if row is None or row["base_json"] == row["edited_json"]:
        return candidate
    source = editable(candidate.payload)
    base, edited = json.loads(row["base_json"]), json.loads(row["edited_json"])
    values, conflicts = _combine(source, base, edited)
    payload = dict(candidate.payload)
    for key in _FIELDS:
        if values[key] != source[key]:
            payload[key] = values[key]
    for group in _GROUPS:
        if values[group] == source[group]:
            continue
        items = candidate.payload.get(group) or []
        aligned = len(items) == len(values[group])
        if group == "steps":
            titles = [i["title"] for i in source[group]]
            aligned = (aligned and titles == [i["title"] for i in base[group]]
                       and (titles == [i["title"] for i in values[group]]
                            or (source[group] == base[group] and _same_steps_after_rename(base, edited)))
                       and not ("steps" in conflicts and (not all(titles) or len(set(titles)) < len(titles))))
        else:
            aligned = aligned and [i["name"] for i in values[group]] == [i["name"] for i in source[group]]
        if not aligned:
            # Stored evidence still belongs to the unedited version. Never relabel its rows.
            payload[group] = values[group]
            payload.pop("pending_item_ids", None)
        else:
            payload[group] = []
            for previous, item, value in zip(source[group], items, values[group]):
                changes = {k: v for k, v in value.items() if previous[k] != v}
                merged = {**item, **changes}
                if changes:
                    # A personal quantity/action must never inherit a quotation for another value.
                    for field in ("evidence", "confidence", "ai_state"):
                        merged.pop(field, None)
                payload[group].append(merged)
    if any(values[group] != source[group] for group in _GROUPS):
        # Positional source annotations remain accessible on the original, even after a re-order.
        for key in ("frame_notes", "transcript_notes", "pending_item_ids", "shopping_list"):
            payload.pop(key, None)
    payload["kitchen_edition"] = row["version"]
    if conflicts:
        payload["kitchen_conflicts"] = conflicts
    return replace(candidate, payload=payload, content_hash=_digest(payload))


def project_menu(connection, chosen, latest):
    if not chosen:
        return
    for row in connection.execute("""
            SELECT e.* FROM kitchen_editions e JOIN
            (SELECT recipe_id,max(version) AS version FROM kitchen_editions GROUP BY recipe_id) v
            USING(recipe_id,version) WHERE e.edited_json<>e.base_json"""):
        identity = row["recipe_id"]
        if identity in chosen:
            chosen[identity] = latest[identity] = project(chosen[identity], row)


class Edition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(min_length=64, max_length=64)
    action: Literal["save", "reset", "restore"] = "save"
    document: dict | None = None
    restore_version: int | None = Field(default=None, ge=1)


def _editor_state(connection, identity, candidate, latest):
    current = project(candidate, latest)
    version = latest["version"] if latest else 0
    history = [dict(row) for row in connection.execute(
        "SELECT version,saved_at FROM kitchen_editions WHERE recipe_id=? AND version<? ORDER BY version DESC LIMIT 20",
        (identity, version))]
    return dict(revision=_digest([identity, candidate.content_hash, version, _epoch(connection)]), version=version, history=history,
                document=editable(current.payload), source=editable(candidate.payload),
                conflicts=current.payload.get("kitchen_conflicts", []), active=current is not candidate)


def edition(ctx, identity, body=None):
    try:
        return _edition(ctx, identity, body)
    except FileLockTimeout as exc:
        raise HTTPException(409, "正在同步菜谱，请稍后再试，未覆盖你的修改") from exc


def _edition(ctx, identity, body):
    with locked_edition(ctx, identity, write=body is not None) as (connection, candidate, state):
        if body is None:
            return state
        if state["revision"] != body.revision:
            raise HTTPException(409, "菜谱已在其他设备更新，已保留本次修改，请重新核对")
        if body.action == "reset":
            document = state["source"]
        elif body.action == "restore":
            previous = connection.execute(
                "SELECT * FROM kitchen_editions WHERE recipe_id=? AND version=?", (identity, body.restore_version)
            ).fetchone()
            if not previous:
                raise HTTPException(404, "未找到该版本")
            document = editable(project(candidate, previous).payload)
        else:
            document = _validate(body.document or {}, state["document"])
        if document == state["document"] and not state["conflicts"] and body.action == "save":
            return state
        from .kitchen_questions import finish_practice_choices

        result = save_document(ctx.store, connection, identity, candidate, state, document)
        if body.action == "save" and not state["conflicts"]:
            finish_practice_choices(connection, ctx.folder(identity), identity, state["document"], result["document"])
        return result


@contextmanager
def locked_edition(ctx, identity, *, write):
    store = ctx.store
    folder = ctx.folder(identity)
    with store.index_lock(blocking=False):
        raw, _ = store._candidate_for_folder(folder)
        with (store._connect() if not write else store._write_connection()) as connection:
            if not write:
                connection.execute("BEGIN")
            candidate = sync_identity.resolve_candidate(sync_identity.owners(connection), raw)
            recipe = connection.execute("SELECT * FROM recipes WHERE id=? AND deleted_at IS NULL", (identity,)).fetchone()
            latest = _latest(connection, identity)
            if not recipe or candidate.recipe_id != identity:
                raise HTTPException(404, "此菜谱已移除或隐藏")
            if recipe["output_folder"] != str(folder) or recipe["content_hash"] != project(candidate, latest).content_hash:
                raise HTTPException(409, "来源刚刚更新，请等待菜单同步后重试")
            state = _editor_state(connection, identity, candidate, latest)
            yield connection, candidate, state


def save_document(store, connection, identity, candidate, state, document):
    from .sync_index import _recipe_card

    recipe = connection.execute("SELECT * FROM recipes WHERE id=?", (identity,)).fetchone()
    now = utc_now()
    connection.execute("INSERT INTO kitchen_editions VALUES(?,?,?,?,?)",
                       (identity, state["version"] + 1, now, _canonical_json(state["source"]), _canonical_json(document)))
    latest = _latest(connection, identity)
    final = project(candidate, latest)
    payload = final.payload
    revision = recipe["revision"]
    if recipe["published"]:
        revision = store._record_change(connection, "recipe", identity, "upsert",
                                        {**payload, "published": True, "recommended": bool(recipe["recommended"])})
    connection.execute("UPDATE recipes SET payload_json=?,content_hash=?,revision=?,updated_at=? WHERE id=?",
                       (_canonical_json(payload), final.content_hash, revision, now, identity))
    card = _recipe_card(identity, payload, candidate.review_state)
    catalog.update_card(connection, identity, recipe["output_folder"], False, _canonical_json(card), payload,
                        candidate.score, final.content_hash, catalog.has_search(connection))
    return _editor_state(connection, identity, candidate, latest)


def create_router(ctx):
    from .kitchen_questions import questions_router

    router = APIRouter()
    router.include_router(questions_router(ctx))

    @router.get("/kitchen/overview")
    def kitchen_overview():
        # Only small card rows are needed here. Avoid loading transcripts or enumerating job history.
        with ctx.store._connect() as connection:
            connection.execute("BEGIN")
            counts = dict(connection.execute(f"""
                SELECT count(*) AS visible,
                    count(*) FILTER (WHERE card.cooking_verdict='ready'
                                   AND json_extract(card.card_json,'$.kitchen_conflicts') IS NULL) AS ready,
                    count(*) FILTER (WHERE card.cooking_verdict='reference'
                                   AND json_extract(card.card_json,'$.kitchen_conflicts') IS NULL) AS reference,
                    count(*) FILTER (WHERE {catalog._RATING}>=4) AS favorites,
                    count(*) FILTER (WHERE pref.wanted=1) AS wanted,
                    count(*) FILTER (WHERE json_extract(card.card_json,'$.kitchen_edition') IS NOT NULL) AS edited,
                    count(*) FILTER (WHERE json_extract(card.card_json,'$.kitchen_conflicts') IS NOT NULL) AS conflicts
                FROM admin_recipe_cards AS card {catalog._PREFERENCE_JOIN} WHERE card.hidden=0
            """).fetchone())
            logs = [dict(row) for row in connection.execute("""
                SELECT p.recipe_id, p.cooked_on, substr(p.notes,1,128) AS notes,
                       json_extract(c.card_json,'$.title') AS title
                FROM practice_logs p JOIN admin_recipe_cards c ON c.id=p.recipe_id
                WHERE p.deleted_at IS NULL AND c.hidden=0 ORDER BY p.cooked_on DESC,p.created_at DESC LIMIT 3
            """)]
        return dict(counts=counts, recent=logs, free_bytes=shutil.disk_usage(ctx.root).free)

    @router.get("/recipes/{recipe_id}/final")
    def get_final(recipe_id: str):
        return edition(ctx, recipe_id)

    @router.put("/recipes/{recipe_id}/final")
    def save_final(recipe_id: str, body: Edition):
        return edition(ctx, recipe_id, body)

    @router.put("/recipes/{recipe_id}/preference")
    def save_preference(recipe_id: str, body: Preference):
        return write_preference(ctx.store, OWNER, recipe_id, body, published=False)

    return router


def owner_preferences(store):
    with store._connect() as connection:
        return {r["recipe_id"]: _preference(r) for r in connection.execute(
            "SELECT * FROM kitchen_preferences WHERE profile=?", (OWNER,))}


def admin_view(store, identity, original):
    with store._connect() as connection:
        old = original.get("taste_rating")
        pref = connection.execute("SELECT * FROM kitchen_preferences WHERE profile=? AND recipe_id=?",
                                  (OWNER, identity)).fetchone()
        result = {"preference": _preference(pref) if pref else dict(
            rating=old if type(old) is int and 1 <= old <= 5 else 0, wanted=False, version=0)}
        if _latest(connection, identity):
            row = connection.execute("SELECT payload_json FROM recipes WHERE id=? AND deleted_at IS NULL",
                                     (identity,)).fetchone()
            if row:
                payload = json.loads(row[0])
                if payload.get("kitchen_edition"):
                    result["final_recipe"] = payload
        return result
