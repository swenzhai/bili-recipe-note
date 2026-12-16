from __future__ import annotations

import json
import hashlib
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import parse_qs, urlparse

from .batch_queue import create_batch_state, load_batch_state, save_batch_state, selectable_items
from .creator_paths import creator_directory, creator_uid
from .data_paths import creators_dir, data_root, ensure_data_layout, recipes_dir
from .history import find_history_by_url, find_history_record_by_url, is_raw_output, is_complete_output
from . import link_only
from .dish_recognition import PROMPT_VERSION as DISH_PROMPT_VERSION, identify_dishes, transcript_for_dish, dish_source_ranges, validate_dish_plan
from .downloader import (
    CreatorCrawlResult,
    crawl_creator_videos,
    download_audio,
    download_cover_video,
    download_lowres_video,
    download_subtitles,
    fetch_video_info,
)
from .llm import (
    finalize_rewritten_note,
    get_last_llm_error,
    normalize_markdown_image_paths,
    summarize_note,
)
from .markdown_writer import render_markdown
from .output_folders import rename_completed_output_folder
from .output_layout import iter_output_folders, iter_source_output_folders, source_output_folder, load_dish_plan
from .quality import write_quality_report
from .recipe_extractor import Recipe, TranscriptSegment, extract_recipe_rule_based, extract_recipe_with_llm
from .recipe_review import create_recipe_review
from .screenshot import (
    MAX_SAVED_STEP_IMAGES,
    ScreenshotCandidate,
    capture_screenshot_at,
    crop_screenshot_content,
    capture_finished_dish_cover,
    capture_step_screenshots,
    generate_screenshot_candidates,
    optimize_screenshot,
    optimize_cover_screenshot,
    optimize_cover_screenshot_content,
    optimize_screenshot_content,
    score_screenshot,
    finished_dish_candidate_timestamps,
    step_candidate_timestamps,
)
from .storage import atomic_write_bytes, atomic_write_json, atomic_write_text, read_json
from .subtitle import parse_subtitle_file
from .transcriber import transcribe_audio
from .utils import build_output_folder_name, ensure_dir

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


def capture_raw_material(
    options: RecipeJobOptions,
    log: LogCallback | None = None,
    *,
    preserve_media: bool = False,
) -> RawJobResult:
    """Fetch metadata and create a durable transcript without generating a recipe."""
    _check_link_only(options)
    folder: Path | None = None
    media_dir: Path | None = None
    stage_errors: list[str] = []
    job: dict = {
        "source_url": options.url,
        "status": "raw_running",
        "started_at": _now(),
        "finished_at": None,
        "error": None,
    }
    _ensure_job_stages(job)
    _set_job_stage(job, "raw", "running")
    try:
        _emit(log, "Fetching video info...")
        try:
            info = fetch_video_info(options.url, cookies=options.cookies)
        except Exception as exc:  # noqa: BLE001
            raise PipelineStageError("fetch_info", str(exc)) from exc

        title = info.get("title") or "untitled"
        bvid, cid, part_id, part_label = _stable_video_identity(info, options.url)
        folder_name = build_output_folder_name(
            title="待整理",
            uploader=info.get("uploader"),
            video_id=bvid,
            part_id=part_id,
            part_label=part_label,
            source_url=options.url,
        )
        if Path(options.out).resolve().is_relative_to(data_root()):
            ensure_data_layout()
        creator_metadata = {**info, "creator_name": options.creator_name or info.get("uploader")}
        # Existing raw/failed/legacy outputs retain their location when retried.
        # Only a new video chooses a creator group; moving existing work is a
        # separate migration and must not happen as a side effect of capture.
        existing_folder = next(
            (
                candidate for candidate in iter_source_output_folders(options.out)
                if any(
                    str(_read_json_object(candidate / filename).get("source_url") or "").strip()
                    == options.url.strip()
                    for filename in ("source.json", "job.json", "recipe.json")
                )
            ),
            None,
        )
        folder = ensure_dir(existing_folder or (creator_directory(options.out, creator_metadata) / folder_name))
        media_dir = ensure_dir(folder / "media")
        existing_job = _read_json_object(folder / "job.json")
        if existing_job:
            job.update(existing_job)
            job.update({"status": "raw_running", "error": None, "finished_at": None})
            _ensure_job_stages(job)
            job["stages"]["recipe"].update(
                {"status": "pending", "error": None, "started_at": None, "finished_at": None}
            )
            _set_job_stage(job, "raw", "running")

        metadata = {
            "source_url": options.url,
            "video_title": title,
            "uploader": info.get("uploader"),
            "creator_name": options.creator_name or info.get("uploader"),
            "creator_uid": creator_uid(info),
            "bvid": bvid,
            "cid": cid,
            "part_id": part_id,
            "part_label": part_label,
            "duration": info.get("duration"),
        }
        job.update(
            {
                "title": title,
                **metadata,
                "output_folder": str(folder),
            }
        )
        _write_job(folder, job)

        subtitle_files: list[Path] = []
        try:
            _emit(log, "Downloading subtitles...")
            subtitle_files = download_subtitles(
                options.url,
                media_dir,
                language=options.language,
                cookies=options.cookies,
            )
        except Exception as exc:  # noqa: BLE001
            stage_errors.append(f"subtitle: {exc}")
            _emit(log, f"Subtitle download failed, fallback to whisper transcription: {exc}")

        transcript: list[TranscriptSegment] = []
        for subtitle_file in subtitle_files:
            try:
                transcript = _usable_transcript(parse_subtitle_file(subtitle_file))
                if transcript:
                    _emit(log, "Using subtitle path.")
                    break
            except Exception as exc:  # noqa: BLE001
                stage_errors.append(f"subtitle_parse: {subtitle_file}: {exc}")
                _emit(log, f"Subtitle parse failed {subtitle_file}: {exc}")

        if not transcript:
            _emit(log, "No subtitles found, fallback to whisper transcription.")
            try:
                audio = download_audio(options.url, media_dir, cookies=options.cookies)
                transcript = _usable_transcript(
                    transcribe_audio(audio, model_size=options.whisper_model, language=options.language)
                )
            except Exception as exc:  # noqa: BLE001
                raise PipelineStageError("transcribe_audio", str(exc)) from exc
        if not transcript:
            raise PipelineStageError("transcribe_audio", "transcription produced no usable text")

        source_path = folder / "source.json"
        transcript_path = folder / "transcript.json"
        _emit(log, "Writing raw source and transcript...")
        atomic_write_json(source_path, metadata)
        atomic_write_json(transcript_path, [_model_dump(segment) for segment in transcript])
        _set_job_stage(job, "raw", "done")
        recipe_done = _ensure_job_stages(job)["recipe"].get("status") == "done"
        job.update(
            {
                "status": "done" if recipe_done else "raw_ready",
                "finished_at": _now(),
                "error": None,
                "source_path": str(source_path),
                "transcript_path": str(transcript_path),
                "stage_errors": stage_errors,
            }
        )
        job_path = _write_job(folder, job)
        return RawJobResult(folder, source_path, transcript_path, job_path, stage_errors)
    except Exception as exc:
        if folder:
            _set_job_stage(job, "raw", "failed", str(exc))
            job.update({"status": "failed", "finished_at": _now(), "error": str(exc), "stage_errors": stage_errors})
            _write_job(folder, job)
        raise
    finally:
        if media_dir is not None and not preserve_media:
            shutil.rmtree(media_dir, ignore_errors=True)


