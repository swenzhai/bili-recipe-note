"""Library browsing, explicit editing and media for the React administrator."""
from __future__ import annotations

import base64
import hashlib
import io
import re
import uuid
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from .admin_common import AdminContext, inside, read_object, revision
from .ai_cooking_review import load_cooking_review
from . import book_evidence, catalog, selected_evidence
from .cover_policy import MANUALLY_APPROVED_COVER_STATUSES
from .dish_info import load_dish_info
from .frame_notes import display_frame_notes
from .transcript_notes import display_transcript_notes
from .file_cache import FileFingerprint, file_fingerprint, file_sha256, fingerprint_is_stable
from .frame_selection_service import load_frame_candidate
from .markdown_writer import render_markdown
from .obsidian_archive import archive_recipe_to_obsidian, recipe_archive_status
from .pipeline import (capture_recipe_cover_candidate, mark_recipe_cover_unavailable,
                       save_recipe_cover_content, suggest_recipe_cover_screenshots)
from .recipe_extractor import Recipe
from .quality import browsing_quality
from .reading_review import archive_image_path, load_reading, reading_document
from . import step_media
from .review_policy import get_review_state, pending_item_ids, review_content_fingerprint
from .ai_cover_review import load_cover_review
from .screenshot import crop_screenshot_box_content
from .storage import atomic_write_bytes, atomic_write_json, atomic_write_text, file_lock


class Publications(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=2000)
    published: bool


class EditRecipe(BaseModel):
    revision: str
    recipe: dict
    note: str | None = Field(default=None, max_length=2_000_000)
    regenerate_note: bool = False


class CoverRequest(BaseModel):
    revision: str
    source: str
    candidate_revision: str | None = None
    crop: dict[str, int] | None = None


class CaptureRequest(BaseModel):
    timestamp: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class UploadRequest(BaseModel):
    content: str = Field(max_length=16_000_000)


class ArchiveRequest(BaseModel):
    revision: str


COVER_DECIDED = MANUALLY_APPROVED_COVER_STATUSES | {"no_suitable", "unavailable"}


def media_url(recipe_id: str, kind: str, version: str = "") -> str:
    return f"/api/admin/v1/recipes/{quote(recipe_id, safe='')}/media/{kind}?v={quote(version, safe='')}"


def _reading_sources(folder: Path, recipe: dict, state: dict, recipe_id: str):
    """Only expose evidence from the current, validated reading and this recipe."""
    reading = load_reading(folder, state)
    if not reading:
        return
    saved = state['ai_review']['reading_suggestion']
    frames = {row['line']: row['sha256'] for row in saved.get('captions', [])}
    references = {}
    for section in ('ingredients', 'seasonings', 'steps'):
        for title, _, refs in reading[section]:
            for index in refs:
                references.setdefault(index, []).append(title)
    for index, line in enumerate(reading['lines']):
        path = None
        digest = line.get('image') or frames.get(index)
        if 'image' in line:
            path = step_media.image_path(folder, digest)
        elif 'local_page' in line:
            digest = line['local_page']
        elif 'archive_step' in line:
            digest = line['sha256']
            path = archive_image_path(folder, saved['sibling'], line['archive_step'])
        elif 'original_step' in line:
            digest = line['sha256']
            path = _image_path(folder, recipe['steps'][line['original_step']].get('screenshot_path'))
        elif 'original_cover' in line:
            digest = line['sha256']
            path = _image_path(folder, 'images/cover.jpg')
        elif 'selected_frame' in line:
            digest = line['sha256']
            path = selected_evidence.image_path(folder, line)
        elif 'playback_still' in line:
            digest = line['sha256']
        elif 'frame' in line:
            path = _image_path(folder, recipe['steps'][line['frame']].get('screenshot_path'))
        elif not saved.get('sibling') or index not in references:
            continue
        kind = 'page' if 'page' in line else 'frame' if path or 'playback_still' in line else 'archive'
        if kind == 'frame' and line.get('observation'):
            kind = 'observation'
        url = media_url(recipe_id, f'evidence-{digest}') if path else None
        if 'local_page' in line:
            url = media_url(recipe_id, f'page-{digest}')
        if 'playback_still' in line:
            url = media_url(recipe_id, f'playback-{digest}')
        yield {
            'kind': kind, 'text': line['text'], 'used_by': references.get(index, []),
            **({'archived': True} if 'archive_step' in line else {}),
            'start': line.get('start', line.get('start_time')), 'page': line.get('page'),
            'url': url, **({'sha256': digest} if digest else {}),
        }, digest, path


