from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from .creator_lists import save_creator_list
from .creator_paths import creator_directory
from .data_paths import creators_dir, data_root, ensure_data_layout
from .history import find_history_by_url, find_history_record_by_url, is_raw_output
from . import douyin, link_only, local_video
from .video_sources import resolve_video_url
from .dish_recognition import identify_dishes
from .downloader import (
    crawl_creator_videos, download_audio, download_cover_video, download_lowres_video,
    download_subtitles, fetch_video_info,
)
from .llm import finalize_rewritten_note, get_last_llm_error, normalize_markdown_image_paths, summarize_note
from .markdown_writer import render_markdown
from .output_layout import source_output_folder
from .quality import write_quality_report
from .recipe_extractor import Recipe, extract_recipe_rule_based, extract_recipe_with_llm
from .screenshot import (
    MAX_SAVED_STEP_IMAGES, ScreenshotCandidate, capture_screenshot_at, crop_screenshot_content,
    capture_finished_dish_cover, capture_step_screenshots, generate_screenshot_candidates,
    optimize_screenshot, optimize_cover_screenshot, optimize_cover_screenshot_content,
    optimize_screenshot_content, score_screenshot, finished_dish_candidate_timestamps,
    step_candidate_timestamps,
)
from .storage import atomic_write_bytes, atomic_write_json, atomic_write_text
from .subtitle import parse_subtitle_file
from .transcriber import transcribe_audio
from .utils import ensure_dir
from . import pipeline_batch, pipeline_capture, pipeline_generation
from .pipeline_state import (
    LogCallback, RecipeJobOptions, RecipeJobResult, RawJobResult, PipelineTarget, BatchJobOptions,
    BatchJobItemResult, BatchJobResult, CreatorArchiveResult, PipelineStageError, _emit, _now,
    _model_dump, _model_validate_recipe, _model_validate_segment, _write_job, _load_recipe,
    _load_transcript, _usable_transcript, _stable_video_identity, _llm_extraction_enabled,
    _validate_generated_artifacts, _has_step_images, _has_existing_step_images,
    _recipe_output_meets_requirements, _read_json_object, _ensure_job_stages, _set_job_stage,
    _load_source_metadata, _dish_plan_fingerprint, _check_link_only, StageCallback,
)
from .pipeline_batch import _recipe_options, _batch_options_snapshot


def capture_raw_material(
    options: RecipeJobOptions, log: LogCallback | None = None, *, preserve_media: bool = False,
) -> RawJobResult:
    options = replace(options, url=resolve_video_url(options.url))
    with douyin.workspace(options.url) as video:
        return _capture(options, log, preserve_media, video)


def _capture(options, log, preserve_media, video):
    return pipeline_capture.capture_raw_material(
        options, log, preserve_media=preserve_media, fetch_video_info=fetch_video_info,
        download_subtitles=download_subtitles, download_audio=download_audio,
        parse_subtitle_file=parse_subtitle_file, transcribe_audio=transcribe_audio, prepared_video=video,
    )


def generate_recipe_from_raw(
    output_folder: str | Path, options: RecipeJobOptions, log: LogCallback | None = None,
    *, prepared_video: Path | None = None,
) -> RecipeJobResult:
    def load_video(url, media_dir, cookies=None):
        if url.startswith("local-video://"):
            return local_video.stored_path(url)
        if prepared_video is not None and url == options.url:
            return prepared_video
        if url == options.url and (saved := douyin.saved_video(media_dir.parent, url)):
            return saved
        return download_lowres_video(url, media_dir, cookies=cookies)

    services = pipeline_generation.GenerationServices(
        identify_dishes=identify_dishes, extract_recipe_with_llm=extract_recipe_with_llm,
        download_lowres_video=load_video, capture_step_screenshots=capture_step_screenshots,
        capture_finished_dish_cover=capture_finished_dish_cover,
    )
    return pipeline_generation.generate_recipe_from_raw(services, output_folder, options, log)


def run_batch(options: BatchJobOptions, log: LogCallback | None = None) -> BatchJobResult:
    return pipeline_batch.run_batch(_process_batch_url, options, log)


def generate_recipe_note(
    options: RecipeJobOptions, log: LogCallback | None = None, *,
    stage_callback: StageCallback | None = None,
) -> RecipeJobResult:
    options = replace(options, url=resolve_video_url(options.url))
    _check_link_only(options)
    existing = find_history_record_by_url(options.out, options.url)
    if existing is not None and is_raw_output(existing.output_folder):
        _emit(log, f"复用已有字幕和来源：{existing.output_folder}")
        if stage_callback:
            stage_callback("raw", "done", existing.output_folder, None)
            stage_callback("recipe", "running", existing.output_folder, None)
        return generate_recipe_from_raw(existing.output_folder, options, log=log)
    with douyin.workspace(options.url) as video:
        raw = _capture(options, log, options.keep_media, video)
        if stage_callback:
            stage_callback("raw", "done", raw.output_folder, None)
            stage_callback("recipe", "running", raw.output_folder, None)
        return generate_recipe_from_raw(raw.output_folder, options, log=log, prepared_video=video)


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
    save_creator_list(
        creator_dir,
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
    folder = source_output_folder(output_folder) if output_folder else None
    history_checked = False
    try:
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
        if folder is None and options.skip_existing:
            existing = find_history_record_by_url(options.out, url)
            folder = existing.output_folder if existing else None
        history_checked = True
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

        if options.skip_existing:
            from .review_policy import reviewed_source_outcome
            outcome = reviewed_source_outcome(Path(folder))
            if outcome in {"non_recipe", "technique"}:
                notify("recipe", "skipped", folder)
                return BatchJobItemResult(url=url, status=outcome, output_folder=folder)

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
        if folder is None and history_checked:
            try:
                recovered = find_history_record_by_url(options.out, url)
                folder = recovered.output_folder if recovered else None
            except OSError as lookup_error:
                _emit(log, f"Could not locate partial output: {lookup_error}")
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