def _load_source_metadata(folder: Path, fallback_url: str = "") -> dict:
    metadata = _read_json_object(folder / "source.json")
    if not metadata:
        job = _read_json_object(folder / "job.json")
        metadata = {
            key: job.get(key)
            for key in (
                "source_url", "video_title", "uploader", "creator_name", "creator_uid", "bvid", "cid", "part_id", "part_label", "duration",
                "dish_id", "target_dish_title", "source_time_ranges", "source_segment_ranges", "dish_index", "dish_count",
            )
        }
    if not metadata.get("source_url"):
        metadata["source_url"] = fallback_url
    return metadata


def _generate_single_recipe_from_raw(
    output_folder: str | Path,
    options: RecipeJobOptions,
    log: LogCallback | None = None,
    *,
    selected_transcript: list[TranscriptSegment] | None = None,
    selected_metadata: dict | None = None,
    shared_media_dir: Path | None = None,
    video_loader: Callable[[], Path] | None = None,
) -> RecipeJobResult:
    """Generate recipe artifacts from a previously completed raw stage."""
    folder = Path(output_folder)
    if (folder / "recipe.json").exists():
        # A crash can leave a saved recipe before note/job completion. It may
        # already have been edited in the library; resume only missing artifacts.
        return _complete_saved_recipe(folder, options)
    transcript_path = folder / "transcript.json"
    transcript = selected_transcript if selected_transcript is not None else _usable_transcript(_load_transcript(transcript_path))
    if not transcript:
        raise PipelineStageError("load_raw", "transcript contains no usable text")
    metadata = dict(selected_metadata) if selected_metadata is not None else _load_source_metadata(folder, options.url)
    if options.creator_name:
        metadata["creator_name"] = options.creator_name
    source_url = str(metadata.get("source_url") or options.url)
    media_dir = ensure_dir(shared_media_dir or (folder / "media"))
    stage_errors: list[str] = []
    job = _read_json_object(folder / "job.json") or {
        "source_url": source_url,
        "started_at": _now(),
    }
    _ensure_job_stages(job)
    if job["stages"]["raw"].get("status") != "done":
        _set_job_stage(job, "raw", "done")
    _set_job_stage(job, "recipe", "running")
    job.update({"status": "recipe_running", "error": None, "finished_at": None})
    _write_job(folder, job)
    try:
        _emit(log, "Extracting recipe structure from saved transcript...")
        recipe: Recipe | None = None
        if options.require_llm and not _llm_extraction_enabled(options):
            raise PipelineStageError("extract_recipe_llm", "LLM extraction is required but disabled")
        if _llm_extraction_enabled(options):
            try:
                recipe = extract_recipe_with_llm(
                    transcript,
                    metadata,
                    provider=options.llm_provider,
                    openai_model=options.openai_model,
                    local_llm_command=options.local_llm_command,
                    codex_model=options.codex_model,
                    codex_profile=options.codex_profile,
                    cli_extra_instructions=options.llm_cli_extra_instructions,
                    max_steps=options.max_recipe_steps,
                )
                _emit(log, "Structured recipe extraction completed.")
            except Exception as exc:  # noqa: BLE001
                stage_errors.append(f"extract_recipe_llm: {exc}")
                if options.require_llm:
                    raise PipelineStageError("extract_recipe_llm", str(exc)) from exc
                _emit(log, f"Structured extraction failed, using rule-based fallback: {exc}")
        if recipe is None:
            try:
                recipe = extract_recipe_rule_based(transcript, metadata, max_steps=options.max_recipe_steps)
            except Exception as exc:  # noqa: BLE001
                raise PipelineStageError("extract_recipe", str(exc)) from exc
        recipe.creator_name = options.creator_name or str(metadata.get("creator_name") or metadata.get("uploader") or "") or None
        # Source identity and boundaries are assigned by the validated discovery
        # plan, never by the extraction model.
        for key in ("dish_id", "dish_index", "dish_count", "source_time_ranges", "source_segment_ranges"):
            if key in metadata:
                setattr(recipe, key, metadata[key])
        if metadata.get("target_dish_title"):
            recipe.title = str(metadata["target_dish_title"])

        if options.require_screenshot and options.no_screenshot:
            raise PipelineStageError("screenshot", "step screenshots are required but disabled")
        if not options.no_screenshot and recipe.steps:
            try:
                _emit(log, "Capturing step screenshots...")
                video = video_loader() if video_loader else download_lowres_video(source_url, media_dir, cookies=options.cookies)
                range_options = {"time_ranges": recipe.source_time_ranges} if recipe.source_time_ranges is not None else {}
                capture_step_screenshots(video, recipe.steps, folder / "images", max_images=options.max_step_images, **range_options)
                cover = capture_finished_dish_cover(
                    video,
                    recipe.steps,
                    folder / "images",
                    video_duration=float(metadata["duration"]) if metadata.get("duration") else None,
                    **range_options,
                )
                if cover and (folder / "images" / "cover.jpg").is_file():
                    recipe.cover_image_path = "images/cover.jpg"
                    recipe.cover_image_time = cover.timestamp
                    recipe.cover_image_status = "auto_finished_dish"
                    recipe.cover_image_score = cover.score
                if not _has_step_images(recipe):
                    _emit(log, "No screenshot candidate met the quality threshold; leaving steps unillustrated.")
            except Exception as exc:  # noqa: BLE001
                stage_errors.append(f"screenshot: {exc}")
                if options.require_screenshot:
                    raise PipelineStageError("screenshot", str(exc)) from exc
                _emit(log, f"Video download/screenshot skipped: {exc}")
        if options.require_screenshot and not _has_existing_step_images(folder, recipe):
            raise PipelineStageError("screenshot", "no usable step screenshot was produced")

        recipe_path = folder / "recipe.json"
        note_path = folder / "note.md"
        final_note = normalize_markdown_image_paths(render_markdown(recipe))
        _emit(log, "Writing recipe output files...")
        atomic_write_json(recipe_path, _model_dump(recipe))
        if options.enable_recipe_review:
            create_recipe_review(recipe, folder)
        atomic_write_text(note_path, final_note)
        _validate_generated_artifacts(transcript, recipe, final_note, transcript_path, recipe_path, note_path)
        try:
            write_quality_report(folder)
        except Exception as exc:  # noqa: BLE001
            stage_errors.append(f"quality: {exc}")
            _emit(log, f"Quality report skipped: {exc}")

        _set_job_stage(job, "recipe", "done")
        job.update(
            {
                "status": "done",
                "finished_at": _now(),
                "error": None,
                "note_path": str(note_path),
                "recipe_path": str(recipe_path),
                "transcript_path": str(transcript_path),
                "stage_errors": stage_errors,
            }
        )
        job_path = _write_job(folder, job)
        try:
            renamed_folder = folder if metadata.get("dish_id") else rename_completed_output_folder(folder)
        except Exception as exc:  # noqa: BLE001
            stage_errors.append(f"output_folder: {exc}")
            job["stage_errors"] = stage_errors
            job_path = _write_job(folder, job)
            _emit(log, f"Output folder rename skipped: {exc}")
        else:
            if renamed_folder != folder:
                folder = renamed_folder
                media_dir = folder / "media"
                transcript_path = folder / "transcript.json"
                recipe_path = folder / "recipe.json"
                note_path = folder / "note.md"
                job_path = folder / "job.json"
        return RecipeJobResult(folder, note_path, recipe_path, transcript_path, final_note, job_path, stage_errors)
    except Exception as exc:
        _set_job_stage(job, "recipe", "failed", str(exc))
        job.update({"status": "failed", "finished_at": _now(), "error": str(exc), "stage_errors": stage_errors})
        _write_job(folder, job)
        raise
    finally:
        if not options.keep_media and shared_media_dir is None:
            shutil.rmtree(media_dir, ignore_errors=True)


