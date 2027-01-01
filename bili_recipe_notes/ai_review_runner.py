"""Durable AI-review batches independent of the UI process."""

from __future__ import annotations

from .output_layout import iter_output_folders
from .data_paths import relocate_value

import json
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .ai_review import _now, review_recipe
from .ai_finalize import finalize, needs_finalization
from .ai_cover_review import load_cover_review, save_cover_review
from .ai_cooking_review import load_cooking_review, save_cooking_review
from .ai_corrections import corrections_applied, save_corrections
from .batch_runner import _pid_is_alive, _process_start_id
from .data_paths import DATA_DIR_ENV, data_root
from .llm import SUPPORTED_LLM_PROVIDERS
from .review_policy import AI_REVIEW_FILE_NAME, load_ai_review, read_review_inputs
from .reading_review import load_reading, save_revision, suggest_reading
from .storage import atomic_write_json, file_lock

_ACTIVE = {"queued", "running"}
_OPTIONS = {"openai_model", "local_llm_command", "codex_model", "codex_profile", "cli_extra_instructions"}
_PROCESSES: dict[str, subprocess.Popen] = {}
_RETIRED_PROCESSES: list[subprocess.Popen] = []


def _windows_process_identity(pid: int) -> str | None:
    """Use query-only Win32 handles: os.kill(pid, 0) is unsafe on Windows."""

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            return None
        creation = times[0]
        return f"windows:{creation.dwHighDateTime}:{creation.dwLowDateTime}"
    finally:
        kernel.CloseHandle(handle)


def _identity(pid: int) -> str | None:
    return _windows_process_identity(pid) if sys.platform == "win32" else _process_start_id(pid)


def _reap_finished_processes() -> None:
    for key, process in list(_PROCESSES.items()):
        if process.poll() is not None and _PROCESSES.get(key) is process:
            _PROCESSES.pop(key, None)
    _RETIRED_PROCESSES[:] = [process for process in _RETIRED_PROCESSES if process.poll() is None]


def _root(out_dir: str | Path) -> Path:
    root = Path(out_dir).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("菜谱输出目录不存在")
    runtime = root / ".ai-review"
    if runtime.is_symlink():
        raise ValueError("AI 审核状态目录不能是符号链接")
    return root


