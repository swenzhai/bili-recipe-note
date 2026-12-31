from __future__ import annotations

import json
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import parse_qs, urlparse
from .data_paths import recipes_dir
from .history import is_complete_output
from . import link_only
from .dish_recognition import PROMPT_VERSION as DISH_PROMPT_VERSION, validate_dish_plan
from .downloader import CreatorCrawlResult
from .output_layout import load_dish_plan
from .recipe_extractor import Recipe, TranscriptSegment
from .storage import atomic_write_json
from .video_sources import managed_source


LogCallback = Callable[[str], None]


@dataclass
class RecipeJobOptions:
    url: str
    cookies: str | None = None
    out: str = field(default_factory=lambda: str(recipes_dir()))
    no_screenshot: bool = False
    whisper_model: str = "small"
    language: str = "zh"
    keep_media: bool = False
    no_llm_summary: bool = False
    require_llm: bool = False
    require_screenshot: bool = False
    llm_provider: str = "opencode"
    openai_model: str = "gpt-5.5"
    local_llm_command: str | None = None
    codex_model: str | None = None
    codex_profile: str | None = None
    llm_cli_extra_instructions: str | None = None
    max_recipe_steps: int = 10
    max_step_images: int = 3
    enable_recipe_review: bool = False
    creator_name: str | None = None
    prepared_generation: dict | None = None


@dataclass
class RecipeJobResult:
    output_folder: Path
    note_path: Path
    recipe_path: Path
    transcript_path: Path
    final_note: str
    job_path: Path | None = None
    stage_errors: list[str] | None = None
    recipes: list[RecipeJobResult] = field(default_factory=list)


@dataclass
class RawJobResult:
    output_folder: Path
    source_path: Path
    transcript_path: Path
    job_path: Path
    stage_errors: list[str] | None = None


PipelineTarget = Literal["raw", "recipe"]


@dataclass
class BatchJobOptions:
    urls: list[str]
    cookies: str | None = None
    out: str = field(default_factory=lambda: str(recipes_dir()))
    no_screenshot: bool = False
    whisper_model: str = "small"
    language: str = "zh"
    keep_media: bool = False
    no_llm_summary: bool = False
    require_llm: bool = False
    require_screenshot: bool = False
    llm_provider: str = "opencode"
    openai_model: str = "gpt-5.5"
    local_llm_command: str | None = None
    codex_model: str | None = None
    codex_profile: str | None = None
    llm_cli_extra_instructions: str | None = None
    max_recipe_steps: int = 10
    max_step_images: int = 3
    enable_recipe_review: bool = False
    skip_existing: bool = True
    batch_id: str | None = None
    resume_mode: str = "new"
    target_stage: PipelineTarget = "recipe"
    creator_name: str | None = None
    source_database_path: str | None = None
    prepared_generations: dict[str, dict] | None = None


@dataclass
class BatchJobItemResult:
    url: str
    status: str
    output_folder: Path | None = None
    note_path: Path | None = None
    error: str | None = None


@dataclass
class BatchJobResult:
    items: list[BatchJobItemResult]


@dataclass
class CreatorArchiveResult:
    crawl: CreatorCrawlResult
    creator_dir: Path
    links_path: Path
    manifest_path: Path


class PipelineStageError(RuntimeError):
    def __init__(self, stage: str, message: str):
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.message = message


def _emit(log: LogCallback | None, message: str) -> None:
    if log:
        log(message)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _model_dump(model) -> dict:
    if hasattr(model, "model_dump"):
        return model.model_dump()
    return model.__dict__


def _model_validate_recipe(data: dict) -> Recipe:
    if hasattr(Recipe, "model_validate"):
        return Recipe.model_validate(data)
    return Recipe(**data)


def _model_validate_segment(data: dict) -> TranscriptSegment:
    if hasattr(TranscriptSegment, "model_validate"):
        return TranscriptSegment.model_validate(data)
    return TranscriptSegment(**data)


def _write_job(folder: Path, job: dict) -> Path:
    job_path = folder / "job.json"
    atomic_write_json(job_path, job)
    return job_path


def _load_recipe(recipe_path: Path) -> Recipe:
    return _model_validate_recipe(json.loads(recipe_path.read_text(encoding="utf-8")))


def _load_transcript(transcript_path: Path) -> list[TranscriptSegment]:
    raw = json.loads(transcript_path.read_text(encoding="utf-8"))
    return [_model_validate_segment(item) for item in raw]


def _usable_transcript(segments: list[TranscriptSegment]) -> list[TranscriptSegment]:
    return [segment for segment in segments if str(segment.text or "").strip()]


def _stable_video_identity(info: dict, source_url: str) -> tuple[str | int | None, str | int | None, str | int | None, str]:
    if managed_source(source_url):
        return None, None, None, ""
    bvid = info.get("bvid") or info.get("id")
    if not bvid:
        match = re.search(r"/(BV[0-9A-Za-z]+)(?:[/?#]|$)", source_url, flags=re.IGNORECASE)
        if match:
            bvid = match.group(1)

    cid = info.get("cid")
    if cid is None:
        cid = info.get("page_id")
    if cid is not None and str(cid).strip():
        return bvid, cid, cid, "cid"

    # Some yt-dlp metadata versions do not expose CID.  The Bilibili `p`
    # parameter still gives multipart videos a stable, non-colliding identity.
    candidate_urls = [info.get("webpage_url"), info.get("original_url"), source_url]
    for candidate in candidate_urls:
        if not isinstance(candidate, str):
            continue
        page = (parse_qs(urlparse(candidate).query).get("p") or [None])[0]
        if page is not None and str(page).strip():
            return bvid, None, page, "p"
    return bvid, None, None, "cid"