def _dish_plan_fingerprint(transcript: list[TranscriptSegment], metadata: dict) -> str:
    payload = {
        "prompt_version": DISH_PROMPT_VERSION,
        "source": {key: metadata.get(key) for key in ("source_url", "video_title", "description", "bvid", "cid", "part_id")},
        "transcript": [_model_dump(segment) for segment in transcript],
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _dish_metadata(metadata: dict, transcript: list[TranscriptSegment], dish: dict, index: int, count: int) -> dict:
    ranges = dish_source_ranges(transcript, dish)
    return {
        **metadata,
        "target_dish_title": dish["title"],
        "dish_id": dish["dish_id"] if count > 1 else "",
        "dish_index": index,
        "dish_count": count,
        "source_segment_ranges": dish["segment_ranges"],
        "source_time_ranges": [{"start": span["start"], "end": span["end"]} for span in ranges],
    }


def _existing_recipe_result(folder: Path) -> RecipeJobResult:
    return RecipeJobResult(
        folder, folder / "note.md", folder / "recipe.json", folder / "transcript.json",
        (folder / "note.md").read_text(encoding="utf-8"), folder / "job.json",
        _read_json_object(folder / "job.json").get("stage_errors") or [],
    )


def _complete_saved_recipe(folder: Path, options: RecipeJobOptions) -> RecipeJobResult:
    recipe = _load_recipe(folder / "recipe.json")
    transcript = _load_transcript(folder / "transcript.json")
    if not recipe.steps or not _usable_transcript(transcript):
        raise PipelineStageError("validate_output", "已有草稿或字幕不完整，已保留现有内容，请先核对")
    if not _recipe_output_meets_requirements(folder, options):
        raise PipelineStageError("validate_output", "已有草稿未满足新的生成要求，已保留现有内容与人工决定")
    note_path = folder / "note.md"
    final_note = note_path.read_text(encoding="utf-8") if note_path.exists() else ""
    if not final_note.strip():
        final_note = normalize_markdown_image_paths(render_markdown(recipe))
        atomic_write_text(note_path, final_note)
    if options.enable_recipe_review and not (folder / "recipe.review.json").exists():
        create_recipe_review(recipe, folder)
    if not (folder / "quality.json").exists():
        write_quality_report(folder)
    job = _read_json_object(folder / "job.json")
    _set_job_stage(job, "raw", "done")
    _set_job_stage(job, "recipe", "done")
    job.update({"status": "done", "error": None, "finished_at": _now(),
                "note_path": str(note_path), "recipe_path": str(folder / "recipe.json"),
                "transcript_path": str(folder / "transcript.json")})
    _write_job(folder, job)
    return _existing_recipe_result(folder)


def generate_recipe_from_raw(
    output_folder: str | Path,
    options: RecipeJobOptions,
    log: LogCallback | None = None,
) -> RecipeJobResult:
    """Discover dishes, then generate independently with durable per-dish progress."""
    folder = Path(output_folder)
    metadata = _load_source_metadata(folder, options.url)
    # A child already has a validated scope. Legacy rule-only generation remains
    # available when the user explicitly disables AI, but cannot bypass a plan.
    plan_path = folder / "dish-plan.json"
    if (folder / "dishes").exists() and not plan_path.exists():
        raise PipelineStageError("identify_dishes", "已有分菜结果但识别计划缺失；已保留现有内容，请先恢复 dish-plan.json")
    if (folder / "recipe.json").is_file() and is_complete_output(folder):
        if plan_path.exists():
            saved_transcript = _load_transcript(folder / "transcript.json")
            saved_plan = read_json(plan_path, expected_type=dict)
            validate_dish_plan(saved_plan, saved_transcript, metadata)
            if saved_plan.get("input_fingerprint") != _dish_plan_fingerprint(saved_transcript, metadata):
                raise PipelineStageError("identify_dishes", "原字幕或识别规则已变化，已保留生成结果，请在新的输出中重新识别")
        if not _recipe_output_meets_requirements(folder, options):
            raise PipelineStageError("validate_output", "已有菜谱未满足新的生成要求，已保留现有内容与人工决定")
        return _existing_recipe_result(folder)
    if metadata.get("dish_id") or (not _llm_extraction_enabled(options) and not plan_path.exists()):
        if not metadata.get("dish_id"):
            _emit(log, "未启用 AI：本次使用规则生成，未识别视频中的独立菜品数量。")
        return _generate_single_recipe_from_raw(folder, options, log=log)
    # Existing generated recipes are not silently split on an upgrade/retry.
    if (folder / "recipe.json").is_file() and not plan_path.exists():
        return _generate_single_recipe_from_raw(folder, options, log=log)

    transcript = _load_transcript(folder / "transcript.json")
    if not _usable_transcript(transcript):
        raise PipelineStageError("load_raw", "transcript contains no usable text")
    job = _read_json_object(folder / "job.json") or {"source_url": options.url, "started_at": _now()}
    _set_job_stage(job, "raw", "done")
    _set_job_stage(job, "recipe", "running")
    job.update({"status": "recipe_running", "error": None, "finished_at": None})
    _write_job(folder, job)
    try:
        fingerprint = _dish_plan_fingerprint(transcript, metadata)
        plan = read_json(plan_path, expected_type=dict) if plan_path.exists() else {}
        if plan and plan.get("input_fingerprint") != fingerprint and (folder / "dishes").exists():
            raise PipelineStageError("identify_dishes", "字幕或识别规则已变化；已生成的分菜结果保留，请在新的输出中重新识别。")
        if not plan or plan.get("status") != "identified" or plan.get("input_fingerprint") != fingerprint:
            _emit(log, "正在识别字幕中独立制作的菜品及各自片段…")
            plan = identify_dishes(
                transcript, metadata, provider=options.llm_provider if _llm_extraction_enabled(options) else "none",
                openai_model=options.openai_model, local_llm_command=options.local_llm_command,
                codex_model=options.codex_model, codex_profile=options.codex_profile,
                cli_extra_instructions=options.llm_cli_extra_instructions,
            )
            plan["input_fingerprint"] = fingerprint
            plan["created_at"] = _now()
            for dish in plan.get("dishes") or []:
                dish.update({"output_folder": f"dishes/{dish['dish_id']}" if len(plan["dishes"]) > 1 else ".",
                             "status": "pending", "error": None})
            atomic_write_json(plan_path, plan)
        if plan.get("status") != "identified" or not plan.get("dishes"):
            if plan.get("review_source") and not (folder / "recipe.json").exists():
                from .ai_review import review_recipe
                review_recipe(folder, provider=options.llm_provider, openai_model=options.openai_model,
                              codex_model=options.codex_model, codex_profile=options.codex_profile,
                              local_llm_command=options.local_llm_command,
                              cli_extra_instructions=options.llm_cli_extra_instructions)
            raise PipelineStageError("identify_dishes", str(plan.get("reason") or "菜品数量或边界待确认"))
        try:
            validate_dish_plan(plan, transcript, metadata)
        except ValueError as exc:
            raise PipelineStageError("identify_dishes", f"菜品识别计划校验失败：{exc}") from exc
        dishes = plan["dishes"]
        # Check persisted IDs before using them as paths, including resumed plans.
        if any(not re.fullmatch(r"dish-[a-f0-9]{12}", str(dish.get("dish_id", ""))) for dish in dishes):
            raise PipelineStageError("identify_dishes", "已保存的菜品标识无效")
        if len({dish["dish_id"] for dish in dishes}) != len(dishes):
            raise PipelineStageError("identify_dishes", "已保存的菜品标识重复")
        _emit(log, f"识别到 {len(dishes)} 道菜：" + "、".join(dish["title"] for dish in dishes))
        if len(dishes) == 1:
            result = _generate_single_recipe_from_raw(
                folder, options, log=log,
                selected_transcript=transcript_for_dish(transcript, dishes[0]),
                selected_metadata=_dish_metadata(metadata, transcript, dishes[0], 1, 1),
            )
            dishes[0].update({"status": "done", "error": None})
            atomic_write_json(result.output_folder / "dish-plan.json", plan)
            return result

        results: list[RecipeJobResult] = []
        errors: list[str] = []
        video: Path | None = None
        media_dir = folder / "media"

        def load_video() -> Path:
            nonlocal video
            if video is None:
                video = download_lowres_video(str(metadata.get("source_url") or options.url), ensure_dir(media_dir), cookies=options.cookies)
            return video

        for index, dish in enumerate(dishes, start=1):
            child = folder / "dishes" / dish["dish_id"]
            if child.is_symlink() or (folder / "dishes").is_symlink():
                raise PipelineStageError("identify_dishes", "菜品输出目录不能是符号链接")
            dish.update({"status": "running", "error": None})
            atomic_write_json(plan_path, plan)
            _emit(log, f"[{index}/{len(dishes)}] 正在生成：{dish['title']}")
            try:
                scoped = transcript_for_dish(transcript, dish)
                source = _dish_metadata(metadata, transcript, dish, index, len(dishes))
                ensure_dir(child)
                for name, value in (("source.json", source), ("transcript.json", [_model_dump(s) for s in scoped])):
                    target = child / name
                    if target.exists():
                        if read_json(target) != value:
                            raise PipelineStageError("identify_dishes", "子菜谱来源与已保存的识别计划不一致，已保留现有结果")
                    else:
                        atomic_write_json(target, value)
                if is_complete_output(child):
                    if not _recipe_output_meets_requirements(child, options):
                        raise PipelineStageError("validate_output", "已有菜谱未满足新的生成要求，已保留现有内容与人工决定")
                    _emit(log, f"[{index}/{len(dishes)}] 保留已完成菜谱：{dish['title']}")
                    dish.update({"status": "done", "error": None})
                    results.append(_existing_recipe_result(child))
                    atomic_write_json(plan_path, plan)
                    continue
                if not (child / "job.json").exists():
                    child_job = {**source, "status": "raw_ready", "started_at": _now()}
                    _set_job_stage(child_job, "raw", "done")
                    _write_job(child, child_job)
                result = _generate_single_recipe_from_raw(
                    child, options, log=log, shared_media_dir=media_dir, video_loader=load_video,
                )
                results.append(result)
                dish.update({"status": "done", "error": None})
            except Exception as exc:
                dish.update({"status": "failed", "error": str(exc)})
                errors.append(f"{dish['title']}: {exc}")
                _emit(log, f"本菜生成失败，继续其余菜品：{errors[-1]}")
            atomic_write_json(plan_path, plan)
        job.update({"dish_count": len(dishes), "recipe_count": len(results), "dish_plan_path": "dish-plan.json"})
        if errors:
            raise PipelineStageError("generate_dishes", f"已完成 {len(results)}/{len(dishes)} 道；" + "；".join(errors))
        _set_job_stage(job, "recipe", "done")
        job.update({"status": "done", "error": None, "finished_at": _now()})
        _write_job(folder, job)
        first = results[0]
        return RecipeJobResult(folder, first.note_path, first.recipe_path, folder / "transcript.json",
                               first.final_note, folder / "job.json", [], recipes=results)
    except Exception as exc:
        _set_job_stage(job, "recipe", "failed", str(exc))
        job.update({"status": "failed", "error": str(exc), "finished_at": _now()})
        _write_job(folder, job)
        raise
    finally:
        if not options.keep_media:
            shutil.rmtree(folder / "media", ignore_errors=True)


def _check_link_only(options: RecipeJobOptions) -> None:
    reason = link_only.reason_for(link_only.records(Path(options.out)), options.url)
    if reason:
        raise ValueError(f"仅保留链接，已跳过采集（{reason}）")


def generate_recipe_note(
    options: RecipeJobOptions, log: LogCallback | None = None, *,
    stage_callback: StageCallback | None = None,
) -> RecipeJobResult:
    _check_link_only(options)
    existing = find_history_record_by_url(options.out, options.url)
    if existing is not None and is_raw_output(existing.output_folder):
        _emit(log, f"复用已有字幕和来源：{existing.output_folder}")
        if stage_callback:
            stage_callback("raw", "done", existing.output_folder, None)
            stage_callback("recipe", "running", existing.output_folder, None)
        return generate_recipe_from_raw(existing.output_folder, options, log=log)
    raw = capture_raw_material(options, log=log, preserve_media=options.keep_media)
    if stage_callback:
        stage_callback("raw", "done", raw.output_folder, None)
        stage_callback("recipe", "running", raw.output_folder, None)
    return generate_recipe_from_raw(raw.output_folder, options, log=log)


def crawl_and_archive_creator(
    url: str,
    cookies: str | None,
    out: str,
    log: LogCallback | None = None,
) -> CreatorArchiveResult:
    """Crawl a creator and atomically archive a stable text list plus manifest."""
    _emit(log, "Extracting creator videos and nested collections...")
    crawl = crawl_creator_videos(url, cookies=cookies)
    if creators_dir().resolve().is_relative_to(data_root()):
        ensure_data_layout()
    creator_dir = ensure_dir(creator_directory(creators_dir(), {"uid": crawl.uid, "uploader": crawl.uploader}))
    links_path = creator_dir / "video_links.txt"
    manifest_path = creator_dir / "creator.json"
    atomic_write_text(links_path, "".join(f"{video.url}\n" for video in crawl.videos))
    atomic_write_json(
        manifest_path,
        {
            "uid": crawl.uid,
            "uploader": crawl.uploader,
            "source_url": url,
            "crawled_at": _now(),
            "complete": crawl.complete,
            "warnings": crawl.warnings,
            "video_count": len(crawl.videos),
            "videos": [asdict(video) for video in crawl.videos],
        },
    )
    _emit(log, f"Archived {len(crawl.videos)} video links to {links_path}")
    return CreatorArchiveResult(crawl, creator_dir, links_path, manifest_path)


def extract_creator_links(
    url: str,
    cookies: str | None,
    out: str,
    filename: str,
    log: LogCallback | None = None,
) -> Path:
    requested_name = Path(filename.strip() or "video_links.txt")
    if requested_name.is_absolute() or requested_name.name != str(requested_name):
        raise ValueError("creator links filename must be a plain filename inside the output directory")
    if requested_name.name == "creator.json":
        raise ValueError("creator links filename must not replace creator.json")
    result = crawl_and_archive_creator(url, cookies, out, log)
    out_dir = result.creator_dir
    links_path = (out_dir / requested_name.name).resolve()
    try:
        links_path.relative_to(out_dir.resolve())
    except ValueError:
        raise ValueError("creator links filename escapes the output directory") from None
    if links_path != result.links_path.resolve():
        atomic_write_text(links_path, result.links_path.read_text(encoding="utf-8"))
    _emit(log, f"Extracted {len(result.crawl.videos)} video links to {links_path}")
    return links_path


StageCallback = Callable[[str, str, Path | None, str | None], None]


def _recipe_options(options: BatchJobOptions, url: str) -> RecipeJobOptions:
    return RecipeJobOptions(
        url=url,
        cookies=options.cookies,
        out=options.out,
        no_screenshot=options.no_screenshot,
        whisper_model=options.whisper_model,
        language=options.language,
        keep_media=options.keep_media,
        no_llm_summary=options.no_llm_summary,
        require_llm=options.require_llm,
        require_screenshot=options.require_screenshot,
        llm_provider=options.llm_provider,
        openai_model=options.openai_model,
        local_llm_command=options.local_llm_command,
        codex_model=options.codex_model,
        codex_profile=options.codex_profile,
        llm_cli_extra_instructions=options.llm_cli_extra_instructions,
        max_recipe_steps=options.max_recipe_steps,
        max_step_images=options.max_step_images,
        enable_recipe_review=options.enable_recipe_review,
        creator_name=options.creator_name,
    )


def _process_batch_url(
    options: BatchJobOptions,
    url: str,
    log: LogCallback | None = None,
    *,
    output_folder: Path | None = None,
    stage_callback: StageCallback | None = None,
) -> BatchJobItemResult:
    def notify(stage: str, status: str, folder: Path | None = None, error: str | None = None) -> None:
        if stage_callback:
            stage_callback(stage, status, folder, error)

    reason = link_only.reason_for(link_only.records(Path(options.out)), url)
    if reason:
        return BatchJobItemResult(url=url, status="non_recipe", error=f"仅保留链接（{reason}）")
    job_options = _recipe_options(options, url)
    complete_existing = find_history_by_url(options.out, url) if options.skip_existing else None
    if (
        complete_existing
        and options.target_stage == "recipe"
        and _recipe_output_meets_requirements(complete_existing.output_folder, job_options)
    ):
        notify("raw", "done", complete_existing.output_folder)
        notify("recipe", "done", complete_existing.output_folder)
        _emit(log, f"Skipped existing recipe output: {complete_existing.output_folder}")
        return BatchJobItemResult(
            url=url,
            status="skipped",
            output_folder=complete_existing.output_folder,
            note_path=complete_existing.note_path,
        )
    existing = find_history_record_by_url(options.out, url) if options.skip_existing else None
    folder = source_output_folder(output_folder) if output_folder else (existing.output_folder if existing else None)
    try:
        if folder and is_raw_output(folder):
            notify("raw", "done", folder)
        else:
            notify("raw", "running", folder)
            if options.target_stage == "recipe":
                result = generate_recipe_note(job_options, log=log, stage_callback=notify)
                folder = result.output_folder
                notify("raw", "done", folder)
                notify("recipe", "done", folder)
                return BatchJobItemResult(url=url, status="done", output_folder=folder, note_path=result.note_path)
            raw = capture_raw_material(job_options, log=log)
            folder = raw.output_folder
            notify("raw", "done", folder)

        if options.target_stage == "raw":
            _emit(log, f"Raw material ready: {folder}")
            return BatchJobItemResult(url=url, status="raw_ready", output_folder=folder)

        complete = find_history_by_url(options.out, url) if options.skip_existing else None
        if (
            complete
            and complete.output_folder == folder
            and _recipe_output_meets_requirements(folder, job_options)
        ):
            notify("recipe", "done", folder)
            _emit(log, f"Skipped existing recipe output: {folder}")
            return BatchJobItemResult(url=url, status="skipped", output_folder=folder, note_path=complete.note_path)

        notify("recipe", "running", folder)
        result = generate_recipe_from_raw(folder, job_options, log=log)
        folder = result.output_folder
        notify("recipe", "done", folder)
        return BatchJobItemResult(url=url, status="done", output_folder=folder, note_path=result.note_path)
    except Exception as exc:  # noqa: BLE001
        if folder is None:
            recovered = find_history_record_by_url(options.out, url)
            folder = recovered.output_folder if recovered else None
        if isinstance(exc, PipelineStageError) and exc.stage == "identify_dishes" and folder:
            from .review_policy import reviewed_source_outcome
            outcome = reviewed_source_outcome(Path(folder))
            if outcome:
                notify("recipe", "skipped", folder)
                return BatchJobItemResult(url=url, status=outcome, output_folder=folder)
        failed_stage = "recipe" if folder and is_raw_output(folder) and options.target_stage == "recipe" else "raw"
        notify(failed_stage, "failed", folder, str(exc))
        _emit(log, f"Failed: {exc}")
        return BatchJobItemResult(url=url, status="failed", output_folder=folder, error=str(exc))


def _batch_options_snapshot(options: BatchJobOptions) -> dict:
    snapshot = asdict(options)
    # URLs already live in items. Repeating a large creator list in every
    # options snapshot makes each atomic checkpoint unnecessarily expensive.
    snapshot.pop("urls", None)
    return snapshot


def _batch_source_store(options: BatchJobOptions):
    if not options.source_database_path:
        return None
    from .mobile_sync import MobileSyncStore

    return MobileSyncStore(
        Path.cwd(),
        out_dir=options.out,
        database_path=options.source_database_path,
    )


def _exclude_known_non_recipe_sources(state, options: BatchJobOptions) -> int:
    store = _batch_source_store(options)
    if store is None:
        return 0
    blocked = store.known_video_urls(item.url for item in state.items)
    from .mobile_sync import normalize_source_url

    source_by_url = {
        normalize_source_url(str(row.get("source_url") or "")): str(row.get("classification") or "")
        for row in store.list_video_sources()
        if row.get("classification") in {"non_recipe", "technique"}
    }
    changed = 0
    for item in state.items:
        if item.url not in blocked:
            continue
        classification = source_by_url.get(normalize_source_url(item.url), "non_recipe")
        item.status = classification
        item.error = "已在来源数据库中归类为烹饪技巧" if classification == "technique" else "已在来源数据库中归类为非菜谱"
        item.finished_at = _now()
        for stage in item.stages.values():
            stage.status = "done"
            stage.error = None
            stage.finished_at = item.finished_at
        changed += 1
    return changed


def _run_persistent_batch(options: BatchJobOptions, log: LogCallback | None = None) -> BatchJobResult:
    if options.batch_id and options.resume_mode != "new":
        state = load_batch_state(options.batch_id)
    else:
        state = create_batch_state(options.urls, _batch_options_snapshot(options), batch_id=options.batch_id)

    link_only.restore_queue_items(state, Path(options.out))
    state.options.pop("urls", None)  # compact batches created by older versions
    stage_options = state.options.setdefault("stage_options", {})
    if isinstance(stage_options, dict):
        stage_options[options.target_stage] = _batch_options_snapshot(options)

    if options.target_stage == "recipe":
        for item in state.items:
            if (
                item.stages["raw"].status != "done"
                or item.stages["recipe"].status != "done"
                or not item.output_folder
            ):
                continue
            folder = Path(item.output_folder)
            job_options = _recipe_options(options, item.url)
            if _recipe_output_meets_requirements(folder, job_options):
                continue
            recipe_stage = item.stages["recipe"]
            recipe_stage.status = "pending"
            recipe_stage.error = None
            recipe_stage.started_at = None
            recipe_stage.finished_at = None
            item.status = "raw_ready"
            item.error = None
            item.note_path = None
            item.finished_at = None
    excluded = _exclude_known_non_recipe_sources(state, options)
    if excluded:
        _emit(log, f"Skipped {excluded} source(s) already classified as non-recipe or cooking-technique material.")
    save_batch_state(state)

    items_to_process = selectable_items(state, options.resume_mode, options.target_stage)
    results: list[BatchJobItemResult] = []
    for idx, item in enumerate(items_to_process, start=1):
        _emit(log, f"[{idx}/{len(items_to_process)}] {item.url}")
        active_stage = "raw" if item.stages["raw"].status != "done" else "recipe"
        item.status = f"{active_stage}_running"
        item.error = None
        item.started_at = _now()
        item.finished_at = None
        item.stages[active_stage].status = "running"
        item.stages[active_stage].started_at = _now()
        item.stages[active_stage].finished_at = None
        save_batch_state(state)

        def update_stage(stage_name: str, status: str, folder: Path | None, error: str | None) -> None:
            stage = item.stages[stage_name]
            stage.status = status
            stage.error = error
            if status == "running":
                stage.started_at = _now()
                stage.finished_at = None
                item.status = f"{stage_name}_running"
            elif status in {"done", "failed"}:
                stage.finished_at = _now()
                if status == "failed":
                    item.status = "failed"
            if folder:
                item.output_folder = str(folder)
            item.error = error
            save_batch_state(state)

        result = _process_batch_url(
            options,
            item.url,
            log=log,
            output_folder=Path(item.output_folder) if item.output_folder else None,
            stage_callback=update_stage,
        )
        item.status = result.status
        item.output_folder = str(result.output_folder) if result.output_folder else None
        item.note_path = str(result.note_path) if result.note_path else None
        item.error = result.error
        item.finished_at = _now()
        save_batch_state(state)
        results.append(result)
    source_store = _batch_source_store(options)
    if source_store is not None:
        source_store.index_recipes()
    return BatchJobResult(items=results)


def run_batch(options: BatchJobOptions, log: LogCallback | None = None) -> BatchJobResult:
    if options.batch_id:
        return _run_persistent_batch(options, log=log)

    seen: set[str] = set()
    urls = []
    for url in options.urls:
        cleaned = url.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)

    source_store = _batch_source_store(options)
    blocked = source_store.known_video_urls(urls) if source_store is not None else set()
    source_classifications: dict[str, str] = {}
    if source_store is not None:
        from .mobile_sync import normalize_source_url

        source_classifications = {
            normalize_source_url(str(row.get("source_url") or "")): str(row.get("classification") or "")
            for row in source_store.list_video_sources()
            if row.get("classification") in {"non_recipe", "technique"}
        }
    items: list[BatchJobItemResult] = []
    for idx, url in enumerate(urls, start=1):
        _emit(log, f"[{idx}/{len(urls)}] {url}")
        if url in blocked:
            _emit(log, "Skipped source already classified as non-recipe or cooking-technique material.")
            classification = "technique"
            if source_store is not None:
                classification = source_classifications.get(normalize_source_url(url), "non_recipe")
            items.append(
                BatchJobItemResult(
                    url=url,
                    status=classification,
                    error="已归类为烹饪技巧" if classification == "technique" else "已归类为非菜谱",
                )
            )
            continue
        items.append(_process_batch_url(options, url, log=log))
    if source_store is not None:
        source_store.index_recipes()
    return BatchJobResult(items=items)


