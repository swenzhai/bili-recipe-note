"""UI-independent adapters for durable acquisition and recipe background jobs."""
from __future__ import annotations

from dataclasses import asdict, fields
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from .link_only import canonical_video_urls, restore_queue_items

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from . import ai_review_runner as reviews
from . import batch_runner as generation
from . import dish_info_runner as introductions
from . import frame_selection_runner as frames
from . import local_video, task_history
from .batch_queue import create_batch_state, list_batch_states, load_batch_state, save_batch_state, selectable_items
from .creator_lists import douyin_guide
from .data_paths import creators_dir, resolve_stored_path, state_dir
from .file_cache import file_fingerprint, file_sha256, fingerprint_is_stable
from .mobile_sync import normalize_source_url
from .pipeline import BatchJobOptions
from .reading_review import reading_candidates
from .storage import read_json

KINDS = {"full-refresh": "完整更新数据库", "generation": "采集与生成", "review": "AI 菜谱审核", "frames": "AI 菜品选图", "dish-info": "菜品介绍", "creators": "UP 主链接更新", "settings": "数据与知识库"}
LLM_KEYS = {"provider", "openai_model", "local_llm_command", "codex_model", "codex_profile", "cli_extra_instructions"}
GEN_KEYS = {f.name for f in fields(BatchJobOptions)} - {"urls", "out", "cookies", "batch_id", "resume_mode", "source_database_path"}


class StartTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["generation", "review", "frames", "dish-info"]
    recipe_ids: list[str] | None = Field(default=None, max_length=10000)
    limit: int = Field(default=10, ge=0, le=10000)
    run_limit: int = Field(default=0, ge=0, le=10000, strict=True)
    only_pending: StrictBool = True
    options: dict = Field(default_factory=dict)
    urls: list[str] = Field(default_factory=list, max_length=10000)
    target_stage: Literal["raw", "recipe"] = "recipe"
    create_only: StrictBool = False
    creator_name: str | None = Field(default=None, max_length=200)


class TaskAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    use_current_config: StrictBool = False
    options: dict = Field(default_factory=dict)
    target_stage: Literal["raw", "recipe"] | None = None
    run_limit: int | None = Field(default=None, ge=0, le=10000, strict=True)


class FullRefresh(BaseModel):
    model_config = ConfigDict(extra="forbid")
    urls: list[str] | None = Field(default=None, min_length=1, max_length=10000)


class RefreshCreator(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=2000)


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp
    except (TypeError, ValueError):
        return None


def _duration(state: dict) -> float | None:
    runs = state.get("runs") or []
    if runs:
        now = datetime.now(timezone.utc)
        return sum(max(0, ((_stamp(run.get("finished_at")) or now) - start).total_seconds())
                   for run in runs if (start := _stamp(run.get("started_at"))))
    start = _stamp(state.get("started_at"))
    if not start:
        return None
    end = _stamp(state.get("finished_at")) or _stamp(state.get("paused_at")) or datetime.now(timezone.utc)
    return max(0, (end - start).total_seconds() - float(state.get("paused_seconds") or 0))


def _tail(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        return ""
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - 20000))
        return handle.read().decode("utf-8", errors="replace")


def _public_options(options: dict) -> dict:
    return {key: value for key, value in options.items()
            if key not in {"cookies", "run_token", "source_database_path", "prepared_generations"}}