def _state_path(root: Path, batch_id: str) -> Path:
    if not isinstance(batch_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", batch_id):
        raise ValueError("AI 审核任务 ID 无效")
    path = root / ".ai-review" / f"{batch_id}.json"
    if path.is_symlink():
        raise ValueError("AI 审核状态文件不能是符号链接")
    return path


def _folder(root: Path, value: str | Path, *, allow_raw: bool = False) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    if candidate.is_symlink() or any(parent.is_symlink() for parent in candidate.parents if parent != root):
        raise ValueError("AI 审核拒绝符号链接菜谱目录")
    candidate = candidate.resolve()
    if candidate == root or not candidate.is_relative_to(root) or any(
        part.startswith(".") for part in candidate.relative_to(root).parts
    ):
        raise ValueError("AI 审核只能处理输出目录内的菜谱子目录")
    if allow_raw and not (candidate / "recipe.json").exists():
        for name in ("source.json", "transcript.json", "dish-plan.json", "recipe.json"):
            if (candidate / name).is_symlink():
                raise ValueError("审核拒绝符号链接文件")
        if read_review_inputs(candidate)['transcript']:
            return candidate
    if not candidate.is_dir() or not (candidate / "recipe.json").is_file():
        raise ValueError("仅支持已生成 recipe.json 的菜谱目录")
    return candidate


def _read(root: Path, batch_id: str) -> dict:
    path = _state_path(root, batch_id)
    state = relocate_value(json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(state, dict) or state.get("batch_id") != batch_id or state.get("out_dir") != str(root):
        raise ValueError("AI 审核任务状态无效")
    return state


def reviewed_source_folder(out_dir: Path, state: dict, index: int) -> Path:
    root = _root(out_dir)
    if not state or state['out_dir'] != str(root) or not 0 <= index < len(state["items"]):
        raise ValueError('审核范围无效')
    item = state['items'][index]
    folder = _folder(root, item['folder'], allow_raw=True)
    if 'prepared_review' not in item or item.get('status') != 'completed' or (folder / 'recipe.json').exists():
        raise ValueError('仅支持已审核的独立字幕来源')
    return folder


def _counts(state: dict) -> dict:
    items = state["items"]
    state.update(
        total=len(items),
        completed=sum(item["status"] == "completed" for item in items),
        failed=sum(item["status"] == "failed" for item in items),
        skipped=sum(item["status"] == "skipped" for item in items),
        pending=sum(item["status"] in {"pending", "running"} for item in items),
        updated_at=_now(),
    )
    return state


def _write(root: Path, state: dict) -> dict:
    # Also covers interruptions reported directly by ai_review_worker. Closing
    # the run together with the state prevents paused time inflating durations.
    if state.get("status") in {"paused", "completed", "completed_with_errors", "interrupted"}:
        state["finished_at"] = state.get("finished_at") or _now()
        for run in state.get("runs", []):
            if run.get("run_token") == state.get("run_token") and not run.get("finished_at"):
                run.update(status=state["status"], finished_at=state["finished_at"],
                           run_processed=state.get("run_processed", 0))
    _counts(state)
    atomic_write_json(_state_path(root, state["batch_id"]), state, backup=False)
    return state


def _update(root: Path, batch_id: str, change: Callable[[dict], None]) -> dict:
    path = _state_path(root, batch_id)
    with file_lock(path):
        state = _read(root, batch_id)
        change(state)
        return _write(root, state)


def _alive(state: dict) -> bool:
    pid = state.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        identity = _windows_process_identity(pid)
        return bool(identity and identity == state.get("process_start_id"))
    if not _pid_is_alive(pid):
        return False
    identity = state.get("process_start_id")
    if identity:
        return identity == _process_start_id(pid)
    # On platforms lacking process birth IDs, use our Popen handle. After a
    # restart, only an identifiable worker may be trusted as still active.
    process = _PROCESSES.get(state["batch_id"])
    return process is not None and process.pid == pid and process.poll() is None


def _decorate(state: dict) -> dict:
    state["active"] = state["status"] in _ACTIVE and _alive(state)
    return state


def get_ai_review_batch(out_dir: str | Path, batch_id: str | None = None) -> dict | None:
    _reap_finished_processes()
    root = _root(out_dir)
    if batch_id is None:
        latest = None
        for state in iter_ai_review_batches(root):
            if state["active"]:
                return state
            if latest is None or state.get("created_at", "") > latest.get("created_at", ""):
                latest = state
        return latest
    return _current_state(root, batch_id)


def _current_state(root: Path, batch_id: str) -> dict | None:
    path = _state_path(root, batch_id)
    if not path.is_file():
        return None
    state = _read(root, batch_id)
    if state["status"] in _ACTIVE and not _alive(state):
        def interrupted(current: dict) -> None:
            if current["status"] in _ACTIVE and not _alive(current):
                current.update(status="interrupted", current_folder=None, error="后台审核进程已退出，可继续未完成任务")
        state = _update(root, batch_id, interrupted)
    return _decorate(state)


def _inactive_header(path: Path) -> bool:
    # Our atomic writer puts status before items (which may embed many images).
    # A launch is serialized under the control lock. A worker can finish during
    # this scan, but an inactive batch cannot start without taking the same lock.
    # Fall back to a full read for compact, legacy or unfamiliar layouts.
    with path.open("rb", buffering=0) as stream:
        lines = stream.read(1024).split(b"\n", 6)
    if len(lines) != 7 or lines[0] != b"{" or not lines[5].startswith(b'  "status": "'):
        return False
    try:
        header = json.loads(b"\n".join(lines[:6]).rstrip(b",") + b"}")
    except (UnicodeError, ValueError):
        return False
    return (list(header) == ["schema_version", "batch_id", "out_dir", "created_at", "status"]
            and header["schema_version"] == 1 and header["batch_id"] == path.stem
            and header["status"] in ("completed", "completed_with_errors", "paused", "interrupted", "pending"))


def iter_ai_review_batches(out_dir: str | Path, *, active_only: bool = False):
    _reap_finished_processes()
    root = _root(out_dir)
    for path in (root / ".ai-review").glob("*.json"):
        try:
            if active_only and _inactive_header(_state_path(root, path.stem)):
                continue
            state = _current_state(root, path.stem)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if state and (not active_only or state["active"]):
            yield state


def list_ai_review_batches(out_dir: str | Path) -> list[dict]:
    return sorted(iter_ai_review_batches(out_dir), key=lambda state: state.get("created_at", ""), reverse=True)


def _launch(root: Path, state: dict) -> dict:
    """Caller holds the per-library control lock through worker launch."""

    batch_id = state["batch_id"]
    log_path = root / ".ai-review" / f"{batch_id}.log"
    if log_path.is_symlink():
        raise ValueError("审核任务日志不能是符号链接")
    # Older versions left runs open after pausing. Use recorded boundaries, not
    # the new launch time, so an idle interval is not charged to the old run.
    runs = state.get("runs", [])
    for index, run in enumerate(runs):
        if run.get("finished_at"):
            continue
        current_run = run.get("run_token") == state.get("run_token")
        attempts = [attempt for item in state["items"] for attempt in item.get("attempts", [])
                    if attempt.get("run_token") == run.get("run_token") and attempt.get("finished_at")]
        next_start = next((later["started_at"] for later in runs[index + 1:] if later.get("started_at")), None)
        recorded_end = (state.get("finished_at") or state.get("updated_at")) if current_run else None
        run["finished_at"] = (recorded_end or max((attempt["finished_at"] for attempt in attempts), default=None)
                              or next_start or state.get("finished_at") or state.get("updated_at")
                              or run.get("started_at") or _now())
        if current_run:
            run.update(status=state["status"], run_processed=state.get("run_processed", 0))
    state.update(status="queued", pid=os.getpid(), process_start_id=_identity(os.getpid()), run_token=uuid.uuid4().hex,
                 stop_requested=False, current_folder=None, error=None, finished_at=None, pause_reason=None,
                 consecutive_failures=0, run_processed=0)
    state.setdefault("run_limit", 0)
    state.setdefault("runs", []).append({"run_token": state["run_token"], "started_at": _now(),
        "provider": state["provider"], "llm_options": dict(state["llm_options"]),
        "max_attempts": state.get("max_attempts", 3), "consecutive_failure_limit": state.get("consecutive_failure_limit", 5),
        "run_limit": state["run_limit"]})
    _write(root, state)
    args = [str(root), batch_id, state["run_token"]]
    command = ([sys.executable, "--ai-review-worker", *args] if getattr(sys, "frozen", False)
               else [sys.executable, "-m", "bili_recipe_notes.ai_review_worker", *args])
    env = os.environ.copy()
    env[DATA_DIR_ENV] = str(data_root())
    package_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))
    try:
        with log_path.open("ab") as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       cwd=package_root, env=env, start_new_session=True)
        previous = _PROCESSES.get(batch_id)
        if previous is not None:
            _RETIRED_PROCESSES.append(previous)
        _PROCESSES[batch_id] = process
        state.update(pid=process.pid, process_start_id=_identity(process.pid))
        _write(root, state)
    except Exception as exc:
        state.update(status="interrupted", error=str(exc))
        _write(root, state)
        raise
    return _decorate(state)