def regenerate_note_from_recipe(
    output_folder: str | Path,
    no_llm_summary: bool = True,
    llm_provider: str = "opencode",
    openai_model: str = "gpt-5.5",
    local_llm_command: str | None = None,
    codex_model: str | None = None,
    codex_profile: str | None = None,
    llm_cli_extra_instructions: str | None = None,
) -> RecipeJobResult:
    folder = Path(output_folder)
    recipe_path = folder / "recipe.json"
    transcript_path = folder / "transcript.json"
    note_path = folder / "note.md"
    recipe = _load_recipe(recipe_path)
    note_markdown = normalize_markdown_image_paths(render_markdown(recipe))
    final_note = note_markdown
    stage_errors: list[str] = []
    if not no_llm_summary:
        summary = summarize_note(
            note_markdown,
            provider=llm_provider,
            openai_model=openai_model,
            local_llm_command=local_llm_command,
            codex_model=codex_model,
            codex_profile=codex_profile,
            cli_extra_instructions=llm_cli_extra_instructions,
        )
        if summary:
            final_note = finalize_rewritten_note(summary, note_markdown)
        else:
            message = f"llm: {llm_provider} unavailable or failed"
            detail = get_last_llm_error()
            if detail:
                message = f"{message}: {detail}"
            stage_errors.append(message)
    atomic_write_text(note_path, final_note)
    write_quality_report(folder)
    return RecipeJobResult(folder, note_path, recipe_path, transcript_path, final_note, stage_errors=stage_errors)