def summarize(kind: str, state: dict, *, detail: bool = False, log: str = "") -> dict:
    items = state.get("items") or []
    completed = sum(item.get("status") == "completed" for item in items)
    not_found = sum(item.get("status") == "not_found" for item in items)
    needs_review = sum(item.get("status") == "needs_review" for item in items)
    failed = sum(item.get("status") == "failed" for item in items)
    skipped = sum(item.get("status") in {"skipped", "non_recipe", "technique", "uncertain"} for item in items)
    total, processed = len(items), completed + not_found + needs_review + failed + skipped
    pending = sum(item.get("status") == "pending" for item in items)
    run_limit = state.get("run_limit", 0)
    run_processed = state.get("run_processed", 0)
    active = bool(state.get("active"))
    status = str(state.get("status") or "pending")
    if active and state.get("stop_requested"):
        status = "pausing"
    elapsed = _duration(state)
    eta = elapsed / processed * (total - processed) if active and elapsed and processed else None
    scoped_retry = kind == "frames" and state.get("run_scope") == "not_found"
    if kind in {"review", "frames", "dish-info"} and (run_limit or scoped_retry):
        run = (state.get("runs") or [{}])[-1]
        start = _stamp(run.get("started_at"))
        run_elapsed = max(0, (datetime.now(timezone.utc) - start).total_seconds()) if start else None
        remaining = len(state.get("run_targets", [])) if scoped_retry else total - processed
        if run_limit:
            remaining = min(remaining, max(0, run_limit - run_processed))
        eta = run_elapsed / run_processed * remaining if active and run_elapsed and run_processed else None
    options = state.get("options") or {"provider": state.get("provider"), **state.get("llm_options", {})}
    if kind == "frames" and options.get("backend") == "flux" and active:
        durations = []
        for item in items:
            if item.get("status") != "needs_review":
                continue
            start, end = _stamp(item.get("started_at")), _stamp(item.get("finished_at"))
            if start and end:
                durations.append(max(1, (end-start).total_seconds()))
        remaining = sum(item.get("status") in {"pending", "running"} for item in items)
        if run_limit:
            remaining = min(remaining, max(0, run_limit-run_processed))
        eta = remaining * (sum(durations)/len(durations) if durations else 90)
    resumable = any(item.get("status") in {"pending", "running"}
                    and not (scoped_retry and item.get("folder") in state.get("run_targets", [])) for item in items)
    title = 'AI 整理口播稿' if state.get('reading') else KINDS[kind]
    if kind == "review" and state.get("kitchen_finalize"):
        title = "AI 整理做法并检查"
        options = {**options, "kitchen_finalize": True, "check_images": state.get("check_images", False),
                   "workers": state.get("workers", 1)}
    if kind == 'review' and state.get('cover_review'):
        title = 'AI 核对现有封面'
    if kind == 'review' and state.get('cooking_review'):
        title = 'AI 核对能否照做'
    if kind == 'review' and state.get('correction_review'):
        title = 'AI 逐项纠正'
    result = {"id": state["batch_id"], "kind": kind, "title": "AI 生成示意封面" if kind == "frames" and options.get("backend") == "flux" else title, "status": status,
              "total": total, "processed": processed, "completed": completed, "failed": failed,
              "skipped": skipped, "not_found": not_found, "needs_review": needs_review,
              "pending": pending, "run_limit": run_limit, "run_processed": run_processed,
              "run_scope": state.get("run_scope", "pending"),
              "progress": processed / total if total else 1.0,
              "current": state.get("current_folder") or state.get("current"),
              "current_progress": state.get("current_progress"), "elapsed_seconds": elapsed,
              "eta_seconds": eta,
              "updated_at": state.get("updated_at") or state.get("created_at"),
              "can_pause": active and kind != "creators" and status != "pausing",
              "can_resume": not active and (resumable or (status == "paused" and kind != "frames")),
              "can_retry": not active and failed > 0,
              "can_retry_not_found": kind == "frames" and not active and (not_found > 0 or (scoped_retry and bool(state.get("run_targets")))),
              "error": state.get("error"), "pause_reason": state.get("pause_reason"),
              "already_running": bool(state.get("already_running"))}
    if kind == "review" and state.get("kitchen_finalize"):
        result["kitchen"] = {
            "ready": sum(item.get("cooking_verdict") == "ready" for item in items),
            "reference": sum(item.get("cooking_verdict") == "reference" for item in items),
            "corrected": sum(len(item.get("corrected_items", [])) for item in items),
            "pending": sum(bool(item.get("needs_confirmation")) for item in items),
        }
    if detail:
        result.update(items=items, log=log, options=_public_options(options))
        if kind == "dish-info":
            result["options"]["web_search"] = state.get("web_search", False)
    return result


def _saved_generation_options(ctx, state):
    options = dict(state.options)
    request = generation.background_request_path(state.batch_id, ctx.store.project_root)
    if request.is_file() and not request.is_symlink():
        raw = read_json(request, expected_type=dict).get("options", {})
        if raw.get("batch_id") == state.batch_id and resolve_stored_path(raw.get("out") or ctx.config().out_dir, ctx.store.project_root) == Path(ctx.config().out_dir).resolve():
            options.update({key: value for key, value in raw.items() if key in GEN_KEYS})
    return options