def start_ai_review_batch(
    out_dir: str | Path,
    *,
    provider: str = "codex",
    limit: int | None = None,
    create_only: bool = False,
    run_limit: int = 0,
    only_pending: bool = True,
    retry_failed: bool = False,
    folders: list[str | Path] | None = None,
    reading: bool = False,
    kitchen_finalize: bool = False,
    check_images: bool = False,
    reading_revisions: dict[str | Path, dict] | None = None,
    prepared_reviews: dict[str | Path, dict] | None = None,
    cover_reviews: dict[str | Path, dict] | None = None,
    cooking_reviews: dict[str | Path, dict] | None = None,
    correction_reviews: dict[str | Path, dict] | None = None,
    workers: int = 1,
    max_attempts: int = 3,
    consecutive_failure_limit: int = 5,
    retry_base_seconds: float = 1.0,
    **llm_options: Any,
) -> dict:
    root = _root(out_dir)
    if type(kitchen_finalize) is not bool or type(check_images) is not bool or (check_images and not kitchen_finalize):
        raise ValueError("画面核对仅用于 AI 整理做法")
    if kitchen_finalize and (reading or any(v is not None for v in (
            correction_reviews, cooking_reviews, prepared_reviews, cover_reviews, reading_revisions))):
        raise ValueError("AI 整理做法须独立执行")
    if correction_reviews is not None:
        if (reading or folders is not None or prepared_reviews is not None or reading_revisions is not None
                or cover_reviews is not None or cooking_reviews is not None or retry_failed or not correction_reviews):
            raise ValueError('AI 逐项纠正只能单独提交已核对的条目')
        correction_reviews = {_folder(root, path): value for path, value in correction_reviews.items()}
        folders = list(correction_reviews)
    if cooking_reviews is not None:
        if (reading or folders is not None or prepared_reviews is not None or reading_revisions is not None
                or cover_reviews is not None or retry_failed or not cooking_reviews):
            raise ValueError('做菜判断只能使用单独提交的逐份核对意见')
        cooking_reviews = {_folder(root, path): value for path, value in cooking_reviews.items()}
        folders = list(cooking_reviews)
    if cover_reviews is not None:
        if (reading or folders is not None or prepared_reviews is not None or reading_revisions is not None
                or retry_failed or not cover_reviews):
            raise ValueError('封面核对只能使用单独提交的逐图意见')
        cover_reviews = {_folder(root, path): value for path, value in cover_reviews.items()}
        folders = list(cover_reviews)
    if prepared_reviews is not None:
        if reading or folders is not None or reading_revisions is not None or not prepared_reviews:
            raise ValueError('预先核对的审核不能与其他范围或整理任务混用')
        prepared_reviews = {_folder(root, path, allow_raw=True): value for path, value in prepared_reviews.items()}
        folders = list(prepared_reviews)
    if reading_revisions is not None:
        if not reading or only_pending or folders is not None or not reading_revisions:
            raise ValueError('仅明确指定的整理建议可使用画面核对修订')
        reading_revisions = {_folder(root, path): revision for path, revision in reading_revisions.items()}
        folders = list(reading_revisions)
    if type(reading) is not bool or type(workers) is not int or not 1 <= workers <= (8 if reading else 3 if kitchen_finalize else 1):
        raise ValueError('仅整理建议支持 1 到 8 个并发任务，整理做法支持 1 到 3 个')
    if reading and folders is None:
        raise ValueError('请指定需要整理的菜谱')
    if provider not in SUPPORTED_LLM_PROVIDERS - {"none"}:
        raise ValueError("请先选择可用的 AI 服务")
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError("审核数量限制必须为正整数")
    if type(create_only) is not bool:
        raise ValueError("仅创建任务必须为布尔值")
    if type(run_limit) is not int or run_limit < 0:
        raise ValueError("本轮审核数量必须为非负整数，0 表示不限")
    if set(llm_options) - _OPTIONS:
        raise ValueError("未知的 AI 模型配置")
    if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
        raise ValueError("每条自动尝试次数必须在 1 到 5 之间")
    if type(consecutive_failure_limit) is not int or consecutive_failure_limit < 1:
        raise ValueError("连续失败暂停阈值必须为正整数")
    if type(retry_base_seconds) not in (int, float) or not 0 <= retry_base_seconds <= 30:
        raise ValueError("重试等待必须在 0 到 30 秒之间")
    with file_lock(root / ".ai-review" / "control", timeout=15):
        batches = list_ai_review_batches(root) if retry_failed else iter_ai_review_batches(root, active_only=True)
        if not create_only:
            active = next((state for state in batches if state["active"]), None)
            if active:
                return active
        candidates = ([_folder(root, item, allow_raw=prepared_reviews is not None) for item in folders] if folders is not None else
                      [_folder(root, path) for path in sorted(iter_output_folders(root))
                       if (path / "recipe.json").is_file()])
        candidates = list(dict.fromkeys(candidates))
        if retry_failed:
            latest: dict[str, str] = {}
            for batch in batches:
                if (batch.get('cover_review') or batch.get('cooking_review') or batch.get('correction_review')
                        or batch.get('reading', False) != reading or batch.get('kitchen_finalize', False) != kitchen_finalize):
                    continue
                for item in batch["items"]:
                    latest.setdefault(item["folder"], item["status"])
            candidates = [path for path in candidates if latest.get(path.relative_to(root).as_posix()) == "failed"]
            only_pending = False
        if kitchen_finalize:
            candidates = [path for path in candidates if needs_finalization(path, revisit=not only_pending)]
        elif only_pending and correction_reviews:
            candidates = [path for path in candidates if not corrections_applied(path, correction_reviews[path])]
        elif only_pending:
            existing = (load_cooking_review if cooking_reviews else load_cover_review if cover_reviews
                        else load_reading if reading else load_ai_review)
            candidates = [path for path in candidates if existing(path) is None]
        if limit is not None:
            candidates = candidates[:limit]
        state = {
            "schema_version": 1, "batch_id": "audit-" + uuid.uuid4().hex[:16], "out_dir": str(root),
            "created_at": _now(), "status": "completed", "provider": provider,
            "reading": reading, "workers": workers,
            "llm_options": llm_options, "only_pending": only_pending, "stop_requested": False,
            "max_attempts": max_attempts, "consecutive_failure_limit": consecutive_failure_limit,
            "retry_base_seconds": retry_base_seconds, "consecutive_failures": 0,
            "run_limit": run_limit, "run_processed": 0,
            "pid": None, "process_start_id": None, "current_folder": None,
            "items": [{"folder": path.relative_to(root).as_posix(), "status": "pending", "error": None} for path in candidates],
        }
        if kitchen_finalize:
            state.update(kitchen_finalize=True, check_images=check_images)
        if reading_revisions:
            for item, path in zip(state['items'], candidates):
                item['reading_revision'] = reading_revisions[path]
        if prepared_reviews:
            for item, path in zip(state['items'], candidates):
                item['prepared_review'] = prepared_reviews[path]
        if cover_reviews:
            state['cover_review'] = True
            for item, path in zip(state['items'], candidates):
                item['cover_review'] = cover_reviews[path]
        if cooking_reviews:
            state['cooking_review'] = True
            for item, path in zip(state['items'], candidates):
                item['cooking_review'] = cooking_reviews[path]
        if correction_reviews:
            state['correction_review'] = True
            for item, path in zip(state['items'], candidates):
                item['correction_review'] = correction_reviews[path]
        if not candidates:
            state["finished_at"] = _now()
            return _decorate(_write(root, state))
        if create_only:
            state["status"] = "pending"
            return _decorate(_write(root, state))
        return _launch(root, state)