def regenerate_recipe_from_transcript(output_folder: str | Path) -> RecipeJobResult:
    folder = Path(output_folder)
    recipe_path = folder / "recipe.json"
    transcript_path = folder / "transcript.json"
    note_path = folder / "note.md"
    transcript = _load_transcript(transcript_path)
    old_recipe = _load_recipe(recipe_path) if recipe_path.exists() else None
    metadata = {
        "source_url": old_recipe.source_url if old_recipe else "",
        "video_title": old_recipe.video_title if old_recipe else folder.name,
        "uploader": old_recipe.uploader if old_recipe else None,
        "recipe_title": old_recipe.title if old_recipe else folder.name,
    }
    if old_recipe is not None:
        for key in ("dish_id", "dish_index", "dish_count", "source_time_ranges", "source_segment_ranges", "creator_name"):
            metadata[key] = getattr(old_recipe, key)
        if old_recipe.source_time_ranges is not None:
            transcript = [segment for segment in transcript if any(
                span["start"] <= segment.start < span["end"] and segment.end <= span["end"]
                for span in old_recipe.source_time_ranges
            )]
            metadata["target_dish_title"] = old_recipe.title
    recipe = extract_recipe_rule_based(transcript, metadata)
    atomic_write_json(recipe_path, _model_dump(recipe))
    final_note = normalize_markdown_image_paths(render_markdown(recipe))
    atomic_write_text(note_path, final_note)
    write_quality_report(folder)
    return RecipeJobResult(folder, note_path, recipe_path, transcript_path, final_note)