def _generation_state(ctx, state, *, detail=False, outcomes=None) -> dict:
    from .output_layout import load_dish_plan, source_output_folder
    runtime = generation.get_background_batch_status(state.batch_id, ctx.store.project_root)
    options = _saved_generation_options(ctx, state)
    stage = options.get("target_stage", "recipe")
    items = []
    for item in state.items:
        value = asdict(item) if detail else {"url": item.url}
        outcome = None
        if item.output_folder and item.status == "failed" and (item.error or "").startswith(("identify_dishes:", "extract_recipe_llm:")):
            from .review_policy import reviewed_source_outcome
            folder = resolve_stored_path(item.output_folder, ctx.store.project_root)
            if folder.is_relative_to(ctx.root):
                outcome = reviewed_source_outcome(folder)
        if outcome:
            value.update(status=outcome, error=None)
        elif item.status in {"skipped", "non_recipe", "technique", "uncertain"}:
            value["status"] = item.status
        elif item.stages[stage].status == "done" or item.status == "done":
            value["status"] = "completed"
        elif item.status == "failed" or item.stages[stage].status == "failed":
            value["status"] = "failed"
        else:
            value["status"] = "running" if item.status in {"running", "raw_running", "recipe_running"} else "pending"
        if detail and item.output_folder:
            folder = source_output_folder(resolve_stored_path(item.output_folder, ctx.store.project_root))
            if folder.is_relative_to(ctx.root):
                try:
                    plan = load_dish_plan(folder)
                    if plan and len(plan["dishes"]) > 1:
                        value["dish_count"] = len(plan["dishes"])
                        value["completed_dish_count"] = sum(dish.get("status") == "done" for dish in plan["dishes"])
                        value["dishes"] = [{key: dish.get(key) for key in ("dish_id", "title", "status", "error")}
                                           for dish in plan["dishes"]]
                except (OSError, ValueError, UnicodeError) as exc:
                    value["dish_plan_error"] = f"菜品列表暂不可读：{exc}"
        items.append(value)
    status = runtime.status if runtime else "pending"
    status = {"done": "completed", "done_with_errors": "completed_with_errors"}.get(status, status)
    if status == "completed_with_errors" and not any(i["status"] == "failed" for i in items):
        status = "completed"
    if not runtime and items and all(i["status"] in {"completed", "failed", "skipped"} for i in items):
        status = "completed_with_errors" if any(i["status"] == "failed" for i in items) else "completed"
    data = {**(asdict(runtime) if runtime else {}), "batch_id": state.batch_id,
            "created_at": state.created_at, "updated_at": state.updated_at, "options": options, "status": status,
            "active": bool(runtime and runtime.status == "running"), "items": items,
            "current": next((i["url"] for i in items if i["status"] == "running"), None)}
    result = summarize("generation", data, detail=detail,
                       log=generation.read_batch_log(state.batch_id, project_root=ctx.store.project_root) if detail else "")
    # SIGSTOP/SIGCONT controls are supported only on POSIX. Other platforms
    # still retain resume/retry for interrupted or finished jobs.
    import os
    result["can_pause"] = result["can_pause"] and os.name != "nt"
    if runtime and runtime.status == "paused":
        result["can_retry"] = False
        result["can_resume"] = os.name != "nt"
    task_history.annotate_generation(ctx, result, state, options, items, outcomes)
    result["target_stage"] = stage
    result["can_generate_recipe"] = stage == "raw" and not result["can_pause"] and status != "paused"
    return result


def _generation_batches(ctx):
    root = Path(ctx.config().out_dir).resolve()
    return [state for state in list_batch_states(ctx.store.project_root)
            if resolve_stored_path(state.options.get("out") or root, ctx.store.project_root) == root]


def _ai_states(kind, out_dir):
    return {"review": reviews.iter_ai_review_batches,
            "frames": frames.list_frame_selection_batches,
            "dish-info": introductions.list_dish_info_batches}[kind](out_dir)


def _settings_summary(state, detail=False):
    names = {"knowledge_extract": "提取烹饪知识", "knowledge_document": "导入知识文档", "deployment_export": "导出数据包",
             "handoff_export": "导出工作交接", "handoff_import": "导入工作交接", "menu_image": "生成菜单图片"}
    items = [{**item, "status": {"done": "completed"}.get(item.get("status"), item.get("status"))}
             for item in state.get("items", [])]
    total = state.get("total") or 1
    if not items:
        items = [{"id": state["id"], "status": "completed" if state["status"] == "completed" else "failed"
                  if state["status"] in {"failed", "interrupted"} else "pending", "error": state.get("error")}]
    value = summarize("settings", {**state, "batch_id": state["id"], "items": items,
                                     "active": state["status"] in {"running", "queued"}}, detail=detail)
    names["recipe_archive"] = "批量归档菜谱"
    names["step_media"] = "补充步骤图候选"
    names["frame_review"] = "全片成品图核对"
    names["source_media"] = "采集原片与核对画面字幕"
    names["source_recovery"] = "从已核对来源生成菜谱"
    if str(state.get("kind", "")).startswith("recipe_tool_"):
        from .admin_recipe_tools import LABELS
        names[state["kind"]] = LABELS.get(state["kind"][12:], "菜谱修订工具")
    value.update(title=names.get(state.get("kind"), "数据与知识库"), total=total,
                 processed=state.get("processed", value["processed"]), can_pause=False,
                 can_resume=state["status"] in {"paused", "interrupted", "failed", "completed_with_errors"},
                 can_retry=state["status"] in {"interrupted", "failed", "completed_with_errors"})
    value["progress"] = min(1, value["processed"] / total)
    if detail:
        value["result"] = state.get("result")
    return value


def _removed_history(ctx):
    path = state_dir(ctx.store.project_root) / "removed-task-history.json"
    return path, read_json(path, expected_type=dict) if path.exists() else {}


def _history_version(task):
    return [task["status"], task.get("updated_at")]