def request_stop_ai_review_batch(out_dir: str | Path, batch_id: str) -> dict:
    root = _root(out_dir)
    with file_lock(root / ".ai-review" / "control", timeout=15):
        state = get_ai_review_batch(root, batch_id)
        if state is None:
            raise ValueError("AI 审核任务不存在")
        def stop(current: dict) -> None:
            if current["status"] in _ACTIVE:
                current["stop_requested"] = True
        return _decorate(_update(root, batch_id, stop))


def skip_superseded_reading_revision(out_dir: str | Path, batch_id: str, *, replaced_by: str) -> dict:
    """Close one unstarted draft only after an explicit choice of its saved replacement."""
    root = _root(out_dir)
    with file_lock(root / ".ai-review" / "control", timeout=15):
        draft = _read(root, batch_id)
        if not draft.get("reading") or len(draft["items"]) != 1:
            raise ValueError("只可跳过单条未运行的整理修订")
        item = draft["items"][0]
        if (draft["status"] == "completed" and item["status"] == "skipped"
                and item.get("superseded_by") == replaced_by):
            return _decorate(draft)
        old = item.get("reading_revision")
        if (draft["status"] != "pending" or item["status"] != "pending" or draft.get("runs")
                or item.get("attempts") or not isinstance(old, dict) or not old.get("content")):
            raise ValueError("只可跳过单条未运行的整理修订")
        newer = _read(root, replaced_by)
        matches = [row for row in newer["items"] if row["folder"] == item["folder"]]
        if (not newer.get("reading") or newer["status"] != "completed" or len(matches) != 1
                or matches[0]["status"] != "completed"
                or datetime.fromisoformat(newer["created_at"]) <= datetime.fromisoformat(draft["created_at"])):
            raise ValueError("请指定同一目录后来成功的整理修订")
        revision = matches[0].get("reading_revision")
        fields = ("review_sha256", "input_fingerprint", "source_fingerprint", "version", "sibling", "classification")
        if (not isinstance(revision, dict) or not revision.get("content")
                or any(key not in old or old[key] != revision.get(key) for key in fields)):
            raise ValueError("两份修订没有基于相同的审核记录和来源")
        folder = _folder(root, item["folder"])
        with file_lock(folder / AI_REVIEW_FILE_NAME):
            saved = (load_ai_review(folder) or {}).get("reading_suggestion") or {}
            active = {k: v for k, v in saved.items() if k not in {"provider", "generated_at"}}
            expected = {k: v for k, v in revision.items() if k != "review_sha256"}
            if not load_reading(folder) or active != expected:
                raise ValueError("替代修订与当前有效整理稿不一致")

            def skip(current: dict) -> None:
                if current != draft:
                    raise ValueError("任务已改变，请重新核对")
                current["items"][0].update(status="skipped", skip_reason="superseded",
                                           superseded_by=replaced_by, finished_at=_now())
                current["status"] = "completed"

            return _decorate(_update(root, batch_id, skip))


