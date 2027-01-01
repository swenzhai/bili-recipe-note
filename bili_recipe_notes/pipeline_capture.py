from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable
from . import douyin, local_video, video_ocr
from .video_sources import managed_source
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
    prepared_video: Path | None = None,
) -> RawJobResult:
    """Fetch metadata and create a durable transcript without generating a recipe."""
    _check_link_only(options)
    folder: Path | None = None
    media_dir: Path | None = None
    stage_errors: list[str] = []
    collection_author = None
    transcript_rows = None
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
            source = managed_source(options.url)
            if source and source.platform == "local":
                prepared_video = local_video.stored_path(source.url)
                info = local_video.info(prepared_video)
            elif source and prepared_video is not None:
                from .creator_lists import checked_collection_author
                info = douyin.download(options.url, prepared_video)
                collection_author = checked_collection_author(info, source.url)
                if collection_author:
                    info = {**info, "uploader": collection_author}
            else:
                info = fetch_video_info(options.url, cookies=options.cookies)
        except Exception as exc:  # noqa: BLE001
            raise PipelineStageError("fetch_info", str(exc)) from exc

        title = info.get("title") or "untitled"
        bvid, cid, part_id, part_label = _stable_video_identity(info, options.url)
        video_id = f"{source.platform}-{source.video_id}" if source else bvid
        folder_name = build_output_folder_name(
            title="待整理",
            uploader=info.get("uploader"),
            video_id=video_id,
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
        media_dir = prepared_video.parent if prepared_video is not None else ensure_dir(folder / "media")
        if prepared_video is not None and options.keep_media and source.platform == "douyin":
            shutil.copyfile(prepared_video, ensure_dir(folder / "media") / "video.mp4")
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
            "platform": source.platform if source else "bilibili",
            "video_id": source.video_id if source else bvid,
            "video_title": title,
            "uploader": info.get("uploader"),
            "creator_name": options.creator_name or info.get("uploader"),
            "creator_uid": creator_uid(info),
            "duration": info.get("duration"),
        }
        if collection_author and prepared_video is not None:
            from .file_cache import file_sha256
            metadata["video_sha256"] = file_sha256(prepared_video)
        if not source:
            metadata.update(bvid=bvid, cid=cid, part_id=part_id, part_label=part_label)
        job.update(
            {
                "title": title,
                **metadata,
                "output_folder": str(folder),
            }
        )
        _write_job(folder, job)

        transcript: list[TranscriptSegment] = []
        subtitle_files: list[Path] = []
        try:
            if prepared_video is not None:
                transcript = _usable_transcript([TranscriptSegment(**cue) for cue in info.get("captions", [])])
            else:
                _emit(log, "Downloading subtitles...")
                subtitle_files = download_subtitles(
                    options.url, media_dir, language=options.language, cookies=options.cookies,
                )
        except Exception as exc:
            stage_errors.append(f"subtitle: {exc}")
            _emit(log, f"Subtitle download failed, fallback to whisper transcription: {exc}")

        for subtitle_file in subtitle_files:
            try:
                transcript = _usable_transcript(parse_subtitle_file(subtitle_file))
                if transcript:
                    _emit(log, "Using subtitle path.")
                    break
            except Exception as exc:  # noqa: BLE001
                stage_errors.append(f"subtitle_parse: {subtitle_file}: {exc}")
                _emit(log, f"Subtitle parse failed {subtitle_file}: {exc}")

        transcript_source = "subtitle"
        if prepared_video is not None:
            transcript = video_ocr.meaningful_segments(transcript)
        if not transcript and info.get("has_audio", True):
            transcript_source = "whisper"
            _emit(log, "No subtitles found, fallback to whisper transcription.")
            try:
                audio = prepared_video or download_audio(options.url, media_dir, cookies=options.cookies)
                transcript = _usable_transcript(
                    transcribe_audio(audio, model_size=options.whisper_model, language=options.language)
                )
            except Exception as exc:  # noqa: BLE001
                if prepared_video is None:
                    raise PipelineStageError("transcribe_audio", str(exc)) from exc
                stage_errors.append(f"transcribe_audio: {exc}")
        if prepared_video is not None:
            transcript = video_ocr.meaningful_segments(transcript)
            if not transcript:
                _emit(log, "没有可用的口播或字幕，正在识别视频画面文字…")
                transcript_source = "ocr"
                try:
                    transcript = video_ocr.read_captions(prepared_video, info["duration"])
                except Exception as exc:
                    raise PipelineStageError("video_ocr", str(exc)) from exc
                if not transcript:
                    raise PipelineStageError("video_ocr", "未识别到可用字幕、口播或画面文字，请人工确认")
            elif collection_author and transcript_source == "whisper":
                _emit(log, "正在补读合集画面字幕，保留口播原文和画面时间…")
                try:
                    captions = video_ocr.read_captions(prepared_video, info["duration"], supplement=True)
                    rows = video_ocr.combine_captions(transcript, captions)
                    if any("screen" in row for row in rows):
                        transcript_rows = rows
                        transcript_source = "whisper+ocr"
                except Exception as exc:  # Preserve a usable transcript if optional screen reading fails.
                    stage_errors.append(f"screen_captions: {exc}")
                    _emit(log, "画面字幕补读失败，已保留口播转写，请重点核对画面。")
            metadata["transcript_source"] = job["transcript_source"] = transcript_source
        if not transcript:
            raise PipelineStageError("transcribe_audio", "transcription produced no usable text")

        source_path = folder / "source.json"
        transcript_path = folder / "transcript.json"
        _emit(log, "Writing raw source and transcript...")
        atomic_write_json(source_path, metadata)
        atomic_write_json(transcript_path, transcript_rows or [_model_dump(segment) for segment in transcript])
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
        if media_dir is not None and prepared_video is None and not preserve_media:
            shutil.rmtree(media_dir, ignore_errors=True)