def _frame_summaries(ctx) -> list[dict]:
    root = ctx.root
    files = sorted(frames._tasks(root).glob("frame-*.json"))
    signature = tuple((path, file_fingerprint(frames._path(root, path.stem))) for path in files)
    cached = ctx.frame_history
    if cached and cached[0] == signature:
        return cached[1]
    states = frames.list_frame_selection_batches(root)
    summaries = [summarize("frames", state) for state in states]
    if (signature and all(fingerprint_is_stable(stamp) for _, stamp in signature)
            and not any(state.get("active") for state in states)):
        ctx.frame_history = (signature, summaries)
    return summaries


def list_tasks(ctx, active_only=False) -> list[dict]:
    from .admin_creator_worker import list_creator_tasks
    from .admin_settings import list_settings_operations
    batches = _generation_batches(ctx)
    if active_only:
        batches = [batch for batch in batches if (status := generation.get_background_batch_status(
            batch.batch_id, ctx.store.project_root)) and status.status in task_history.ACTIVE]
    outcomes = task_history.generation_results(batches) if not active_only else None
    result = [_generation_state(ctx, state, outcomes=outcomes) for state in batches]
    result.extend(_frame_summaries(ctx))
    result.extend(task_history.review_summaries(ctx, summarize, active_only))
    result.extend(summarize("dish-info", state) for state in _ai_states("dish-info", ctx.root)
                  if not active_only or state.get("active"))
    from .admin_full_refresh import list_tasks as list_full_refresh_tasks
    result.extend(_full_refresh_summary(state) for state in list_full_refresh_tasks(ctx.store.project_root))
    result.extend(summarize("creators", state) for state in list_creator_tasks(ctx.store.project_root))
    result.extend(_settings_summary(state) for state in list_settings_operations(ctx))
    if active_only:
        result = [item for item in result if item["status"] in task_history.ACTIVE]
    _, removed = _removed_history(ctx)
    visible = [item for item in result if removed.get(f"{item['kind']}/{item['id']}") != _history_version(item)]
    return sorted(visible, key=lambda item: item.get("updated_at") or "", reverse=True)


class SourceVisibility(BaseModel):
    visibility: Literal['visible'] | None
    revision: str = Field(min_length=64, max_length=64)


def _source_review(folder):
    from .review_policy import get_review_state, AI_REVIEW_FILE_NAME
    path = folder / AI_REVIEW_FILE_NAME
    if path.is_symlink():
        raise ValueError('无效审核路径')
    revision = file_sha256(path)
    state = get_review_state(folder)
    return {'hidden': state['hidden'], 'override': (state['record'] or {}).get('visibility_override'),
            'classification': state['classification'], 'reason': (state['ai_review'] or {}).get('reason'),
            'evidence': (state['ai_review'] or {}).get('evidence', []), 'revision': revision}


def _find(ctx, kind: str, task_id: str) -> dict:
    if kind not in KINDS:
        raise HTTPException(404, "任务类型不存在")
    if kind == "full-refresh":
        from .admin_full_refresh import list_tasks as list_full_refresh_tasks
        state = next((entry for entry in list_full_refresh_tasks(ctx.store.project_root) if entry['id'] == task_id), None)
        if not state:
            raise HTTPException(404, '完整更新任务不存在')
        return _full_refresh_summary(state, detail=True)
    if kind == "settings":
        from .admin_settings import get_settings_operation
        return _settings_summary(get_settings_operation(ctx, task_id), detail=True)
    if kind == "generation":
        batches = _generation_batches(ctx)
        state = next((s for s in batches if s.batch_id == task_id), None)
        if state:
            return _generation_state(ctx, state, detail=True, outcomes=task_history.generation_results(batches))
    else:
        root = Path(ctx.config().out_dir)
        if kind == "creators":
            from .admin_creator_worker import list_creator_tasks, creator_task_path
            states = list_creator_tasks(ctx.store.project_root)
            log_path = creator_task_path(ctx.store.project_root, task_id).with_suffix(".log")
        elif kind == "review":
            try:
                review = reviews.get_ai_review_batch(root, task_id)
            except (OSError, ValueError, TypeError, KeyError):
                review = None
            states = [review] if review else []
            log_path = root / ".ai-review" / (task_id + ".log")
        else:
            states = _ai_states(kind, root)
            folder = {"frames": ".frame-selection/tasks", "dish-info": ".dish-info"}[kind]
            log_path = root / folder / (task_id + ".log")
        state = next((s for s in states if s["batch_id"] == task_id), None)
        if state:
            if kind == 'review':
                for index, item in enumerate(state['items']):
                    if 'prepared_review' not in item or item.get('status') != 'completed':
                        continue
                    try:
                        folder = reviews.reviewed_source_folder(root, state, index)
                        item['source_review'] = dict(_source_review(folder), index=index)
                    except (OSError, TypeError, ValueError):
                        continue
            summary = summarize(kind, state, detail=True, log=_tail(log_path))
            if kind == "review":
                task_history.annotate_review(root, summary, state)
            return summary
    raise HTTPException(404, "任务不存在或不属于当前菜谱库")


