"""Independent review operations; never apply edits to generated recipes."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .admin_common import AdminContext
from .storage import FileLockTimeout, file_lock
from .review_policy import (change_kitchen_classification, complete_manual_ai_review, get_review_state, list_review_history,
                            review_content_fingerprint, set_ai_review_classification,
                            set_ai_review_item_decision, set_ai_review_visibility)


class ReviewDecision(BaseModel):
    action: Literal["classification", "visibility", "item", "complete"]
    content_fingerprint: str
    classification: Literal["recipe", "technique", "non_recipe", "uncertain"] | None = None
    visibility: Literal["visible", "hidden"] | None = None
    item_id: str = ""
    verdict: Literal["supported", "needs_review"] = "needs_review"
    comment: str = Field(default="", max_length=10000)
    evidence: list[dict] = Field(default_factory=list, max_length=100)


class RemoveCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    menu_revision: int = Field(gt=0)
    reason: Literal["回顾盘点", "广告推广", "烹饪技巧", "其他非菜谱"]


class RestoreCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    removed_at: str = Field(min_length=1, max_length=64)


def change_candidate(ctx: AdminContext, recipe_id: str, body: RemoveCandidate | RestoreCandidate):
    from .kitchen import locked_edition

    folder = ctx.folder(recipe_id)
    try:
        with file_lock(folder / "recipe.json"):
            if isinstance(body, RemoveCandidate):
                # Validate the displayed edition as well as the source, including an edit on another phone.
                with locked_edition(ctx, recipe_id, write=False) as (connection, candidate, _):
                    current = connection.execute(
                        "SELECT revision FROM recipes WHERE id=? AND published=1 AND deleted_at IS NULL", (recipe_id,)
                    ).fetchone()
                    if not current or current["revision"] != body.menu_revision or candidate.folder != folder:
                        raise HTTPException(409, "菜谱已变化，请刷新后重新选择")
                    record = change_kitchen_classification(folder, reason=body.reason)
            else:
                record = change_kitchen_classification(folder, removed_at=body.removed_at)
    except FileLockTimeout as exc:
        raise HTTPException(409, "菜谱正在同步，请稍后重试") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    warning = ctx.index_after_save(folder)
    return {"removed_at": record["classification_override_at"] if isinstance(body, RemoveCandidate) else None,
            "sync_warning": warning, "visibility": ctx.store.recipe_visibility_states([folder]).get(str(folder), {})}


def create_router(ctx: AdminContext) -> APIRouter:
    router = APIRouter()

    @router.get("/kitchen/removed")
    def removed():
        # Read the indexed decision and the last displayed title, even if hiding invalidates a reading.
        with ctx.store._connect() as connection:
            rows = connection.execute("""
                SELECT c.id, json_extract(r.payload_json, '$.title') AS title, c.creator AS creator_name,
                       json_extract(c.card_json, '$.kitchen_removal.reason') AS reason,
                       json_extract(c.card_json, '$.kitchen_removal.removed_at') AS removed_at
                FROM admin_recipe_cards c JOIN recipes r ON r.id=c.id AND r.output_folder=c.output_folder
                WHERE c.hidden=1 AND json_extract(c.card_json, '$.kitchen_removal') IS NOT NULL
                ORDER BY removed_at DESC, c.id
            """)
            return {"items": [dict(row) for row in rows]}

    @router.post("/recipes/{recipe_id}/remove")
    def remove_candidate(recipe_id: str, body: RemoveCandidate):
        return change_candidate(ctx, recipe_id, body)

    @router.post("/recipes/{recipe_id}/restore")
    def restore_candidate(recipe_id: str, body: RestoreCandidate):
        return change_candidate(ctx, recipe_id, body)

    @router.get("/recipes/{recipe_id}/review-history")
    def history(recipe_id: str):
        return {"items": list_review_history(ctx.folder(recipe_id))}

    @router.post("/recipes/{recipe_id}/review")
    def decision(recipe_id: str, body: ReviewDecision):
        folder = ctx.folder(recipe_id)
        with file_lock(folder / "recipe.json"):
            if not body.content_fingerprint or body.content_fingerprint != review_content_fingerprint(folder):
                raise HTTPException(409, "菜谱或来源内容已变化，请刷新后重新核对")
            if body.action == "classification":
                set_ai_review_classification(folder, body.classification, comment=body.comment)
            elif body.action == "visibility":
                set_ai_review_visibility(folder, body.visibility)
            elif body.action == "item":
                set_ai_review_item_decision(folder, body.item_id, body.verdict, comment=body.comment,
                                           evidence=body.evidence, expected_content_fingerprint=body.content_fingerprint)
            else:
                complete_manual_ai_review(folder, expected_content_fingerprint=body.content_fingerprint)
        warning = ctx.index_after_save(folder)
        return {"review": get_review_state(folder), "sync_warning": warning,
                "visibility": ctx.store.recipe_visibility_states([folder]).get(str(folder), {})}

    return router
