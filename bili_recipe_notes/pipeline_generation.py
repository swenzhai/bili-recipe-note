from __future__ import annotations

import re
import shutil
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable
from .history import is_complete_output
from .dish_recognition import transcript_for_dish, dish_source_ranges, validate_dish_plan
from .llm import normalize_markdown_image_paths
from .markdown_writer import render_markdown
from .output_folders import rename_completed_output_folder
from .quality import write_quality_report
from .recipe_extractor import Recipe, TranscriptSegment, extract_recipe_rule_based
from .recipe_review import create_recipe_review
from .storage import atomic_write_json, atomic_write_text, read_json
from .utils import ensure_dir
from .pipeline_state import (
    LogCallback, RecipeJobOptions, RecipeJobResult, PipelineStageError, _emit, _now, _model_dump,
    _write_job, _load_recipe, _load_transcript, _usable_transcript, _llm_extraction_enabled,
    _validate_generated_artifacts, _has_step_images, _has_existing_step_images,
    _recipe_output_meets_requirements, _read_json_object, _ensure_job_stages, _set_job_stage,
    _load_source_metadata, _dish_plan_fingerprint,
)


@dataclass(frozen=True)
class GenerationServices:
    identify_dishes: Callable
    extract_recipe_with_llm: Callable
    download_lowres_video: Callable
    capture_step_screenshots: Callable
    capture_finished_dish_cover: Callable | None


def _checked_generation(folder, metadata, transcript, dishes, model):
    from .file_cache import file_sha256
    from .source_recovery import _build_plan, _digest

    if (not isinstance(model, str) or not model.strip() or len(model) > 100 or not isinstance(dishes, list)
            or not dishes or not metadata.get('source_url') or metadata.get('dish_id')
            or metadata.get('source_time_ranges') or folder.parent.name == 'dishes'):
        raise ValueError('请提供完整视频来源、抽取模型和分菜内容')
    plan, contents = _build_plan(dishes, transcript, metadata)
    for entry, content in zip(plan['dishes'], contents):
        for _, _, indices in content['steps']:
            if not any(span['start_index'] <= indices[0] <= indices[-1] <= span['end_index']
                       for span in entry['segment_ranges']):
                raise ValueError('制作步骤不能跨越分菜片段')
    review = folder / 'recipe.ai-review.json'
    value = {'source_url': metadata['source_url'], 'model': model, 'dishes': deepcopy(dishes)}
    value['fingerprint'] = _digest([value, metadata, _dish_plan_fingerprint(transcript, metadata),
                                    file_sha256(review) if review.is_file() else None])
    return value, plan, contents


def prepare_generation(folder: Path, dishes: list[dict], *, model: str) -> dict:
    """Bind externally prepared AI extraction to a captured, ungenerated source.

    Uses the same per-line and dish-boundary checks as source recovery. This
    prepares input only. The ordinary generation worker still creates the
    first recipe, screenshots, note, quality report and index entries.
    """
    from .source_recovery import _check_source

    folder = Path(folder).absolute()
    if folder.resolve() != folder or not (folder / 'source.json').is_file():
        raise ValueError('请使用已完成采集的原始来源目录')
    _check_source(folder)
    metadata = _load_source_metadata(folder)
    transcript = _load_transcript(folder / 'transcript.json')
    return _checked_generation(folder, metadata, transcript, dishes, model)[0]


def _prepared_services(services, folder, options, metadata, transcript, existing):
    from .source_recovery import _check_source, _recipe

    supplied = options.prepared_generation
    if not supplied or not _llm_extraction_enabled(options):
        raise ValueError('需启用文本抽取并提供有效的预抽取内容')
    if not (folder / 'dishes').exists():
        _check_source(folder)
    current, plan, contents = _checked_generation(folder, metadata, transcript,
                                                   supplied.get('dishes'), supplied.get('model'))
    if (current != supplied or current['source_url'] != options.url
            or (options.codex_model and options.codex_model != current['model'])):
        raise ValueError('来源、审核、模型或预先抽取的菜谱已改变，请重新核对')
    if existing.get('status') == 'identified':
        def scopes(value):
            return [(d['dish_id'], d['title'], d['segment_ranges']) for d in value['dishes']]
        if scopes(plan) != scopes(existing):
            raise ValueError('预先抽取的内容与原分菜范围不一致，已保留原计划')
        if existing.get('prepared_fingerprint', current['fingerprint']) != current['fingerprint']:
            raise ValueError('已保存的预抽取内容与本次不同，请检查原计划')
    plan['extraction_model'] = current['model']
    plan['prepared_fingerprint'] = current['fingerprint']
    return replace(services, identify_dishes=lambda *args, **kw: plan,
                   extract_recipe_with_llm=lambda scoped, source, **kw:
                       _recipe(contents[source['dish_index'] - 1], transcript, source))


def _generate_single_recipe_from_raw(
    services: GenerationServices,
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
                recipe = services.extract_recipe_with_llm(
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
                video = video_loader() if video_loader else services.download_lowres_video(source_url, media_dir, cookies=options.cookies)
                range_options = {"time_ranges": recipe.source_time_ranges} if recipe.source_time_ranges is not None else {}
                services.capture_step_screenshots(video, recipe.steps, folder / "images", max_images=options.max_step_images, **range_options)
                cover = services.capture_finished_dish_cover and services.capture_finished_dish_cover(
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
    services: GenerationServices,
    output_folder: str | Path,
    options: RecipeJobOptions,
    log: LogCallback | None = None,
) -> RecipeJobResult:
    """Discover dishes, then generate independently with durable per-dish progress."""
    folder = Path(output_folder)
    metadata = _load_source_metadata(folder, options.url)
    if options.prepared_generation is not None and not _llm_extraction_enabled(options):
        raise PipelineStageError('identify_dishes', '使用预抽取内容时需要启用文本抽取')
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
        return _generate_single_recipe_from_raw(services, folder, options, log=log)
    # Existing generated recipes are not silently split on an upgrade/retry.
    if (folder / "recipe.json").is_file() and not plan_path.exists():
        return _generate_single_recipe_from_raw(services, folder, options, log=log)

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
        if options.prepared_generation is not None:
            try:
                services = _prepared_services(services, folder, options, metadata, transcript, plan)
            except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
                raise PipelineStageError("identify_dishes", f"预先抽取内容校验失败：{exc}") from exc
            _emit(log, f"已核对预先抽取的字幕引用和分菜范围（{options.prepared_generation['model']}）。")
        if plan and plan.get("input_fingerprint") != fingerprint and (folder / "dishes").exists():
            raise PipelineStageError("identify_dishes", "字幕或识别规则已变化；已生成的分菜结果保留，请在新的输出中重新识别。")
        if not plan or plan.get("status") != "identified" or plan.get("input_fingerprint") != fingerprint:
            _emit(log, "正在识别字幕中独立制作的菜品及各自片段…")
            plan = services.identify_dishes(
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
                services,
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
                video = services.download_lowres_video(str(metadata.get("source_url") or options.url), ensure_dir(media_dir), cookies=options.cookies)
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
                    services,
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