def _full_refresh_summary(state: dict, detail: bool = False) -> dict:
    result = summarize("full-refresh", {
        **state,
        "batch_id": state["id"],
        "active": bool(state.get("active")),
        "items": state.get("items") or [],
    }, detail=detail, log=_tail(Path(state["log_path"])) if detail and state.get("log_path") else "")
    result.update(title="新增视频完整处理并更新数据库", phase=state.get("phase"),
                  current_progress={"阶段": state.get('current') or state.get("phase") or "排队中", '等待': state.get('waiting'),
                                    **(state.get('report') or {})},
                  children=state.get("children", {}), needs_review=state.get("needs_review", 0),
                  can_pause=False, can_resume=state['status'] in {'paused', 'interrupted'},
                  can_retry=state['status'] in {'failed', 'completed_with_errors'})
    phase_progress = {'queued': 0, 'generation': 0.1, 'review': 0.3, 'frames': 0.5, 'illustrations': 0.65,
                      'dish-info': 0.8, 'indexing': 0.95, 'indexed': 1}
    result["progress"] = phase_progress.get(state.get("phase"), result["progress"])
    if detail:
        result["steps"] = state.get("steps", [])
        result["errors"] = state.get("errors", [])
    return result


def _llm_options(config):
    return {"provider": config.llm_provider, "openai_model": config.openai_model,
            "codex_model": config.codex_model, "codex_profile": config.codex_profile,
            "local_llm_command": config.local_llm_command, "cli_extra_instructions": config.llm_cli_extra_instructions}


def _generation_options(ctx, overrides=None, previous=None):
    config = ctx.config()
    config_values = asdict(config)
    defaults = {key: value for key, value in config_values.items() if key in GEN_KEYS}
    defaults.update(no_screenshot=not config.enable_screenshot, no_llm_summary=not config.enable_llm_summary or config.llm_provider == "none")
    values = {**defaults, **{key: value for key, value in (previous or {}).items() if key in GEN_KEYS}, **(overrides or {})}
    if set(values) - GEN_KEYS:
        raise ValueError("未知生成参数：" + ", ".join(sorted(set(values) - GEN_KEYS)))
    for key in {"no_screenshot", "no_llm_summary", "require_llm", "require_screenshot", "keep_media", "enable_recipe_review", "skip_existing"}:
        if key in values and type(values[key]) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
    for key, low, high in (("max_recipe_steps", 4, 12), ("max_step_images", 1, 4)):
        if key in values and (type(values[key]) is not int or not low <= values[key] <= high):
            raise ValueError(f"{key} 必须在 {low}–{high} 之间")
    if values.get("llm_provider") not in {"none", "codex", "openai", "local", "opencode"}:
        raise ValueError("请选择可用的模型服务")
    if values.get("target_stage", "recipe") not in {"raw", "recipe"}:
        raise ValueError("生成阶段无效")
    prepared = values.get("prepared_generations")
    if prepared is not None and (not isinstance(prepared, dict) or not prepared or not all(
            isinstance(url, str) and isinstance(item, dict) and item.get('source_url') == url
            for url, item in prepared.items())):
        raise ValueError("预先抽取的菜谱必须按原视频链接提交")
    return BatchJobOptions(urls=[], out=config.out_dir, cookies=config.cookies,
                           source_database_path=str(ctx.store.database_path), **values)


@contextmanager
def _generation_control(ctx):
    # Serialize the overlap check AND worker launch across HTTP workers. A
    # native lock is released on process death and never ages out mid-launch.
    from .admin_settings import _try_operation_lock
    path = state_dir(ctx.store.project_root) / "batches" / "runtime" / "admin-generation-starts.json"
    handle = _try_operation_lock(path)
    if handle is None:
        raise HTTPException(409, "另一个请求正在安排生成任务，请稍后重试")
    try:
        yield
    finally:
        handle.close()


def _video_key(value):
    try:
        return canonical_video_urls([value])[0]
    except ValueError:
        # Legacy batches can contain addresses accepted by older versions;
        # strip tracking queries there without needing any network request.
        return normalize_source_url(value)


def _check_generation_overlaps(ctx, urls, *, exclude=None):
    requested = {_video_key(url) for url in urls}
    conflicts = []
    for state in _generation_batches(ctx):
        if state.batch_id == exclude:
            continue
        runtime = generation.get_background_batch_status(state.batch_id, ctx.store.project_root)
        if not runtime or runtime.status not in {"running", "paused"}:
            continue
        count = len(requested & {_video_key(item.url) for item in state.items})
        if count:
            conflicts.append(f"{state.batch_id} 重复 {count} 条")
    if conflicts:
        raise HTTPException(409, "相同视频已有运行中或暂停中的任务，已阻止重复启动：" + "；".join(conflicts))


