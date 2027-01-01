"""Owner-only choices about unresolved source items. Never write a review or claim human verification."""
from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import kitchen
from .review_policy import (
    evidence_matches, fingerprint_review_content, get_review_state, pending_item_ids, read_review_inputs,
)
from .sync_common import utc_now

_LABELS = {"ingredients": "食材", "seasonings": "调料", "steps": "步骤"}


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    item: str = Field(min_length=1, max_length=80)
    revision: str = Field(min_length=64, max_length=64)
    choice: Literal["adopt", "keep", "omit", "defer", "reopen"]


def _text(item):
    return " ".join(str(item.get(k) or "") for k in ("name", "amount", "stage", "title", "action", "heat", "duration")).strip()


def _match(group, item, original, current):
    # Raw item IDs never index the reading edition. Material names must be unique in both.
    anchor = "title" if group == "steps" else "name"
    name = item.get(anchor)
    if not name or (group == "steps" and re.search(r"\d", str(name))):
        return None
    if sum(isinstance(r, dict) and r.get(anchor) == name for r in original) != 1:
        return None
    matches = [i for i, row in enumerate(current) if row.get(anchor) == name]
    return matches[0] if len(matches) == 1 else None


def _questions(connection, row, folder):
    state = get_review_state(folder)
    ai = state["ai_review"]
    if not ai or not state["needs_confirmation"] or state["hidden"]:
        return
    inputs = read_review_inputs(folder)
    if state["content_fingerprint"] != fingerprint_review_content(inputs):
        raise ValueError("菜谱刚刚发生变化")
    original = inputs["recipe"]
    dish = json.loads(row["payload_json"])
    identity = row["id"]
    checks = {v["id"]: v for v in ai["item_checks"]}
    checks.update(state["item_decisions"])
    answers = {v["item"]: v for v in connection.execute(
        "SELECT * FROM kitchen_answers WHERE recipe_id=? ORDER BY sequence", (identity,))}
    classification = state["classification"] != "recipe"
    cited = [e for e in ai["evidence"] if evidence_matches(e, inputs["transcript"])]
    keys = pending_item_ids(state) or ["classification" if classification else "source"]
    for key in keys:
        label = "内容分类" if classification else "做法依据"
        reason = ai.get("reason") or ""
        original_text, final, evidence = "", "", ""
        timing, target = None, None
        may_adopt = may_omit = False
        if key in checks:
            group, number = key.split(":")
            item = original[group][int(number)]
            if not isinstance(item, dict):
                continue
            original_text = _text(item)
            label = f"{_LABELS[group]} · {item.get('name') or item.get('title') or int(number) + 1}"
            timing = item.get("source_time", item.get("start_time"))
            reason = checks[key].get("comment") or checks[key].get("reason") or reason
            current = dish.get(group) or []
            matched = _match(group, item, original[group], current)
            if matched is not None:
                target = [group, matched]
                now = current[matched]
                final = _text(now)
                if dish.get("reading_suggestion") and now.get("evidence"):
                    evidence = str(now["evidence"])
                if group != "steps" and now.get("amount") and not dish.get("kitchen_conflicts"):
                    may_omit = True
                    may_adopt = bool(evidence and final != original_text and not dish.get("kitchen_edition"))
        elif cited:
            evidence = cited[0]["text"]
            timing = cited[0].get("start")
        if not evidence and key in checks:
            # Clearly distinguish actual, literal ASR quotations from the model's explanation above.
            quote = item.get("evidence")
            if isinstance(quote, str) and len(quote.strip()) > 1:
                exact = next((part for part in inputs["transcript"] if quote in part["text"]), None)
                if exact:
                    evidence = exact["text"]
                    timing = exact.get("start", exact.get("start_time", timing))
        notes = [s for s in dish.get("uncertain_points") or [] if isinstance(s, str)][:3]
        context = kitchen._digest([identity, state["content_fingerprint"], key, state["classification"],
                                   checks.get(key), reason, original_text, notes])
        binding = context + ":" + kitchen._digest([final, evidence])
        previous = answers.get(key)
        choice = previous["choice"] if previous and previous["binding"] == binding else ""
        bucket = ("deferred" if choice == "defer" else "saved" if choice in ("keep", "adopt", "omit", "edited")
                  else "classification" if classification else "pending")
        version = kitchen._digest([binding, previous["sequence"] if previous else 0, row["content_hash"]])
        yield dict(recipe_id=identity, title=dish["title"], item=key, label=label, reason=reason,
                   original=original_text, final=final, evidence=evidence, start=timing,
                   source_url=dish.get("source_url"), notes=notes, target=target, bucket=bucket,
                   may_adopt=may_adopt, may_omit=may_omit, binding=binding, revision=version, choice=choice)


