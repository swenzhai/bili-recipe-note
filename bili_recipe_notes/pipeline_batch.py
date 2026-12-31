from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import Callable
from .batch_queue import create_batch_state, load_batch_state, save_batch_state, selectable_items
from . import index_queue, link_only
from .output_layout import iter_dish_output_folders
from .storage import FileLockTimeout
from .video_sources import resolve_video_url
from .pipeline_state import (
    LogCallback, RecipeJobOptions, BatchJobOptions, BatchJobItemResult, BatchJobResult, _emit, _now,
    _recipe_output_meets_requirements,
)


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
        prepared_generation=(options.prepared_generations or {}).get(url),
    )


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


def _exclude_known_non_recipe_sources(state, store) -> int:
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


def _index_batch_outputs(store, items: list[BatchJobItemResult], log: LogCallback | None) -> None:
    """Queue final paths explicitly, including renamed outputs and custom libraries."""
    if store is None:
        return
    names = {}
    for item in items:
        if item.status not in {"done", "skipped", "failed"} or not item.output_folder:
            continue
        try:
            folder = Path(item.output_folder).resolve()
            relative = folder.relative_to(store.out_dir)
            if not relative.parts or any(part.startswith(".") for part in relative.parts):
                continue
            # A failed multi-dish video can still have independently completed dishes.
            if (folder / "recipe.json").is_file() or any(
                (child / "recipe.json").is_file() for child in iter_dish_output_folders(folder)
            ):
                names[relative.as_posix()] = None
        except (OSError, ValueError) as exc:
            _emit(log, f"无法定位菜谱索引目录 {item.output_folder}，请检查输出路径：{exc}")
    if not names:
        return
    try:
        with store._write_connection() as connection:
            for name in names:
                index_queue.enqueue(connection, name)
    except Exception as exc:
        logging.getLogger(__name__).exception("Could not enqueue generated recipes")
        _emit(log, f"菜谱已保存，索引排队失败，下次全量检查时补录：{exc}")
        return
    # Generation is already durable. A competing indexer or a bad input must
    # leave the work in the queue without changing any item's generation status.
    try:
        result = store.index_recipes(pending_only=True, priority_folder=next(iter(names)), wait_for_lock=False)
        if result.get("errors"):
            _emit(log, "部分菜谱索引暂未更新，后台将自动重试。")
    except FileLockTimeout:
        _emit(log, "索引正在使用中，已排队等待后台更新。")
    except Exception as exc:
        logging.getLogger(__name__).exception("Could not refresh generated recipes")
        _emit(log, f"菜谱已保存，索引暂未更新，后台将自动重试：{exc}")


def _run_persistent_batch(process: Callable, options: BatchJobOptions, log: LogCallback | None = None) -> BatchJobResult:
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
    failures = {}
    for item in selectable_items(state, options.resume_mode, options.target_stage):
        try:
            item.url = resolve_video_url(item.url)
        except ValueError as exc:
            item.status = item.stages["raw"].status = "failed"
            item.error = item.stages["raw"].error = str(exc)
            item.finished_at = item.stages["raw"].finished_at = _now()
            failures[item.url] = str(exc)
            _emit(log, f"{item.url} 解析失败，{exc}")
    unique = {}
    for item in state.items:
        if item.url not in unique or item.output_folder:
            unique[item.url] = item
    state.items = list(unique.values())
    source_store = _batch_source_store(options)
    excluded = _exclude_known_non_recipe_sources(state, source_store)
    if excluded:
        _emit(log, f"Skipped {excluded} source(s) already classified as non-recipe or cooking-technique material.")
    save_batch_state(state)

    items_to_process = selectable_items(state, options.resume_mode, options.target_stage)
    results = [BatchJobItemResult(url=url, status="failed", error=error) for url, error in failures.items()]
    for idx, item in enumerate(items_to_process, start=1):
        if item.url in failures:
            continue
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

        result = process(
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
    if options.target_stage == "recipe":
        _index_batch_outputs(source_store, results, log)
    return BatchJobResult(items=results)


def run_batch(process: Callable, options: BatchJobOptions, log: LogCallback | None = None) -> BatchJobResult:
    if options.batch_id:
        return _run_persistent_batch(process, options, log=log)

    seen: set[str] = set()
    urls = []
    items: list[BatchJobItemResult] = []
    for url in options.urls:
        try:
            cleaned = resolve_video_url(url.strip())
        except ValueError as exc:
            items.append(BatchJobItemResult(url=url, status="failed", error=str(exc)))
            continue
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
        items.append(process(options, url, log=log))
    if options.target_stage == "recipe":
        _index_batch_outputs(source_store, items, log)
    return BatchJobResult(items=items)