def _frame_revision(candidate: dict, content: bytes) -> str:
    digest = hashlib.sha256(content)
    digest.update(str(candidate.get("image_path", "")).encode())
    digest.update(str(candidate.get("run_id", "")).encode())
    return digest.hexdigest()


def _image_path(folder: Path, raw: str | None) -> Path | None:
    if not raw or "://" in str(raw):
        return None
    path = inside(folder / raw, folder)
    return path if path.is_file() else None


def _cover_path(folder: Path, recipe: dict) -> Path | None:
    from .cover_policy import has_manually_approved_cover, automatic_cover
    if not has_manually_approved_cover(recipe):
        candidate = automatic_cover(folder)
        if candidate:
            return Path(candidate['image_path'])
    if recipe.get("cover_image_status") in {"no_suitable", "unavailable"}:
        return None
    selected = _image_path(folder, recipe.get("cover_image_path"))
    if selected:
        return selected
    return next((path for step in reversed(recipe.get("steps", []))
                 if (path := _image_path(folder, step.get("screenshot_path")))), None)


def _thumbnail(path: Path) -> bytes:
    with Image.open(path) as source:
        source.thumbnail((640, 640), Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(source).convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=82)
        return buffer.getvalue()


@lru_cache(maxsize=256)
def _cached_thumbnail(path: Path, fingerprint: FileFingerprint) -> bytes:
    return _thumbnail(path)


def _summary(row: dict, root: Path) -> dict:
    recipe = row["payload"]
    folder = inside(Path(row["output_folder"]), root)
    state = row["review_state"] or get_review_state(folder)
    attention = row
    if state.get("ai_valid") and state["needs_confirmation"] and not row.get("review_focus"):
        # Legacy menus have no card index yet. Only load evidence for the requested page.
        reading = reading_document(folder, read_object(folder / "recipe.json", {}), state)
        attention = catalog.review_attention(state, reading)
    version = row["cover_version"]
    if row["cover_image_path"] and recipe.get("cover_image_status") not in {"no_suitable", "unavailable"}:
        try:
            cover = _image_path(folder, row["cover_image_path"])
            if cover:
                version = str(cover.stat().st_mtime_ns)
        except (HTTPException, OSError):
            pass
    return {key: row[key] for key in ("id", "title", "category", "creator_name", "published", "recommended", "hidden", "updated_at")} | {
        "preference": row.get("preference"),
        "kitchen_edition": row.get("kitchen_edition"),
        "kitchen_conflicts": row.get("kitchen_conflicts"),
        "cover_status": recipe.get("cover_image_status") or "unreviewed",
        "cover_verdict": row.get('cover_verdict'),
        "cooking_review": row.get('cooking_review') if not row['hidden'] else None,
        "cover_url": media_url(row["id"], "thumbnail", version) if version else None,
        "review_status": catalog.review_status(state), "ai_corrected_count": state.get("ai_corrected_count", 0),
        "review_focus": attention.get("review_focus"), "review_issues": attention.get("review_issues"),
        "tags": recipe.get("tags", []), "cuisine": recipe.get("cuisine", ""),
        'quality_score': row['quality_score'] if 'quality_score' in row else browsing_quality(folder).score,
    }


def _candidate_root(ctx: AdminContext, folder: Path) -> Path:
    key = hashlib.sha256(str(folder.relative_to(ctx.root)).encode()).hexdigest()[:24]
    return inside(ctx.root / ".admin" / "cover-candidates" / key, ctx.root)


def _save_candidate(ctx, recipe_id, content, *, timestamp=None, source_kind="video", label="视频候选", expected_fingerprint=None):
    folder = ctx.folder(recipe_id)
    fingerprint = review_content_fingerprint(folder)
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        raise HTTPException(409, "截图期间菜谱或来源已变化，请刷新后重新生成候选")
    root = _candidate_root(ctx, folder)
    token = uuid.uuid4().hex
    with Image.open(io.BytesIO(content)) as source:
        normalized = ImageOps.exif_transpose(source).convert("RGB")
        size = normalized.size
        buffer = io.BytesIO()
        normalized.save(buffer, format="JPEG", quality=95)
        content = buffer.getvalue()
    atomic_write_bytes(root / f"{token}.jpg", content, backup=False)
    record = {"id": token, "timestamp": timestamp, "source_kind": source_kind, "label": label,
              "dimensions": list(size), "revision": fingerprint}
    atomic_write_json(root / f"{token}.json", record, backup=False)
    return {**record, "url": media_url(recipe_id, f"candidate-{token}")}