def _resolve_screenshot_video(
    folder: Path,
    recipe: Recipe,
    *,
    cookies: str | None,
    video_path: str | Path | None,
    high_resolution: bool = False,
) -> tuple[Path, bool]:
    media_dir = ensure_dir(folder / "media")
    if video_path:
        video = Path(video_path).expanduser()
        if not video.is_file():
            raise FileNotFoundError(f"Video file does not exist: {video}")
        return video, False
    pattern = "cover-video.*" if high_resolution else "video.*"
    existing = next(iter(sorted(media_dir.glob(pattern))), None)
    if existing:
        return existing, False
    if recipe.source_url:
        downloader = download_cover_video if high_resolution else download_lowres_video
        return downloader(recipe.source_url, media_dir, cookies=cookies), True
    raise FileNotFoundError("No source video is available for recapturing screenshots")


def _cleanup_temporary_screenshot_video(video: Path, downloaded: bool, keep_video: bool) -> None:
    if not downloaded or keep_video:
        return
    video.unlink(missing_ok=True)
    try:
        video.parent.rmdir()
    except OSError:
        pass


def _ensure_screenshot_slot(recipe: Recipe, step_index: int) -> None:
    selected = recipe.steps[step_index - 1]
    if selected.screenshot_path:
        return
    saved_count = sum(bool(step.screenshot_path) for step in recipe.steps)
    if saved_count >= MAX_SAVED_STEP_IMAGES:
        raise ValueError(f"每道菜最多保留 {MAX_SAVED_STEP_IMAGES} 张步骤图，请先移除一张再添加。")


