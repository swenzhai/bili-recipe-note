from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable
from .creator_paths import creator_directory, creator_uid
from .data_paths import data_root, ensure_data_layout
from .output_layout import iter_source_output_folders
from .recipe_extractor import TranscriptSegment
from .storage import atomic_write_json
from .utils import build_output_folder_name, ensure_dir
from .pipeline_state import (
    LogCallback, RecipeJobOptions, RawJobResult, PipelineStageError, _emit, _now, _model_dump,
    _write_job, _usable_transcript, _stable_video_identity, _read_json_object, _ensure_job_stages,
    _set_job_stage, _check_link_only,
)


def capture_raw_material(
    options: RecipeJobOptions,
    log: LogCallback | None = None,
    *,
    preserve_media: bool,
    fetch_video_info: Callable,
    download_subtitles: Callable,
    download_audio: Callable,
    parse_subtitle_file: Callable,
    transcribe_audio: Callable,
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
