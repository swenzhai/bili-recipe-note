from __future__ import annotations

from .output_layout import iter_output_folders, iter_dish_output_folders, load_dish_plan, source_output_folder
from .data_paths import resolve_stored_path

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .quality import analyze_recipe_quality, load_quality_report
from .obsidian_archive import recipe_archive_status
from .recipe_extractor import Recipe, normalize_recipe_taxonomy
from .review_policy import load_ai_review
from .file_cache import read_json_cached, read_text_cached


@dataclass
class HistoryItem:
    output_folder: Path
    title: str
    source_url: str
    video_title: str | None
    uploader: str | None
    note_path: Path | None
    recipe_path: Path | None
    transcript_path: Path | None
    job_path: Path | None
    status: str
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    quality_score: int | None = None
    quality_summary: str | None = None
    workflow_status: str = "draft"
    archive_note_path: Path | None = None
    archived_at: str | None = None
    category: str = "未分类"
    cuisine: str = "未分类"
    tags: list[str] | None = None
    taste_rating: int | None = None
    difficulty_rating: int | None = None
    time_rating: int | None = None
    dish_id: str | None = None
    dish_count: int = 0
    completed_dish_count: int = 0
    dishes: list[dict[str, Any]] | None = None
    source_output_folder: Path | None = None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = read_json_cached(path)
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _has_nonempty_text(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0 and bool(read_text_cached(path).strip())
    except OSError:
        return False


def _has_usable_transcript(path: Path) -> bool:
    try:
        raw = read_json_cached(path)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    return isinstance(raw, list) and any(
        isinstance(segment, dict) and bool(str(segment.get("text") or "").strip()) for segment in raw
    )


def _has_usable_recipe(path: Path) -> bool:
    raw = _read_json(path)
    if not raw:
        return False
    try:
        recipe = Recipe.model_validate(raw) if hasattr(Recipe, "model_validate") else Recipe(**raw)
    except Exception:
        return False
    return bool(recipe.steps)


def is_complete_output(folder: str | Path) -> bool:
    """Return whether a folder is safe to treat as a completed batch item."""
    output_folder = Path(folder)
    if output_folder.is_symlink() or (output_folder.parent.name == "dishes" and output_folder.parent.is_symlink()):
        return False
    job = _read_json(output_folder / "job.json")
    try:
        plan = load_dish_plan(output_folder)
    except (OSError, ValueError, UnicodeError):
        return False
    if len((plan or {}).get("dishes", [])) > 1 or (output_folder / "dishes").is_dir():
        # A finished child never establishes that the whole source is complete.
        dishes = (plan or {}).get("dishes") or []
        return bool(job.get("status") == "done" and (plan or {}).get("status") == "identified" and dishes
                    and _has_usable_transcript(output_folder / "transcript.json")
                    and all(dish.get("status") == "done"
                            and _read_json(output_folder / "dishes" / dish["dish_id"] / "recipe.json").get("dish_id") == dish["dish_id"]
                            and is_complete_output(output_folder / "dishes" / dish["dish_id"])
                            for dish in dishes))
    return bool(
        job.get("status") == "done"
        and _has_usable_recipe(output_folder / "recipe.json")
        and _has_nonempty_text(output_folder / "note.md")
        and _has_usable_transcript(output_folder / "transcript.json")
    )


def is_raw_output(folder: str | Path) -> bool:
    """Return whether metadata and a usable transcript are available for recipe generation."""
    output_folder = Path(folder)
    job = _read_json(output_folder / "job.json")
    stages = job.get("stages") if isinstance(job.get("stages"), dict) else {}
    raw_stage = stages.get("raw") if isinstance(stages.get("raw"), dict) else {}
    status_ok = raw_stage.get("status") == "done" or job.get("status") in {"raw_ready", "done"}
    metadata_ok = bool(_read_json(output_folder / "source.json") or job.get("source_url"))
    return bool(status_ok and metadata_ok and _has_usable_transcript(output_folder / "transcript.json"))


def completed_recipe_folders(folder: str | Path) -> list[Path]:
    """Return completed individual dishes, including a partial video's good work."""
    output = Path(folder)
    children = list(iter_dish_output_folders(output))
    candidates = children if (output / "dishes").is_dir() else [output]
    return [candidate for candidate in candidates if is_complete_output(candidate)]


def scan_history(out_dir: str | Path, *, source_filter: str | None = None) -> list[HistoryItem]:
    """Read library metadata without repairing or rewriting any source report."""
    root = Path(out_dir)
    if not root.exists():
        return []

    # A different worker can finish a dish and rename its placeholder while
    # os.walk is descending, or before the mtime sort. Rediscover the final
    # path instead of treating the missing name as an empty library.
    for attempt in range(3):
        try:
            folders = sorted(iter_output_folders(root), key=lambda p: p.stat().st_mtime, reverse=True)
            break
        except FileNotFoundError:
            if attempt == 2:
                raise

    items: list[HistoryItem] = []
    for folder in folders:
        recipe_path = folder / "recipe.json"
        note_path = folder / "note.md"
        transcript_path = folder / "transcript.json"
        job_path = folder / "job.json"
        recipe = _read_json(recipe_path) if recipe_path.exists() else {}
        job = _read_json(job_path) if job_path.exists() else {}
        source = _read_json(folder / "source.json")
        source_url = str(recipe.get("source_url") or job.get("source_url") or source.get("source_url") or "")
        if source_filter is not None and source_url.strip() != source_filter:
            continue
        ai_review = load_ai_review(folder) if recipe else None
        tags = list(dict.fromkeys(
            tag.strip()
            for tag in [
                *(recipe.get("tags") if isinstance(recipe.get("tags"), list) else []),
                *((ai_review or {}).get("tags") or []),
            ]
            if isinstance(tag, str) and tag.strip()
        ))
        normalized_recipe: Recipe | None = None
        if recipe:
            try:
                normalized_recipe = Recipe.model_validate(recipe) if hasattr(Recipe, "model_validate") else Recipe(**recipe)
                normalized_recipe = normalize_recipe_taxonomy(normalized_recipe)
            except Exception:
                normalized_recipe = None
        try:
            plan = load_dish_plan(folder)
        except (OSError, ValueError, UnicodeError):
            plan = None
        children = (plan or {}).get("dishes") or []
        if len(children) <= 1 and not (folder / "dishes").is_dir():
            children = []
        child_states = [{**dish, "output_folder": str(folder / "dishes" / dish["dish_id"]),
                         "complete": is_complete_output(folder / "dishes" / dish["dish_id"])}
                        for dish in children]
        archive = _read_json(folder / "archive.json")
        workflow_status = recipe_archive_status(folder)
        quality = load_quality_report(folder)
        if not quality and (recipe_path.exists() or note_path.exists()):
            quality = analyze_recipe_quality(folder)

        if not recipe and not note_path.exists() and not transcript_path.exists() and not job:
            continue

        title = str(recipe.get("title") or job.get("title") or source.get("video_title") or folder.name)
        status = str(job.get("status") or ("legacy" if note_path.exists() else "unknown"))
        if status == "done" and not is_complete_output(folder):
            status = "incomplete"
        items.append(
            HistoryItem(
                output_folder=folder,
                title=title,
                source_url=source_url,
                video_title=recipe.get("video_title") or job.get("video_title"),
                uploader=recipe.get("uploader") or job.get("uploader"),
                note_path=note_path if note_path.exists() else None,
                recipe_path=recipe_path if recipe_path.exists() else None,
                transcript_path=transcript_path if transcript_path.exists() else None,
                job_path=job_path if job_path.exists() else None,
                status=status,
                started_at=job.get("started_at"),
                finished_at=job.get("finished_at"),
                error=job.get("error"),
                quality_score=quality.score if quality else None,
                quality_summary=quality.summary if quality else None,
                workflow_status=workflow_status,
                archive_note_path=resolve_stored_path(str(archive["note_path"])) if archive.get("note_path") else None,
                archived_at=str(archive.get("archived_at")) if archive.get("archived_at") else None,
                category=str(recipe.get("category") or "未分类"),
                cuisine=str(recipe.get("cuisine") or "未分类"),
                tags=tags,
                taste_rating=normalized_recipe.taste_rating if normalized_recipe else None,
                difficulty_rating=normalized_recipe.difficulty_rating if normalized_recipe else None,
                time_rating=normalized_recipe.time_rating if normalized_recipe else None,
                dish_id=recipe.get("dish_id") or source.get("dish_id") or job.get("dish_id"),
                dish_count=len(children),
                completed_dish_count=sum(bool(dish["complete"]) and dish.get("status") == "done" for dish in child_states),
                dishes=child_states or None,
                source_output_folder=source_output_folder(folder),
            )
        )
    return items


def find_history_by_url(out_dir: str | Path, url: str) -> HistoryItem | None:
    target = url.strip()
    if not target:
        return None
    for item in scan_history(out_dir, source_filter=target):
        if (source_output_folder(item.output_folder) == item.output_folder and item.source_url.strip() == target
                and item.status == "done" and is_complete_output(item.output_folder)):
            return item
    return None


def find_history_record_by_url(out_dir: str | Path, url: str) -> HistoryItem | None:
    """Find any usable record for a URL, including raw-only outputs."""
    target = url.strip()
    if not target:
        return None
    for item in scan_history(out_dir, source_filter=target):
        if source_output_folder(item.output_folder) == item.output_folder and item.source_url.strip() == target and (
            is_complete_output(item.output_folder) or is_raw_output(item.output_folder)
        ):
            return item
    return None