_QUERY = """SELECT r.id,r.payload_json,r.content_hash FROM admin_recipe_cards c JOIN recipes r ON c.id=r.id
            WHERE c.hidden=0 AND c.pending=1 AND r.deleted_at IS NULL AND c.review_focus IS NOT 'invalid'"""


def finish_practice_choices(connection, folder, identity, before, after):
    """A previously deferred, uniquely mapped item was just edited in the owner's recipe."""
    deferred = {v["item"]: v["binding"].split(":")[0] for v in connection.execute("""
        SELECT * FROM kitchen_answers a WHERE recipe_id=? AND choice='defer'
        AND sequence=(SELECT max(sequence) FROM kitchen_answers WHERE recipe_id=a.recipe_id AND item=a.item)
    """, (identity,))}
    if not deferred:
        return
    row = connection.execute(_QUERY + " AND r.id=?", (identity,)).fetchone()
    if not row:
        return
    for q in _questions(connection, row, folder):
        key = q["item"]
        if not q["target"] or q["binding"].split(":")[0] != deferred.get(key):
            continue
        group, index = q["target"]
        updated = after[group][index]
        original = _match(group, updated, after[group], before[group])
        if original is None:
            continue
        fields = ("action", "heat", "duration") if group == "steps" else ("amount",)
        if any(before[group][original][field] != updated[field] for field in fields):
            connection.execute("""
                INSERT INTO kitchen_answers(recipe_id,item,binding,choice,answered_at) VALUES (?,?,?,?,?)
            """, (identity, key, q["binding"], "edited", utc_now()))


def questions_router(ctx):
    router = APIRouter()

    @router.get("/kitchen/questions")
    def questions(bucket: Literal["pending", "classification", "deferred", "saved"] = "pending",
                  recipe_id: str = "", offset: int = 0):
        counts = dict(pending=0, classification=0, deferred=0, saved=0)
        skipped = 0
        first = None
        with ctx.store._connect() as connection:
            connection.execute("BEGIN")
            records = connection.execute(_QUERY + (" AND r.id=?" if recipe_id else "") + " ORDER BY c.title,c.id",
                                         (recipe_id,) if recipe_id else ())
            for row in records:
                try:
                    items = list(_questions(connection, row, ctx.folder(row["id"])))
                except (ValueError, KeyError, TypeError, IndexError, OSError, HTTPException):
                    skipped += 1
                    continue
                for item in items:
                    counts[item["bucket"]] += 1
                    if item["bucket"] == bucket and counts[bucket] == max(0, offset) + 1:
                        first = {k: v for k, v in item.items() if k not in ("binding", "target")}
        return {"counts": counts, "first": first, "skipped": skipped}

    @router.put("/recipes/{recipe_id}/choice")
    def answer(recipe_id: str, body: Answer):
        folder = ctx.folder(recipe_id)
        with kitchen.locked_edition(ctx, recipe_id, write=True) as (connection, candidate, editor):
            def current():
                row = connection.execute(_QUERY + " AND r.id=?", (recipe_id,)).fetchone()
                return row and next((q for q in _questions(connection, row, folder) if q["item"] == body.item), None)

            question = current()
            if not question or question["revision"] != body.revision:
                raise HTTPException(409, "这条内容有更新，请刷新后重新核对")
            action = body.choice
            if ((action == "adopt" and not question["may_adopt"]) or (action == "omit" and not question["may_omit"])
                    or (action == "reopen" and question["bucket"] not in ("saved", "deferred"))):
                raise HTTPException(422, "请根据当前依据选择处理方式")
            if action == "omit":
                group, index = question["target"]
                document = deepcopy(editor["document"])
                document[group][index]["amount"] = ""
                kitchen.save_document(ctx.store, connection, recipe_id, candidate, editor, document)
                question = current()
                if not question:
                    raise HTTPException(409, "依据发生变化，请重新核对")
            connection.execute("""
                INSERT INTO kitchen_answers(recipe_id,item,binding,choice,answered_at) VALUES (?,?,?,?,?)
            """, (recipe_id, body.item, question["binding"], action, utc_now()))
            return {"choice": action, "updated": action == "omit"}

    return router