def _generation_action(ctx, task_id, action, body):
    with _generation_control(ctx):
        runtime = generation.get_background_batch_status(task_id, ctx.store.project_root)
        state = load_batch_state(task_id, ctx.store.project_root)
        if action == "pause":
            generation.pause_background_batch(task_id, ctx.store.project_root)
        elif runtime and runtime.status == "paused":
            if action == "retry":
                raise ValueError("请先继续已暂停的任务")
            stage = _saved_generation_options(ctx, state).get("target_stage", "recipe")
            _check_generation_overlaps(ctx, [item.url for item in selectable_items(state, "resume-unfinished", stage)], exclude=task_id)
            generation.resume_background_batch(task_id, ctx.store.project_root)
        elif runtime and runtime.status == "running":
            return {**_find(ctx, "generation", task_id), "already_running": True}
        else:
            previous = _saved_generation_options(ctx, state)
            updates = dict(body.options)
            updates.setdefault("target_stage", previous.get("target_stage", "recipe"))
            updates.setdefault("creator_name", previous.get("creator_name"))
            if body.target_stage:
                updates["target_stage"] = body.target_stage
            options = _generation_options(ctx, updates, None if body.use_current_config else previous)
            options.batch_id = task_id
            options.resume_mode = "retry-failed" if action == "retry" else "resume-unfinished"
            selected = selectable_items(state, options.resume_mode, options.target_stage)
            _check_generation_overlaps(ctx, [item.url for item in selected], exclude=task_id)
            state.options.update({key: value for key, value in asdict(options).items() if key not in {"cookies", "urls"}})
            save_batch_state(state, ctx.store.project_root)
            generation.start_background_batch(options, project_root=ctx.store.project_root)
        return _find(ctx, "generation", task_id)


def _start(ctx, body: StartTask):
    config = ctx.config()
    if body.kind == "generation":
        if body.run_limit:
            raise ValueError("本批执行数量目前适用于 AI 选图、审核和菜品介绍任务")
        urls = canonical_video_urls(body.urls)
        options = _generation_options(ctx, {**body.options, "target_stage": body.target_stage, "creator_name": body.creator_name})
        stored = {key: value for key, value in asdict(options).items() if key not in {"urls", "cookies"}}
        with nullcontext() if body.create_only else _generation_control(ctx):
            if not body.create_only:
                _check_generation_overlaps(ctx, urls)
                from .batch_consolidation import consolidate_batches, effective_options, group_key, item_has_result
                wanted = group_key(urls, stored, config.out_dir)
                matches = [state for state in _generation_batches(ctx)
                           if wanted is not None and group_key(
                               [item.url for item in state.items],
                               effective_options(state, ctx.store.project_root, config.out_dir), config.out_dir,
                           ) == wanted]
                if matches:
                    consolidate_batches(ctx.store.project_root, config.out_dir,
                                        batch_ids=[state.batch_id for state in matches])
                    matches = [state for state in _generation_batches(ctx)
                               if group_key([item.url for item in state.items],
                                            effective_options(state, ctx.store.project_root, config.out_dir),
                                            config.out_dir) == wanted]
                state = max(matches, key=lambda value: (value.updated_at, value.batch_id)) if matches else None
            else:
                state = None
            reused = state is not None
            if state is None:
                state = create_batch_state(urls, stored, project_root=ctx.store.project_root)
            else:
                # Reusing a queue must not turn an old success marker into a
                # promise about files that were subsequently removed or damaged.
                from .history import is_raw_output
                restore_queue_items(state, Path(config.out_dir))
                for item in state.items:
                    if item.status in {"non_recipe", "technique"} or item_has_result(item, stored, config.out_dir):
                        continue
                    if item.stages[body.target_stage].status == "done" or item.status in {"done", "skipped"}:
                        item.stages[body.target_stage].status = "pending"
                        item.stages[body.target_stage].error = None
                        if not item.output_folder or not is_raw_output(item.output_folder):
                            item.stages["raw"].status = "pending"
                            item.output_folder = None
                        item.status = "pending"
                        item.note_path = None
                        item.error = None
                if not selectable_items(state, "resume-unfinished", body.target_stage):
                    return {**_find(ctx, "generation", state.batch_id), "reused": True}
                state.options.update(stored)
                save_batch_state(state, ctx.store.project_root)
            if not body.create_only:
                options.batch_id = state.batch_id
                options.resume_mode = "resume-unfinished"
                generation.start_background_batch(options, project_root=ctx.store.project_root)
        return {**_find(ctx, "generation", state.batch_id), "reused": reused}
    folders = list(dict.fromkeys(ctx.folder(recipe_id) for recipe_id in body.recipe_ids)) if body.recipe_ids is not None else None
    if not body.create_only:
        batches = (reviews.iter_ai_review_batches(config.out_dir, active_only=True)
                   if body.kind == "review" else _ai_states(body.kind, config.out_dir))
        active = next((state for state in batches if state.get("active")), None)
        if active:
            return summarize(body.kind, {**active, "already_running": True}, detail=True)
    common = {"limit": body.limit or None, "only_pending": body.only_pending, "folders": folders,
              "run_limit": body.run_limit, "create_only": body.create_only}
    options = dict(body.options)
    if body.kind == "frames":
        state = frames.start_frame_selection_batch(config.out_dir, **common, cookies=config.cookies, **options)
    else:
        extra = {"web_search"} if body.kind == "dish-info" else {"max_attempts", "consecutive_failure_limit", "retry_base_seconds", "reading",
                                                                                 "kitchen_finalize", "check_images", "workers"}
        if set(options) - LLM_KEYS - extra:
            raise ValueError("未知模型参数")
        if options.get("kitchen_finalize") and folders is None:
            # The index narrows a whole-library request. Every selected folder is revalidated by the runner.
            common["folders"] = [Path(row["output_folder"]) for row in ctx.rows()
                                 if not row["hidden"] and (not body.only_pending or not row.get("cooking_review"))]
        if options.get('reading') and folders is None:
            common['folders'] = reading_candidates(ctx.store)
        merged = {**_llm_options(config), **options}
        function = reviews.start_ai_review_batch if body.kind == "review" else introductions.start_dish_info_batch
        state = function(config.out_dir, **common, **merged)
    return summarize(body.kind, state, detail=True)