def resume_ai_review_batch(out_dir: str | Path, batch_id: str, *, retry_failed: bool = False,
                          provider: str | None = None, run_limit: int | None = None, **llm_options: Any) -> dict:
    root = _root(out_dir)
    if provider is not None and provider not in SUPPORTED_LLM_PROVIDERS - {"none"}:
        raise ValueError("请先选择可用的 AI 服务")
    if run_limit is not None and (type(run_limit) is not int or run_limit < 0):
        raise ValueError("本轮审核数量必须为非负整数，0 表示不限")
    if set(llm_options) - _OPTIONS:
        raise ValueError("未知的 AI 模型配置")
    with file_lock(root / ".ai-review" / "control", timeout=15):
        active = next(iter_ai_review_batches(root, active_only=True), None)
        if active:
            if active["batch_id"] == batch_id:
                return active
            raise RuntimeError("该目录已有 AI 审核任务运行")
        state = get_ai_review_batch(root, batch_id)
        if state is None:
            raise ValueError("AI 审核任务不存在")
        if provider is not None:
            state["provider"] = provider
        if run_limit is not None:
            state["run_limit"] = run_limit
        state["llm_options"] = {**state.get("llm_options", {}), **llm_options}
        for item in state["items"]:
            if item["status"] == "running" or (retry_failed and item["status"] == "failed"):
                for attempt in item.get("attempts", []):
                    if attempt.get("status") == "running":
                        attempt.update(status="interrupted", finished_at=_now(), error="后台进程中断")
                item.update(status="pending", error=None)
        if not any(item["status"] == "pending" for item in state["items"]):
            return _decorate(_write(root, state))
        return _launch(root, state)