def _remove_unreferenced_recipe_image(folder: Path, old_path: Path | None, recipe: Recipe) -> None:
    if not old_path or not old_path.is_file():
        return
    try:
        old_path.relative_to((folder / "images").resolve())
    except ValueError:
        return
    if not any(step.screenshot_path and (folder / step.screenshot_path).resolve() == old_path for step in recipe.steps):
        old_path.unlink(missing_ok=True)


def suggest_step_screenshots(
    output_folder: str | Path,
    step_index: int,
    *,
    cookies: str | None = None,
    video_path: str | Path | None = None,
    keep_video: bool = False,
) -> list[ScreenshotCandidate]:
    folder = Path(output_folder)
    recipe = _load_recipe(folder / "recipe.json")
    if step_index < 1 or step_index > len(recipe.steps):
        raise IndexError("step_index is out of range")
    video, downloaded = _resolve_screenshot_video(folder, recipe, cookies=cookies, video_path=video_path)
    step = recipe.steps[step_index - 1]
    next_start = recipe.steps[step_index].start_time if step_index < len(recipe.steps) else None
    try:
        range_options = {"time_ranges": recipe.source_time_ranges} if recipe.source_time_ranges is not None else {}
        return generate_screenshot_candidates(video, step_candidate_timestamps(step, next_start, **range_options))
    finally:
        _cleanup_temporary_screenshot_video(video, downloaded, keep_video)


def recipe_cover_candidate_timestamps(recipe: Recipe, video_duration: float | None = None) -> list[float]:
    """Build a compact review set from the opening reveal and finished-dish stages."""

    range_options = {"time_ranges": recipe.source_time_ranges} if recipe.source_time_ranges is not None else {}
    timestamps = finished_dish_candidate_timestamps(recipe.steps, video_duration, **range_options)
    opening = [2.0, 4.5, 7.0, 10.0, 15.0]
    if recipe.source_time_ranges is not None:
        opening = [float(span["start"]) + offset for span in recipe.source_time_ranges for offset in (0.0, 2.0, 4.5)
                   if float(span["start"]) + offset < float(span["end"])]
    if video_duration:
        opening = [value for value in opening if value < max(1.0, video_duration - 1.0)]
    timestamps.extend(opening)
    values = sorted({round(max(0.0, value), 2) for value in timestamps})
    if recipe.source_time_ranges is not None:
        values = [value for value in values if any(float(span["start"]) <= value < float(span["end"]) for span in recipe.source_time_ranges)]
    return values[:16]


def suggest_recipe_cover_screenshots(
    output_folder: str | Path,
    *,
    cookies: str | None = None,
    video_path: str | Path | None = None,
    keep_video: bool = False,
) -> list[ScreenshotCandidate]:
    folder = Path(output_folder)
    recipe = _load_recipe(folder / "recipe.json")
    metadata = _load_source_metadata(folder, recipe.source_url)
    duration = float(metadata["duration"]) if metadata.get("duration") else None
    video, downloaded = _resolve_screenshot_video(
        folder, recipe, cookies=cookies, video_path=video_path, high_resolution=True
    )
    try:
        return generate_screenshot_candidates(
            video,
            recipe_cover_candidate_timestamps(recipe, duration),
            optimizer=optimize_cover_screenshot,
        )
    finally:
        _cleanup_temporary_screenshot_video(video, downloaded, keep_video)


def _save_recipe_cover(
    folder: Path,
    content: bytes,
    *,
    timestamp: float | None,
    status: str,
    source_kind: str | None = None,
    source_label: str | None = None,
    source_url: str | None = None,
    source_step_index: int | None = None,
    original_size: dict[str, int] | None = None,
    crop_box: dict[str, int] | None = None,
) -> Path:
    recipe_path = folder / "recipe.json"
    recipe = _load_recipe(recipe_path)
    normalized = optimize_cover_screenshot_content(content)
    cover_path = folder / "images" / "cover.jpg"
    atomic_write_bytes(cover_path, normalized, backup=False)
    recipe.cover_image_path = "images/cover.jpg"
    recipe.cover_image_time = timestamp
    recipe.cover_image_status = status
    recipe.cover_image_score = score_screenshot(normalized)
    recipe.cover_source_kind = source_kind
    recipe.cover_source_label = source_label
    recipe.cover_source_url = source_url
    recipe.cover_source_step_index = source_step_index
    recipe.cover_original_size = original_size
    recipe.cover_crop_box = crop_box
    recipe.cover_selected_at = datetime.now(timezone.utc).isoformat()
    atomic_write_json(recipe_path, _model_dump(recipe))
    return cover_path


def save_recipe_cover_candidate(
    output_folder: str | Path,
    candidate: ScreenshotCandidate,
) -> Path:
    return _save_recipe_cover(
        Path(output_folder),
        candidate.content,
        timestamp=candidate.timestamp,
        status="manual_video",
        source_kind="video_frame",
        source_label="原视频候选帧",
        source_url=_load_recipe(Path(output_folder) / "recipe.json").source_url,
    )


def save_recipe_cover_content(
    output_folder: str | Path,
    content: bytes,
    *,
    timestamp: float | None,
    status: str,
    source_kind: str | None = None,
    source_label: str | None = None,
    source_url: str | None = None,
    source_step_index: int | None = None,
    original_size: dict[str, int] | None = None,
    crop_box: dict[str, int] | None = None,
) -> Path:
    return _save_recipe_cover(
        Path(output_folder),
        content,
        timestamp=timestamp,
        status=status,
        source_kind=source_kind,
        source_label=source_label,
        source_url=source_url,
        source_step_index=source_step_index,
        original_size=original_size,
        crop_box=crop_box,
    )


def save_cropped_recipe_cover(
    output_folder: str | Path,
    content: bytes,
    *,
    timestamp: float | None,
    status: str,
    zoom: float,
    horizontal_position: float,
    vertical_position: float,
) -> Path:
    cropped = crop_screenshot_content(
        content,
        zoom=zoom,
        horizontal_position=horizontal_position,
        vertical_position=vertical_position,
    )
    return _save_recipe_cover(
        Path(output_folder),
        cropped,
        timestamp=timestamp,
        status=status,
    )