def _action(ctx, kind: str, task_id: str, action: str, body: TaskAction):
    current = _find(ctx, kind, task_id)
    if action not in {"pause", "resume", "retry", "retry-not-found"}:
        raise HTTPException(404, "任务操作不存在")
    if action == "retry-not-found":
        if kind != "frames":
            raise HTTPException(400, "仅 AI 选图任务支持重试无匹配项")
        if not current.get("can_retry_not_found"):
            raise HTTPException(409, "请等待任务暂停，且存在无匹配项后再重试")
    if body.run_limit is not None and (kind not in {"review", "frames", "dish-info"} or action == "pause"):
        raise ValueError("本批执行数量只能在继续或重试 AI 选图、审核和菜品介绍任务时设置")
    config = ctx.config()
    if kind == 'full-refresh':
        from .admin_full_refresh import start_task
        if action not in {'retry', 'resume'} or not current.get('can_' + action):
            raise ValueError('当前完整更新任务不可执行该操作')
        return _full_refresh_summary(start_task(ctx.store.project_root, config.out_dir, resume_id=task_id,
                                                use_current=body.use_current_config), detail=True)
    if kind == "settings":
        from .admin_settings import resume_settings_operation
        if action not in {"resume", "retry"}:
            raise ValueError("该任务支持继续和重试；当前操作完成前无法暂停")
        return _settings_summary(resume_settings_operation(ctx, task_id), detail=True)
    if kind == "creators":
        from .admin_creator_worker import start_creator_task
        if action != "retry" or not current["can_retry"]:
            raise ValueError("UP 主清单更新仅支持失败后重试")
        state = start_creator_task(ctx.store.project_root, current["options"]["url"], task_id=task_id,
                                   checked_uploads=current["options"].get("checked_uploads"))
        return summarize(kind, state, detail=True)
    if kind == "generation":
        return _generation_action(ctx, task_id, action, body)
    if action == "pause":
        function = {"review": reviews.request_stop_ai_review_batch, "frames": frames.stop_frame_selection_batch,
                    "dish-info": introductions.stop_dish_info_batch}[kind]
        function(config.out_dir, task_id)
        return _find(ctx, kind, task_id)
    options = dict(body.options)
    if kind != "frames":
        if set(options) - LLM_KEYS:
            raise ValueError("未知模型参数；续跑保持原任务的处理范围和联网选项")
        options = {**(_llm_options(config) if body.use_current_config else {}), **options}
    else:
        options["cookies"] = config.cookies
    function = {"review": reviews.resume_ai_review_batch, "frames": frames.resume_frame_selection_batch,
                "dish-info": introductions.resume_dish_info_batch}[kind]
    execution = {"run_limit": body.run_limit} if body.run_limit is not None else {}
    if action == "retry-not-found":
        execution["retry_not_found"] = True
    state = function(config.out_dir, task_id, retry_failed=action == "retry", **execution, **options)
    return summarize(kind, {**state, "already_running": state["batch_id"] != task_id}, detail=True)


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc


def create_router(ctx) -> APIRouter:
    router = APIRouter()

    @router.post("/videos/import")
    async def import_video(request: Request, name: str):
        root = ctx.store.project_root
        if len(name) > 255 or not name.lower().endswith(".mp4"):
            raise HTTPException(422, "请选择 MP4 视频")
        with local_video.staging(root) as upload:
            size = 0
            with upload.open("wb") as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > local_video.MAX_BYTES:
                        raise HTTPException(413, "视频不能超过 512 MiB")
                    await run_in_threadpool(stream.write, chunk)
            url = await run_in_threadpool(_call, local_video.store, upload, name, root)
        return {"url": url}

    @router.get("/tasks")
    def tasks(active_only: bool = False, scope: str = "all", kind: str = "all", offset: int = 0, limit: int = 0):
        rows = _call(list_tasks, ctx, True) if active_only or scope == "active" else _call(list_tasks, ctx)
        selected = [row for row in rows if (kind == "all" or row["kind"] == kind) and task_history.matches(row, scope)]
        if limit <= 0:
            return {"items": selected}
        start = max(offset, 0)
        return {"items": selected[start:start + min(limit, 200)], "total": len(selected), "all": len(rows),
                "active": sum(row["status"] in task_history.ACTIVE for row in rows)}

    @router.post("/tasks/consolidate")
    def consolidate():
        from .batch_consolidation import consolidate_batches
        with _generation_control(ctx):
            return _call(consolidate_batches, ctx.store.project_root, ctx.config().out_dir)

    @router.post("/tasks/full-refresh")
    def start_full_refresh(body: FullRefresh | None = None):
        from .admin_full_refresh import start_task
        options = {"input_urls": _call(canonical_video_urls, body.urls)} if body and body.urls else {}
        return _call(start_task, ctx.store.project_root, ctx.config().out_dir, **options)

    @router.get("/tasks/{kind}/{task_id}")
    def task(kind: str, task_id: str):
        value = _call(_find, ctx, kind, task_id)
        _, removed = _removed_history(ctx)
        if removed.get(f"{kind}/{task_id}") == _history_version(value):
            raise HTTPException(404, "任务记录已移除")
        return value

    @router.post("/tasks/review/{task_id}/sources/{index}")
    def source_visibility(task_id: str, index: int, body: SourceVisibility):
        from .review_policy import set_ai_review_visibility
        state = _call(reviews.get_ai_review_batch, ctx.root, task_id)
        folder = _call(reviews.reviewed_source_folder, ctx.root, state, index)
        _call(set_ai_review_visibility, folder, body.visibility, expected_review_sha256=body.revision)
        return dict(_source_review(folder), index=index)

    @router.delete("/tasks/{kind}/{task_id}")
    def remove_history(kind: str, task_id: str):
        from .storage import atomic_write_json, file_lock
        value = _call(_find, ctx, kind, task_id)
        if value["status"] not in {"completed", "completed_with_errors", "failed", "interrupted"}:
            raise HTTPException(409, "仅可删除已结束的任务记录")
        path, _ = _removed_history(ctx)
        with file_lock(path):
            _, removed = _removed_history(ctx)
            removed[f"{kind}/{task_id}"] = _history_version(value)
            atomic_write_json(path, removed, backup=False)
        return {"removed": True}

    @router.post("/tasks")
    def start(body: StartTask):
        return _call(_start, ctx, body)

    @router.post("/tasks/{kind}/{task_id}/{action}")
    def action(kind: str, task_id: str, action: str, body: TaskAction = TaskAction()):
        return _call(_action, ctx, kind, task_id, action, body)

    @router.get("/creators")
    def creators(pending: bool = False, compact: bool = False):
        root = creators_dir(ctx.store.project_root)
        result = []
        for path in sorted(root.glob("*/video_links.txt")):
            if path.is_symlink() or path.parent.is_symlink() or (path.parent / "creator.json").is_symlink():
                continue
            try:
                manifest = read_json(path.parent / "creator.json", expected_type=dict)
                urls = canonical_video_urls(path.read_text(encoding="utf-8-sig").splitlines())
                uploader = str(manifest.get("uploader") or "").strip()
                uid_prefix, separator, display_name = path.parent.name.partition("-")
                if separator and uid_prefix.isdigit() and (not uploader or uploader == uid_prefix or uploader.isdigit()):
                    uploader = display_name
                entry = {"id": str(manifest.get("uid") or path.parent.name),
                         "name": uploader or path.parent.name,
                         "count": len(urls), "updated_at": manifest.get("crawled_at"), "urls": urls,
                         "complete": manifest.get("complete", True), "warnings": manifest.get("warnings", []),
                         "source_url": manifest.get("source_url")}
                if guide := douyin_guide(manifest, urls):
                    entry["has_guide"] = True
                    if not compact:
                        entry["guide"] = guide
                result.append(entry)
            except (OSError, ValueError):
                continue
        if pending:
            from .admin_full_refresh import missing_urls
            urls = list(dict.fromkeys(url for item in result for url in item["urls"]))
            missing = set(_call(missing_urls, urls, ctx.root, ctx.store))
            for item in result:
                additions = [url for url in item["urls"] if url in missing]
                item["missing"] = len(additions)
                if not compact:
                    item["additions"] = additions
        if compact:
            for item in result:
                item.pop("urls", None)
        return {"items": result, **({"missing": len(missing)} if pending else {})}

    @router.post("/creators/refresh")
    def refresh_creator(body: RefreshCreator):
        from .admin_creator_worker import start_creator_task
        return summarize("creators", _call(start_creator_task, ctx.store.project_root, body.url), detail=True)

    return router