def _error_kind(exc: Exception) -> str:
    message = str(exc).casefold()
    if any(fragment in message for fragment in (
        "api_key is not set", "api key is not set", "invalid api key", "incorrect api key", "local command is empty",
        "no such file or directory", "command not found", "unauthorized", "http error 401", "http error 403",
        "model not found", "insufficient_quota", "unsupported llm provider",
    )) and not isinstance(exc, FileNotFoundError):
        return "configuration"
    if isinstance(exc, (TimeoutError, ConnectionError, subprocess.TimeoutExpired)) or any(fragment in message for fragment in (
        "timed out", "timeout", "connection reset", "connection refused", "temporarily unavailable",
        "temporary failure", "name resolution", "network is unreachable", "remote end closed", "econnreset",
        "rate limit", "429", "http error 500", "http error 502", "http error 503", "http error 504", "remote disconnected",
    )):
        return "transient"
    return "validation" if isinstance(exc, (ValueError, FileNotFoundError)) else "permanent"


def run_ai_review_batch(out_dir: str | Path, batch_id: str, run_token: str) -> dict:
    """Worker entry point; errors affect one item and are saved before continuing."""

    root = _root(out_dir)
    # Parent persists the PID before releasing this lock.
    with file_lock(root / ".ai-review" / "control", timeout=30):
        state = _read(root, batch_id)
        if state.get("run_token") != run_token:
            raise RuntimeError("审核 worker 标识已过期")
        def begin(current: dict) -> None:
            current.update(status="running", pid=os.getpid(), process_start_id=_identity(os.getpid()))
        _update(root, batch_id, begin)

    reading = state.get('reading', False)
    existing = (load_cooking_review if state.get('cooking_review') else load_cover_review if state.get('cover_review')
                else load_reading if reading else load_ai_review)
    process = suggest_reading if reading else review_recipe

    def run_item(pending: int, state: dict) -> None:
        name = state["items"][pending]["folder"]
        def starting(current: dict) -> None:
            current["items"][pending].update(status="running", started_at=_now(), error=None)
            current["current_folder"] = name
        _update(root, batch_id, starting)
        try:
            item = state['items'][pending]
            folder = _folder(root, name, allow_raw='prepared_review' in item and not reading)
            if state.get("kitchen_finalize"):
                skip = not needs_finalization(folder, revisit=not state["only_pending"])
            else:
                skip = state["only_pending"] and (corrections_applied(folder, item['correction_review'])
                                                   if state.get('correction_review') else existing(folder) is not None)
            if skip:
                result = {"status": "skipped", "error": None, "error_kind": None}
            else:
                for retry_index in range(state.get("max_attempts", 3)):
                    def attempt_start(current: dict) -> None:
                        attempts = current["items"][pending].setdefault("attempts", [])
                        attempts.append({"attempt": len(attempts) + 1, "started_at": _now(), "status": "running",
                                         "provider": state["provider"], "llm_options": dict(state["llm_options"]),
                                         "run_token": run_token})
                    _update(root, batch_id, attempt_start)
                    try:
                        details = {}
                        if state.get("kitchen_finalize"):
                            review, details = finalize(folder, provider=state["provider"],
                                                       check_images=state["check_images"], **state["llm_options"])
                        elif state.get('correction_review'):
                            review = save_corrections(folder, item['correction_review'], provider=state['provider'])
                        elif state.get('cooking_review'):
                            review = save_cooking_review(folder, item['cooking_review'], provider=state['provider'])
                        elif state.get('cover_review'):
                            review = save_cover_review(folder, item['cover_review'], provider=state['provider'])
                        elif reading and 'reading_revision' in state['items'][pending]:
                            review = save_revision(folder, state['items'][pending]['reading_revision'], provider=state['provider'])
                        elif not reading and 'prepared_review' in item:
                            review = review_recipe(folder, provider=state["provider"], only_pending=state["only_pending"],
                                                   prepared=item['prepared_review'], **state["llm_options"])
                        else:
                            review = process(folder, provider=state["provider"], only_pending=state["only_pending"], **state["llm_options"])
                    except Exception as exc:
                        kind = _error_kind(exc)
                        result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:2000], "error_kind": kind}
                        def attempt_failed(current: dict) -> None:
                            current["items"][pending]["attempts"][-1].update(result, finished_at=_now())
                        _update(root, batch_id, attempt_failed)
                        if (kind != 'transient' and not (reading and kind == 'validation')) or retry_index + 1 >= state.get('max_attempts', 3):
                            break
                        delay = min(30.0, state.get("retry_base_seconds", 1.0) * 2 ** retry_index)
                        def retrying(current: dict) -> None:
                            current["items"][pending]["attempts"][-1]["retry_delay_seconds"] = delay
                        _update(root, batch_id, retrying)
                        time.sleep(delay)
                    else:
                        result = {"status": "completed", "error": None, "error_kind": None,
                                  "classification": review["classification"], "review_status": review["status"],
                                  "visibility": review["visibility"], **details}
                        if state.get('cover_review'):
                            result['cover_verdict'] = review['cover_review']['verdict']
                        if state.get('cooking_review'):
                            result['cooking_verdict'] = review['cooking_review']['verdict']
                        if state.get('correction_review'):
                            plans = item['correction_review']['items']
                            result['corrected_items'] = [key for key, plan in plans.items() if not plan.get('verify')]
                            result['verified_items'] = [key for key, plan in plans.items() if plan.get('verify')]
                        def attempt_done(current: dict) -> None:
                            current["items"][pending]["attempts"][-1].update(status="completed", finished_at=_now(), error=None)
                        _update(root, batch_id, attempt_done)
                        break
        except Exception as exc:
            result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:2000], "error_kind": _error_kind(exc)}
        def finished(current: dict) -> None:
            if current.get("run_token") != run_token:
                raise RuntimeError("审核 worker 标识已过期")
            current["items"][pending].update(result, finished_at=_now())
            current["run_processed"] = current.get("run_processed", 0) + 1
            current['current_folder'] = next((item['folder'] for item in current['items'] if item['status'] == 'running'), None)
            current["consecutive_failures"] = current.get("consecutive_failures", 0) + 1 if result["status"] == "failed" else 0
            if (result.get("error_kind") == "configuration" or
                    current["consecutive_failures"] >= current.get("consecutive_failure_limit", 5)):
                current.update(stop_requested=True, pause_reason=("configuration" if result.get("error_kind") == "configuration" else "consecutive_failures"),
                               error=("模型配置错误，请修正配置后重试" if result.get("error_kind") == "configuration" else "连续失败已达到阈值，自动暂停以避免重复消耗"),
                               finished_at=_now())
        _update(root, batch_id, finished)
        print(f"{_now()} {name}: {result['status']}", flush=True)

    def finish(current: dict) -> None:
        paused = current['pending'] or current.get('pause_reason') in ('configuration', 'consecutive_failures')
        current.update(status='paused' if paused else 'completed_with_errors' if current['failed'] else 'completed',
                       current_folder=None, finished_at=_now())
        if paused and not current.get('pause_reason'):
            current['pause_reason'] = 'requested' if current.get('stop_requested') else 'batch_limit'

    workers = state.get('workers', 1)
    running = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            state = _read(root, batch_id)
            if state.get('run_token') != run_token:
                return state
            slots = workers - len(running)
            if state.get('run_limit'):
                in_progress = sum(state['items'][index]['status'] in ('pending', 'running') for index in running.values())
                slots = min(slots, state['run_limit'] - state['run_processed'] - in_progress)
            if not state.get('stop_requested') and slots > 0:
                pending = [index for index, item in enumerate(state['items'])
                           if item['status'] == 'pending' and index not in running.values()]
                for index in pending[:slots]:
                    running[pool.submit(run_item, index, state)] = index
            if not running:
                return _update(root, batch_id, finish)
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                running.pop(future)
                future.result()