def _llm_extraction_enabled(options: RecipeJobOptions) -> bool:
    return not options.no_llm_summary and options.llm_provider.strip().lower() not in {"", "none", "off", "disabled"}


def _validate_generated_artifacts(
    transcript: list[TranscriptSegment],
    recipe: Recipe,
    final_note: str,
    transcript_path: Path,
    recipe_path: Path,
    note_path: Path,
) -> None:
    if not _usable_transcript(transcript):
        raise PipelineStageError("validate_output", "transcript contains no usable text")
    if not recipe.steps:
        raise PipelineStageError("validate_output", "recipe contains no cooking steps")
    if not final_note.strip():
        raise PipelineStageError("validate_output", "note is empty")
    for path in (transcript_path, recipe_path, note_path):
        if not path.is_file() or path.stat().st_size <= 0:
            raise PipelineStageError("validate_output", f"missing or empty artifact: {path.name}")


def _has_step_images(recipe: Recipe) -> bool:
    return any(bool(step.screenshot_path) for step in recipe.steps)


def _has_existing_step_images(folder: Path, recipe: Recipe) -> bool:
    for step in recipe.steps:
        raw_path = str(step.screenshot_path or "").strip()
        if not raw_path:
            continue
        relative = Path(raw_path.replace("\\", "/"))
        if relative.is_absolute():
            continue
        image_path = folder / relative
        try:
            image_path.resolve().relative_to(folder.resolve())
        except ValueError:
            continue
        if image_path.is_file() and image_path.stat().st_size > 0:
            return True
    return False


def _recipe_output_meets_requirements(folder: Path, options: RecipeJobOptions) -> bool:
    plan_path = folder / "dish-plan.json"
    if plan_path.exists():
        try:
            plan = load_dish_plan(folder)
            transcript = _load_transcript(folder / "transcript.json")
            metadata = _load_source_metadata(folder, options.url)
            validate_dish_plan(plan, transcript, metadata)
            if plan.get("input_fingerprint") != _dish_plan_fingerprint(transcript, metadata):
                return False
        except (OSError, ValueError, TypeError, KeyError):
            return False
        dishes = plan.get("dishes") or []
        if plan.get("status") != "identified":
            return False
        if len(dishes) > 1:
            return all(
                is_complete_output(folder / "dishes" / str(dish["dish_id"]))
                and _recipe_output_meets_requirements(folder / "dishes" / str(dish["dish_id"]), options)
                for dish in dishes
            )
    if not (options.require_llm or options.require_screenshot):
        return True
    job = _read_json_object(folder / "job.json")
    stage_errors = job.get("stage_errors") if isinstance(job.get("stage_errors"), list) else []
    if options.require_llm:
        if any(str(error).startswith("extract_recipe_llm:") for error in stage_errors):
            return False
        try:
            recipe = _load_recipe(folder / "recipe.json")
        except Exception:
            return False
        if recipe.extraction_method != "llm":
            return False
    else:
        try:
            recipe = _load_recipe(folder / "recipe.json")
        except Exception:
            return False
    if options.require_screenshot and not _has_existing_step_images(folder, recipe):
        return False
    return True


def _read_json_object(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _ensure_job_stages(job: dict) -> dict:
    stages = job.get("stages")
    if not isinstance(stages, dict):
        stages = {}
        job["stages"] = stages
    for name in ("raw", "recipe"):
        if not isinstance(stages.get(name), dict):
            stages[name] = {
                "status": "pending",
                "started_at": None,
                "finished_at": None,
                "error": None,
            }
    return stages


def _set_job_stage(job: dict, name: str, status: str, error: str | None = None) -> None:
    stage = _ensure_job_stages(job)[name]
    stage["status"] = status
    stage["error"] = error
    if status == "running":
        stage["started_at"] = _now()
        stage["finished_at"] = None
    elif status in {"done", "failed"}:
        stage["finished_at"] = _now()


def _load_source_metadata(folder: Path, fallback_url: str = "") -> dict:
    metadata = _read_json_object(folder / "source.json")
    if not metadata:
        job = _read_json_object(folder / "job.json")
        metadata = {
            key: job.get(key)
            for key in (
                "source_url", "platform", "video_id", "video_title", "uploader", "creator_name", "creator_uid", "bvid", "cid", "part_id", "part_label", "duration",
                "dish_id", "target_dish_title", "source_time_ranges", "source_segment_ranges", "dish_index", "dish_count", "transcript_source",
            )
        }
    if not metadata.get("source_url"):
        metadata["source_url"] = fallback_url
    return metadata


def _dish_plan_fingerprint(transcript: list[TranscriptSegment], metadata: dict) -> str:
    payload = {
        "prompt_version": DISH_PROMPT_VERSION,
        "source": {key: metadata.get(key) for key in ("source_url", "video_title", "description", "bvid", "cid", "part_id")},
        "transcript": [_model_dump(segment) for segment in transcript],
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _check_link_only(options: RecipeJobOptions) -> None:
    reason = link_only.reason_for(link_only.records(Path(options.out)), options.url)
    if reason:
        raise ValueError(f"仅保留链接，已跳过采集（{reason}）")


StageCallback = Callable[[str, str, Path | None, str | None], None]