def capture_recipe_cover_candidate(
    output_folder: str | Path,
    timestamp: float,
    *,
    cookies: str | None = None,
    video_path: str | Path | None = None,
    keep_video: bool = False,
) -> ScreenshotCandidate:
    folder = Path(output_folder)
    recipe = _load_recipe(folder / "recipe.json")
    video, downloaded = _resolve_screenshot_video(
        folder, recipe, cookies=cookies, video_path=video_path, high_resolution=True
    )
    temporary = folder / "images" / ".cover.candidate.jpg"
    try:
        capture_screenshot_at(video, timestamp, temporary)
        content = optimize_cover_screenshot(temporary)
        return ScreenshotCandidate(
            timestamp=max(0.0, float(timestamp)),
            score=score_screenshot(content),
            content=content,
        )
    finally:
        temporary.unlink(missing_ok=True)
        _cleanup_temporary_screenshot_video(video, downloaded, keep_video)


def save_recipe_cover_from_step(output_folder: str | Path, step_index: int) -> Path:
    folder = Path(output_folder)
    recipe = _load_recipe(folder / "recipe.json")
    if step_index < 1 or step_index > len(recipe.steps):
        raise IndexError("step_index is out of range")
    step = recipe.steps[step_index - 1]
    if not step.screenshot_path:
        raise ValueError("selected step has no screenshot")
    source = (folder / step.screenshot_path).resolve()
    try:
        source.relative_to(folder.resolve())
    except ValueError:
        raise ValueError("step screenshot escapes recipe folder") from None
    if not source.is_file():
        raise FileNotFoundError(f"Step screenshot does not exist: {source}")
    return _save_recipe_cover(
        folder,
        source.read_bytes(),
        timestamp=step.screenshot_time if step.screenshot_time is not None else step.start_time,
        status="manual_step",
        source_kind="step_frame",
        source_label=f"步骤 {step_index} · {step.title}",
        source_url=recipe.source_url,
        source_step_index=step_index,
    )


def save_uploaded_recipe_cover(output_folder: str | Path, content: bytes) -> Path:
    return _save_recipe_cover(
        Path(output_folder),
        content,
        timestamp=None,
        status="uploaded",
        source_kind="upload",
        source_label="上传的真实成品照片",
    )


def recapture_recipe_cover(
    output_folder: str | Path,
    timestamp: float,
    *,
    cookies: str | None = None,
    video_path: str | Path | None = None,
    keep_video: bool = False,
) -> Path:
    candidate = capture_recipe_cover_candidate(
        output_folder,
        timestamp,
        cookies=cookies,
        video_path=video_path,
        keep_video=keep_video,
    )
    return _save_recipe_cover(
        Path(output_folder),
        candidate.content,
        timestamp=candidate.timestamp,
        status="manual_timestamp",
        source_kind="video_frame",
        source_label="原视频精确时间截图",
        source_url=_load_recipe(Path(output_folder) / "recipe.json").source_url,
    )


def mark_recipe_cover_unavailable(output_folder: str | Path) -> None:
    folder = Path(output_folder)
    recipe_path = folder / "recipe.json"
    recipe = _load_recipe(recipe_path)
    cover_path = folder / str(recipe.cover_image_path or "images/cover.jpg")
    recipe.cover_image_path = None
    recipe.cover_image_time = None
    recipe.cover_image_status = "no_suitable"
    recipe.cover_image_score = None
    recipe.cover_source_kind = None
    recipe.cover_source_label = None
    recipe.cover_source_url = None
    recipe.cover_source_step_index = None
    recipe.cover_original_size = None
    recipe.cover_crop_box = None
    recipe.cover_selected_at = None
    atomic_write_json(recipe_path, _model_dump(recipe))
    try:
        cover_path.resolve().relative_to((folder / "images").resolve())
    except ValueError:
        return
    cover_path.unlink(missing_ok=True)


def save_step_screenshot_candidate(
    output_folder: str | Path,
    step_index: int,
    candidate: ScreenshotCandidate,
) -> Path:
    folder = Path(output_folder)
    recipe_path = folder / "recipe.json"
    recipe = _load_recipe(recipe_path)
    if step_index < 1 or step_index > len(recipe.steps):
        raise IndexError("step_index is out of range")
    _ensure_screenshot_slot(recipe, step_index)
    image_path = folder / "images" / f"step_{step_index:02d}.jpg"
    atomic_write_bytes(image_path, optimize_screenshot_content(candidate.content), backup=False)
    step = recipe.steps[step_index - 1]
    old_path = (folder / step.screenshot_path).resolve() if step.screenshot_path else None
    step.screenshot_path = f"images/{image_path.name}"
    step.screenshot_time = candidate.timestamp
    step.screenshot_status = "manual"
    step.screenshot_score = candidate.score
    atomic_write_json(recipe_path, _model_dump(recipe))
    regenerate_note_from_recipe(folder)
    _remove_unreferenced_recipe_image(folder, old_path, recipe)
    return image_path


def save_uploaded_step_screenshot(
    output_folder: str | Path,
    step_index: int,
    content: bytes,
) -> Path:
    normalized = optimize_screenshot_content(content)
    return save_step_screenshot_candidate(
        output_folder,
        step_index,
        ScreenshotCandidate(timestamp=None, score=score_screenshot(normalized), content=normalized),
    )


def clear_step_screenshot(output_folder: str | Path, step_index: int) -> None:
    folder = Path(output_folder)
    recipe_path = folder / "recipe.json"
    recipe = _load_recipe(recipe_path)
    if step_index < 1 or step_index > len(recipe.steps):
        raise IndexError("step_index is out of range")
    step = recipe.steps[step_index - 1]
    old_path = (folder / step.screenshot_path).resolve() if step.screenshot_path else None
    step.screenshot_path = None
    step.screenshot_time = None
    step.screenshot_status = "none"
    step.screenshot_score = None
    atomic_write_json(recipe_path, _model_dump(recipe))
    regenerate_note_from_recipe(folder)
    _remove_unreferenced_recipe_image(folder, old_path, recipe)


def recapture_step_screenshot(
    output_folder: str | Path,
    step_index: int,
    timestamp: float,
    cookies: str | None = None,
    video_path: str | Path | None = None,
    keep_video: bool = False,
) -> Path:
    folder = Path(output_folder)
    recipe_path = folder / "recipe.json"
    recipe = _load_recipe(recipe_path)
    if step_index < 1 or step_index > len(recipe.steps):
        raise IndexError("step_index is out of range")

    _ensure_screenshot_slot(recipe, step_index)
    video, downloaded = _resolve_screenshot_video(folder, recipe, cookies=cookies, video_path=video_path)
    try:
        image_path = folder / "images" / f"step_{step_index:02d}.jpg"
        temporary_image = image_path.with_name(f".{image_path.stem}.capture.jpg")
        try:
            capture_screenshot_at(video, timestamp, temporary_image)
            normalized = optimize_screenshot(temporary_image)
        finally:
            temporary_image.unlink(missing_ok=True)
        atomic_write_bytes(image_path, normalized, backup=False)
        step = recipe.steps[step_index - 1]
        old_path = (folder / step.screenshot_path).resolve() if step.screenshot_path else None
        step.screenshot_path = f"images/{image_path.name}"
        step.screenshot_time = timestamp
        step.screenshot_status = "manual"
        step.screenshot_score = score_screenshot(image_path.read_bytes())
        atomic_write_json(recipe_path, _model_dump(recipe))
        regenerate_note_from_recipe(folder)
        _remove_unreferenced_recipe_image(folder, old_path, recipe)
        return image_path
    finally:
        _cleanup_temporary_screenshot_video(video, downloaded, keep_video)