def create_router(ctx: AdminContext) -> APIRouter:
    router = APIRouter()

    @router.get("/overview")
    def overview():
        indexed = catalog.overview(ctx.store)
        if indexed is not None:
            counts, recent = indexed
            return {"counts": counts, "recent": [_summary(row, ctx.store.out_dir) for row in recent],
                    "indexing": ctx.indexer.snapshot()}
        rows = ctx.store.list_management_cards()
        recent = sorted((row for row in rows if not row["hidden"]), key=lambda row: row["updated_at"], reverse=True)[:6]
        from .kitchen import owner_preferences
        preferences = owner_preferences(ctx.store)
        for row in recent:
            row["preference"] = preferences.get(row["id"], dict(rating=row.get("taste_rating") or 0, wanted=False, version=0))
        have_review_states = all(row["review_state"] for row in rows)
        return {"counts": {
            "total": len(rows), "published": sum(row["published"] and not row["hidden"] for row in rows),
            "hidden": sum(row["hidden"] for row in rows),
            "cover_pending": sum(not row["hidden"] and row["payload"].get("cover_image_status") not in COVER_DECIDED
                                 and row.get("cover_verdict") != "matched" for row in rows),
            "review_pending": sum(row["review_state"]["needs_confirmation"] for row in rows) if have_review_states else None,
            "review_corrected": (sum(bool(row["review_state"].get("ai_corrected_count")) for row in rows)
                                 if have_review_states else None),
        }, "recent": [_summary(row, ctx.store.out_dir) for row in recent], "indexing": ctx.indexer.snapshot()}

    @router.get("/recipes")
    def recipes(q: str = "", category: str = "", visibility: Literal["visible", "hidden", "all"] = "visible",
                published: Literal["all", "true", "false"] = "all", page: int = Query(1, ge=1),
                page_size: int = Query(24, ge=1, le=100),
                review_status: Literal['', 'pending', 'reviewed', 'corrected', 'confirmed', 'unconfirmed',
                                       'invalid', 'classification', 'missing', 'original', 'questions', 'reading',
                                       'cook_ready', 'cook_reference'] = "",
                cover_status: Literal['', 'pending', 'reviewed', 'flagged', 'confirmed', 'unconfirmed'] = "",
                quality: Literal['', 'high', 'medium', 'low'] = '',
                rating: Literal['', '0', '1', '2', '3', '4', '4+', '5'] = '', wanted: bool = False,
                sort: Literal['title', 'rating', 'updated'] = 'title',
                changes: Literal['', 'conflict', 'edited'] = ''):
        if len(q) > 512 or len(q.split()) > 32:
            raise HTTPException(422, '请将搜索内容限制在 512 字、32 项以内')
        indexed = catalog.browse(ctx.store, q, category, visibility, published, page, page_size,
                                 review_status, cover_status, quality, rating, sort, wanted, changes)
        if indexed is not None:
            rows, total, categories = indexed
            return {"items": [_summary(row, ctx.store.out_dir) for row in rows], "total": total, "page": page,
                    "page_size": page_size, "categories": categories, "indexing": ctx.indexer.snapshot()}
        rows = ctx.store.list_management_cards()
        categories = sorted({row["category"] for row in rows if row["category"]})
        terms = catalog.menu_search_name(q.casefold()).split()
        rows = [row for row in rows if (visibility == "all" or row["hidden"] == (visibility == "hidden"))
                and (not category or row["category"] == category)
                and (published == "all" or row["published"] == (published == "true"))
                and (not cover_status or (row["payload"].get("cover_image_status") in COVER_DECIDED) == (cover_status == "confirmed"))
                and (cover_status != "pending" or row.get("cover_verdict") != "matched")
                and (cover_status != "reviewed" or row.get("cover_verdict") == "matched")
                and (cover_status != "flagged" or row.get("cover_verdict") == "needs_review")
                and all(term in catalog.menu_search_name(" ".join([row["title"], row["creator_name"], row["category"],
                    str(row["payload"].get("tags", [])), row["ingredients"]]).casefold()) for term in terms)]
        if review_status:
            for row in rows:
                if row["review_state"] is None:
                    row["review_state"] = get_review_state(inside(Path(row["output_folder"]), ctx.store.out_dir))
            if review_status in catalog.COOKING_STATUS:
                for row in rows:
                    if 'cooking_review' not in row and not row['hidden']:
                        row['cooking_review'] = load_cooking_review(inside(Path(row['output_folder']), ctx.store.out_dir))
                rows = [row for row in rows if not row['hidden']
                        and not row.get('kitchen_conflicts')
                        and (row.get('cooking_review') or {}).get('verdict') == catalog.COOKING_STATUS[review_status]]
            elif review_status in catalog.REVIEW_FOCUS:
                for row in rows:
                    if row['review_state']['needs_confirmation'] and not row.get('review_focus'):
                        folder = inside(Path(row['output_folder']), ctx.store.out_dir)
                        state = get_review_state(folder)
                        reading = reading_document(folder, read_object(folder / 'recipe.json'), state)
                        row['review_state'] = state
                        row.update(catalog.review_attention(state, reading))
                rows = [row for row in rows if row.get('review_focus') == review_status]
            elif review_status == "pending":
                rows = [row for row in rows if row["review_state"]["needs_confirmation"]]
            elif review_status == "corrected":
                rows = [row for row in rows if row["review_state"].get("ai_corrected_count")]
            elif review_status == "reviewed":
                rows = [row for row in rows if catalog.review_status(row["review_state"]) == "reviewed"]
            else:
                rows = [row for row in rows if row["review_state"]["manual_completed"] == (review_status == "confirmed")]
        if quality:
            lower, upper = {'low': (0, 64), 'medium': (65, 84), 'high': (85, 100)}[quality]
            rows = [dict(row, quality_score=score) for row in rows
                    if lower <= (score := browsing_quality(inside(Path(row['output_folder']), ctx.store.out_dir)).score) <= upper]
        from .kitchen import owner_preferences
        preferences = owner_preferences(ctx.store)
        for row in rows:
            row["preference"] = preferences.get(row["id"], dict(rating=row.get("taste_rating") or 0, wanted=False, version=0))
        if changes:
            field = "kitchen_conflicts" if changes == "conflict" else "kitchen_edition"
            rows = [row for row in rows if row.get(field)]
        if wanted:
            rows = [row for row in rows if row["preference"]["wanted"]]
        if rating:
            rows = [row for row in rows if (row["preference"]["rating"] >= 4 if rating == "4+"
                                             else row["preference"]["rating"] == int(rating))]
        rows.sort(key=lambda row: (row["title"], row["id"]))
        if sort == "rating":
            rows.sort(key=lambda row: row["preference"]["rating"], reverse=True)
        if sort == "updated":
            rows.sort(key=lambda row: row["updated_at"], reverse=True)
        start = (page - 1) * page_size
        return {"items": [_summary(row, ctx.store.out_dir) for row in rows[start:start + page_size]], "total": len(rows),
                "page": page, "page_size": page_size, "categories": categories, "indexing": ctx.indexer.snapshot()}

    @router.post("/recipes/publication")
    def publication(body: Publications):
        rows = {row["id"]: row for row in ctx.rows()}
        for recipe_id in body.ids:
            row = rows.get(recipe_id)
            if row is None:
                raise HTTPException(404, "菜谱不存在或尚未完成索引")
            if body.published and row["hidden"]:
                raise HTTPException(409, "请先在审核工作台恢复内容展示，再上架菜单")
        count = ctx.store.set_recipe_publications({recipe_id: body.published for recipe_id in body.ids})
        return {"updated": count}

    @router.get("/recipes/{recipe_id}")
    def detail(recipe_id: str):
        folder = ctx.folder(recipe_id)
        version = revision(folder)
        recipe = read_object(folder / "recipe.json")
        state = get_review_state(folder)
        policy = ctx.store.recipe_visibility_states([folder]).get(str(folder), {})
        candidate = load_frame_candidate(ctx.root, folder, include_stale=True)
        if candidate:
            candidate = {key: candidate.get(key) for key in ("status", "timestamp", "reason", "dimensions", "run_id", "fingerprint", "source_type", "synthetic", "label", "page_number")}
            if candidate["status"] in {"ok", "needs_review"}:
                image = load_frame_candidate(ctx.root, folder)
                candidate["url"] = media_url(recipe_id, "ai", str(image.get("run_id", "")))
                image_path = inside(Path(image["image_path"]), ctx.root / ".frame-selection")
                candidate["candidate_revision"] = _frame_revision(image, image_path.read_bytes())
        note_path = inside(folder / "note.md", folder)
        reading = reading_document(folder, recipe, state)
        state['cover_review'] = load_cover_review(folder, state)
        supplements = step_media.display_image_groups(folder, reading or recipe, state)
        result = {"id": recipe_id, "recipe": recipe, "revision": version, "review": state,
                "practices": [{key: p[key] for key in ("id", "cooked_on", "notes", "rating")}
                              for p in ctx.store.list_practice_logs(recipe_id=recipe_id)[:3]],
                'reading_recipe': reading,
                'cooking_review': None if policy.get('hidden') else load_cooking_review(folder, state),
                'pending_item_ids': pending_item_ids(state),
                'frame_notes': [] if reading else display_frame_notes(folder, state),
                'transcript_notes': [] if reading else display_transcript_notes(folder, state),
                'reading_sources': [item for item, _, _ in _reading_sources(folder, recipe, state, recipe_id)] if reading else [],
                'supplemental_images': [
                    {'index': index, 'url': media_url(recipe_id, f"supplement-{index}" + (f"-{pos}" if pos else ""),
                                                       frame['sha256']),
                     'sha256': frame['sha256'], 'page': frame.get('page')}
                    for index, group in supplements.items() for pos, frame in enumerate(group)
                ],
                'quality': asdict(browsing_quality(folder)),
                "visibility": policy, "note": note_path.read_text(encoding="utf-8") if note_path.is_file() else "",
                "source": read_object(inside(folder / "source.json", folder), {}),
                "transcript": read_object(inside(folder / "transcript.json", folder), []),
                "cover_url": media_url(recipe_id, "cover", version) if _cover_path(folder, recipe) else None,
                "step_images": [{"index": i, "url": media_url(recipe_id, f"step-{i}", version),
                                 "sha256": file_sha256(path)}
                                for i, step in enumerate(recipe.get("steps", []))
                                if (path := _image_path(folder, step.get("screenshot_path")))],
                "frame_candidate": candidate, "dish_info": load_dish_info(folder, for_display=True),
                "original_dish_info": load_dish_info(folder, original=True) if reading else None,
                "archive_status": recipe_archive_status(folder)}
        from .kitchen import admin_view
        result.update(admin_view(ctx.store, recipe_id, recipe))
        ctx.check_revision(folder, version)
        return result

    @router.get("/recipes/{recipe_id}/media/{kind}")
    def media(recipe_id: str, kind: str):
        folder = ctx.folder(recipe_id)
        recipe = read_object(folder / "recipe.json")
        path = None
        headers = {"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"}
        if kind in {"cover", "thumbnail"}:
            path = _cover_path(folder, recipe)
        elif kind.startswith("step-") and kind[5:].isdigit():
            index = int(kind[5:])
            steps = recipe.get("steps", [])
            if index < len(steps):
                path = _image_path(folder, steps[index].get("screenshot_path"))
        elif match := re.fullmatch(r'supplement-([0-9]{1,6})(?:-([1-3]))?', kind):
            state = get_review_state(folder)
            document = reading_document(folder, recipe, state) or recipe
            frames = step_media.display_image_groups(folder, document, state).get(int(match[1]), [])
            pos = int(match[2] or 0)
            if pos < len(frames):
                path = step_media.image_path(folder, frames[pos]['sha256'])
        elif kind.startswith('evidence-') and len(kind) == 73:
            state = get_review_state(folder)
            path = next((path for _, digest, path in _reading_sources(folder, recipe, state, recipe_id)
                         if path and digest == kind[9:]), None)
        elif match := re.fullmatch(r'playback-([a-f0-9]{64})', kind):
            from .playback_stills import image_bytes

            state = get_review_state(folder)
            if load_reading(folder, state):
                for frame in state['ai_review']['reading_suggestion'].get('source_captions', []):
                    if 'playback_still' in frame and frame.get('sha256') == match[1]:
                        return Response(image_bytes(frame), media_type="image/jpeg", headers=headers)
        elif match := re.fullmatch(r'page-([a-f0-9]{64})', kind):
            state = get_review_state(folder)
            if load_reading(folder, state):
                frames = state['ai_review']['reading_suggestion'].get('source_captions', [])
                frame = next((f for f in frames if f.get('local_page') == match[1]), None)
                if frame:
                    try:
                        content = book_evidence.render(folder, frame)
                    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                        raise HTTPException(404, "原书摘录已失效") from exc
                    return Response(content, media_type="image/jpeg", headers=headers)
        elif kind == "ai":
            candidate = load_frame_candidate(ctx.root, folder)
            if candidate and candidate["status"] in {"ok", "needs_review"}:
                path = inside(Path(candidate["image_path"]), ctx.root / ".frame-selection")
        elif kind.startswith("candidate-") and len(kind) == 42 and all(ch in "0123456789abcdef" for ch in kind[10:]):
            path = _candidate_root(ctx, folder) / f"{kind[10:]}.jpg"
        if path is None or not path.is_file():
            raise HTTPException(404, "图片不存在或候选已失效")
        path = inside(path, ctx.root)
        if kind == "thumbnail":
            stamp = file_fingerprint(path)
            try:
                content = _cached_thumbnail(path, stamp) if stamp and fingerprint_is_stable(stamp) else _thumbnail(path)
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise HTTPException(404, "封面暂不可用") from exc
            return Response(content, media_type="image/jpeg", headers=headers)
        return FileResponse(path, headers=headers)

    @router.put("/recipes/{recipe_id}")
    def edit(recipe_id: str, body: EditRecipe):
        folder = ctx.folder(recipe_id)
        allowed = {"title", "category", "cuisine", "tags", "servings", "total_time", "difficulty", "ingredients",
                   "seasonings", "steps", "tools", "prep_items", "summary_tips", "uncertain_points",
                   "taste_rating", "difficulty_rating", "time_rating"}
        unknown = set(body.recipe) - allowed
        if unknown:
            raise HTTPException(422, "不支持编辑的字段：" + "、".join(sorted(unknown)))
        with file_lock(folder / "recipe.json"):
            ctx.check_revision(folder, body.revision)
            merged = {**read_object(folder / "recipe.json"), **body.recipe}
            model = Recipe.model_validate(merged)
            if not model.title.strip():
                raise HTTPException(422, "菜名不能为空")
            atomic_write_json(folder / "recipe.json", merged)
            if body.regenerate_note or body.note is not None:
                atomic_write_text(inside(folder / "note.md", folder), render_markdown(model) if body.regenerate_note else body.note)
        warning = ctx.index_after_save(folder)
        return {**detail(recipe_id), "sync_warning": warning}

    @router.post("/recipes/{recipe_id}/archive")
    def archive(recipe_id: str, body: ArchiveRequest):
        folder = ctx.folder(recipe_id)
        with file_lock(folder / "recipe.json"):
            ctx.check_revision(folder, body.revision)
            result = archive_recipe_to_obsidian(folder, ctx.config().obsidian_vault_dir)
        return {"result": {key: str(value) for key, value in asdict(result).items()}}

    @router.get("/recipes/{recipe_id}/cover-candidates")
    def candidates(recipe_id: str):
        folder = ctx.folder(recipe_id)
        fingerprint = review_content_fingerprint(folder)
        items = []
        for path in sorted(_candidate_root(ctx, folder).glob("*.json"), reverse=True):
            record = read_object(inside(path, ctx.root), {})
            if record.get("revision") == fingerprint:
                items.append({**record, "url": media_url(recipe_id, "candidate-" + path.stem)})
        return {"items": items}

    @router.post("/recipes/{recipe_id}/cover-candidates")
    def capture(recipe_id: str, body: CaptureRequest):
        folder = ctx.folder(recipe_id)
        fingerprint = review_content_fingerprint(folder)
        config = ctx.config()
        if body.timestamp is None:
            found = suggest_recipe_cover_screenshots(folder, cookies=config.cookies, keep_video=config.keep_media)
        else:
            found = [capture_recipe_cover_candidate(folder, body.timestamp, cookies=config.cookies, keep_video=config.keep_media)]
        return {"items": [_save_candidate(ctx, recipe_id, item.content, timestamp=item.timestamp,
                                           expected_fingerprint=fingerprint) for item in found]}

    @router.post("/recipes/{recipe_id}/cover-upload")
    def upload(recipe_id: str, body: UploadRequest):
        try:
            content = base64.b64decode(body.content, validate=True)
            with Image.open(io.BytesIO(content)) as source:
                source.verify()
        except Exception as exc:
            raise HTTPException(422, "请上传有效的 PNG/JPEG/WebP 图片") from exc
        return _save_candidate(ctx, recipe_id, content, source_kind="upload", label="上传照片")

    @router.post("/recipes/{recipe_id}/cover")
    def save_cover(recipe_id: str, body: CoverRequest):
        folder = ctx.folder(recipe_id)
        with file_lock(folder / "recipe.json"):
            ctx.check_revision(folder, body.revision)
            if body.source == "unavailable":
                mark_recipe_cover_unavailable(folder)
            else:
                recipe = read_object(folder / "recipe.json")
                timestamp = None
                step_index = None
                source_kind, label = "video", "人工确认的菜品特写"
                if body.source == "ai":
                    candidate = load_frame_candidate(ctx.root, folder)
                    if not candidate or candidate["status"] not in {"ok", "needs_review"}:
                        raise HTTPException(409, "AI 候选已失效，请重新选图")
                    content = inside(Path(candidate["image_path"]), ctx.root / ".frame-selection").read_bytes()
                    if _frame_revision(candidate, content) != body.candidate_revision:
                        raise HTTPException(409, "AI 候选已更新，请刷新后重新裁剪")
                    timestamp, label = candidate.get("timestamp"), "AI 候选，经人工裁剪确认"
                    if candidate.get("source_type") == "generated":
                        label = "AI 生成示意图（非实拍），经人工裁剪确认"
                        source_kind = "ai_generated"
                elif body.source.startswith("candidate-"):
                    token = body.source[10:]
                    if len(token) != 32 or not all(ch in "0123456789abcdef" for ch in token):
                        raise HTTPException(422, "候选标识无效")
                    root = _candidate_root(ctx, folder)
                    record = read_object(inside(root / f"{token}.json", root), {})
                    if record.get("revision") != review_content_fingerprint(folder):
                        raise HTTPException(409, "菜谱或来源已变化，请重新生成候选")
                    content = inside(root / f"{token}.jpg", root).read_bytes()
                    timestamp, source_kind, label = record.get("timestamp"), record["source_kind"], record["label"]
                elif body.source.startswith("step-") and body.source[5:].isdigit():
                    step_index = int(body.source[5:])
                    steps = recipe.get("steps", [])
                    if step_index >= len(steps):
                        raise HTTPException(422, "步骤不存在")
                    path = _image_path(folder, steps[step_index].get("screenshot_path"))
                    if path is None:
                        raise HTTPException(404, "步骤图片不存在")
                    content, timestamp = path.read_bytes(), steps[step_index].get("screenshot_time")
                    source_kind, label = "step", f"第 {step_index + 1} 步"
                elif body.source == "cover":
                    path = _cover_path(folder, recipe)
                    if path is None:
                        raise HTTPException(404, "封面不存在")
                    content, timestamp = path.read_bytes(), recipe.get("cover_image_time")
                    from .cover_policy import has_manually_approved_cover, automatic_cover
                    chosen = automatic_cover(folder, ctx.root) if not has_manually_approved_cover(recipe) else None
                    if chosen and chosen.get("source_type") == "generated":
                        source_kind, label, timestamp = "ai_generated", "AI 生成示意图（非实拍），经人工裁剪确认", None
                    elif recipe.get("cover_source_kind") == "ai_generated":
                        source_kind, label = "ai_generated", "AI 生成示意图（非实拍），经人工裁剪确认"
                else:
                    raise HTTPException(422, "封面来源无效")
                with Image.open(io.BytesIO(content)) as image:
                    width, height = ImageOps.exif_transpose(image).size
                crop = body.crop or {"left": 0, "top": 0, "width": width, "height": height}
                if set(crop) != {"left", "top", "width", "height"} or crop["left"] < 0 or crop["top"] < 0 or min(crop["width"], crop["height"]) < 1 or crop["left"] + crop["width"] > width or crop["top"] + crop["height"] > height:
                    raise HTTPException(422, "裁剪范围超出图片")
                content = crop_screenshot_box_content(content, crop)
                save_recipe_cover_content(folder, content, timestamp=timestamp, status="manual_crop",
                                          source_kind=source_kind, source_label=label, source_url=None if source_kind == "ai_generated" else recipe.get("source_url"),
                                          source_step_index=step_index, original_size={"width": width, "height": height}, crop_box=crop)
        warning = ctx.index_after_save(folder)
        return {**detail(recipe_id), "sync_warning": warning}

    return router
