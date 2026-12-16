"""Run new creator uploads through generation, AI review, cover selection, and indexing."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import os
import re
import subprocess
import sys
import time
import uuid

from .batch_runner import _pid_is_alive, _process_start_id
from .data_paths import DATA_DIR_ENV, creators_dir, data_root, state_dir
from .storage import atomic_write_json, file_lock, read_json

_PROCESSES: dict[str, subprocess.Popen] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _root(project_root: str | Path) -> Path:
    return Path(project_root).expanduser().resolve()


def _task_path(project_root: str | Path, task_id: str) -> Path:
    if not re.fullmatch(r"full-[0-9a-f]{16}", task_id):
        raise ValueError("完整更新任务标识无效")
    return state_dir(project_root) / "full-refresh" / f"{task_id}.json"


def _write(project_root: Path, state: dict) -> dict:
    state["updated_at"] = _now()
    atomic_write_json(_task_path(project_root, state["id"]), state, backup=False)
    return state


def get_task(project_root: str | Path, task_id: str) -> dict:
    return read_json(_task_path(project_root, task_id), expected_type=dict)


def list_tasks(project_root: str | Path) -> list[dict]:
    root = state_dir(project_root) / "full-refresh"
    if not root.is_dir() or root.is_symlink():
        return []
    result = []
    for path in sorted(root.glob("full-*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        if path.is_symlink():
            continue
        state = read_json(path, expected_type=dict)
        process = _PROCESSES.get(state["id"])
        pid = state.get("pid")
        active = state.get("status") in {"queued", "running"} and (
            (process is not None and process.poll() is None)
            or (type(pid) is int and _pid_is_alive(pid)
                and state.get("process_start_id") == _process_start_id(pid))
        )
        if state.get("status") in {"queued", "running"} and not active:
            state.update(status="interrupted", error="完整更新进程已退出，可重新启动更新", active=False)
            _write(_root(project_root), state)
            active = False
        result.append({**state, "active": active})
    return result


def _new_video_urls(project_root: Path, out_dir: str | Path, store) -> list[str]:
    from .link_only import canonical_video_urls, records
    links_root = creators_dir(project_root)
    urls = []
    if links_root.is_dir():
        for path in sorted(links_root.glob("*/video_links.txt")):
            if path.is_symlink() or path.parent.is_symlink():
                continue
            urls.extend(path.read_text(encoding="utf-8-sig").splitlines())
    canonical = canonical_video_urls(urls) if urls else []
    excluded = records(Path(out_dir))
    classifications = {
        item["source_key"]: item.get("classification")
        for item in store.list_video_sources()
    }
    existing = {}
    from .history import is_complete_output, scan_history
    from .mobile_sync import normalize_source_url
    from .review_policy import reviewed_source_outcome
    for item in scan_history(out_dir):
        if reviewed_source_outcome(item.output_folder) in {"non_recipe", "technique"}:
            existing[normalize_source_url(item.source_url)] = True
        if item.source_output_folder == item.output_folder and item.status == "done" and is_complete_output(item.output_folder):
            existing[normalize_source_url(item.source_url)] = True
    return [
        url for url in canonical
        if url not in excluded and normalize_source_url(url) not in existing
        and classifications.get(normalize_source_url(url)) not in {"non_recipe", "technique"}
    ]


def start_task(project_root: str | Path, out_dir: str | Path, *, selected_urls=None) -> dict:
    root = _root(project_root)
    task_root = state_dir(root) / "full-refresh"
    task_root.mkdir(parents=True, exist_ok=True)
    with file_lock(task_root / "control", timeout=15):
        active = next((item for item in list_tasks(root) if item.get("active")), None)
        if active:
            return {**active, "already_running": True}
        from .mobile_sync import MobileSyncStore
        store = MobileSyncStore(root, out_dir=out_dir)
        urls = _new_video_urls(root, out_dir, store)
        if selected_urls is not None:
            selected = set(selected_urls)
            urls = [url for url in urls if url in selected]
        stamp = _now()
        task_id = "full-" + uuid.uuid4().hex[:16]
        state = {
            "id": task_id,
            "batch_id": task_id,
            "kind": "full-refresh",
            "title": "新增视频完整处理并更新数据库",
            "status": "queued" if urls else "completed",
            "active": bool(urls),
            "pid": os.getpid(),
            "process_start_id": _process_start_id(os.getpid()),
            "phase": "queued" if urls else "indexed",
            "created_at": stamp,
            "updated_at": stamp,
            "finished_at": None if urls else stamp,
            "out_dir": str(Path(out_dir).resolve()),
            "total": len(urls),
            "processed": 0,
            "urls": urls,
            "items": [{"url": url, "status": "pending"} for url in urls],
            "children": {},
            "log_path": str(_task_path(root, task_id).with_suffix(".log")),
            "steps": [{"name": name, "status": "pending"} for name in ("菜谱生成", "AI 审核", "封面候选", "更新数据库")],
            "needs_review": 0,
            "error": None,
        }
        _write(root, state)
        if not urls:
            store.index_recipes()
            return state
        log_path = _task_path(root, task_id).with_suffix(".log")
        env = {**os.environ, DATA_DIR_ENV: str(data_root(root))}
        package = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (package, env.get("PYTHONPATH"))))
        command = ([sys.executable, "--admin-full-refresh-worker", str(root), task_id]
                   if getattr(sys, "frozen", False)
                   else [sys.executable, "-m", "bili_recipe_notes.admin_full_refresh", str(root), task_id])
        try:
            with file_lock(_task_path(root, task_id)), log_path.open("ab") as log:
                process = subprocess.Popen(
                    command, cwd=package, env=env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=log, start_new_session=os.name != "nt",
                )
                _PROCESSES[task_id] = process
                state.update(status="running", active=True, pid=process.pid,
                             process_start_id=_process_start_id(process.pid))
                _write(root, state)
        except Exception as exc:
            state.update(status="failed", active=False, error=str(exc), finished_at=_now())
            _write(root, state)
            raise
        return state


def _update(root: Path, task_id: str, **changes) -> dict:
    path = _task_path(root, task_id)
    with file_lock(path):
        state = read_json(path, expected_type=dict)
        state.update(changes)
        return _write(root, state)


def _run_ai_queue(queue, list_states, resume, out_dir):
    identity = queue["batch_id"]
    while queue["status"] in {"pending", "running", "queued", "paused"}:
        states = list_states(out_dir)
        queue = next(item for item in states if item["batch_id"] == identity)
        if queue["status"] == "pending" and not any(item["active"] for item in states):
            try:
                queue = resume(out_dir, identity)
            except RuntimeError:
                if not any(item["active"] for item in list_states(out_dir)):
                    raise
        if queue["status"] in {"pending", "running", "queued", "paused"}:
            time.sleep(5)
    if queue["status"] not in {"completed", "completed_with_errors"}:
        raise RuntimeError(queue.get("error") or f"子任务 {identity} 已中断")
    return queue


def run_task(project_root: str | Path, task_id: str) -> dict:
    from . import admin_tasks as tasks
    from .admin_common import AdminContext
    from .mobile_sync import MobileSyncStore
    from .output_layout import iter_dish_output_folders
    from .review_policy import load_ai_review
    from .data_paths import resolve_stored_path

    root = _root(project_root)
    state = get_task(root, task_id)
    out_dir = Path(state["out_dir"])
    children = state["children"]
    steps = state["steps"]

    def phase(index, name):
        steps[index]["status"] = "running"
        _update(root, task_id, phase=name, current=steps[index]["name"], steps=steps)

    try:
        store = MobileSyncStore(root, out_dir=out_dir)
        ctx = AdminContext(store, None)
        config = ctx.config()
        phase(0, "generation")
        generation = tasks._start(ctx, tasks.StartTask(kind="generation", urls=state["urls"]))
        children["generation"] = generation["id"]
        _update(root, task_id, children=children)
        while generation["status"] in {"running", "queued", "paused", "pending"}:
            time.sleep(5)
            generation = tasks._generation_state(ctx, tasks.load_batch_state(children["generation"], root), detail=True)
        if generation["status"] not in {"completed", "completed_with_errors"}:
            raise RuntimeError(generation.get("error") or "生成任务中断")

        items = []
        targets = {}
        for result in generation["items"]:
            item = {key: result.get(key) for key in ("url", "status", "error")}
            items.append(item)
            if not result.get("output_folder") or item["status"] == "failed":
                continue
            folder = resolve_stored_path(result["output_folder"], root)
            if folder.is_relative_to(out_dir):
                for dish in [folder, *iter_dish_output_folders(folder)]:
                    if (dish / "recipe.json").is_file():
                        targets[dish] = item
                        item["status"] = "running"
        steps[0]["status"] = generation["status"]
        _update(root, task_id, items=items)
        phase(1, "review")
        review = tasks.reviews.start_ai_review_batch(out_dir, folders=list(targets), create_only=True,
                                                     **tasks._llm_options(config))
        children["review"] = review["batch_id"]
        _update(root, task_id, children=children)
        review = _run_ai_queue(review, tasks.reviews.list_ai_review_batches, tasks.reviews.resume_ai_review_batch, out_dir)
        steps[1]["status"] = review["status"]
        eligible = []
        for dish, item in targets.items():
            if load_ai_review(dish) is None:
                item.update(status="failed", error="未获得有效的 AI 审核结果")
            else:
                eligible.append(dish)
        _update(root, task_id, items=items)
        phase(2, "frames")
        frames = tasks.frames.start_frame_selection_batch(
            out_dir, limit=None, folders=eligible, create_only=True, cookies=config.cookies,
            backend="remote", remote_host="swenz@10.21.176.48", remote_engine="vllm",
        )
        children["frames"] = frames["batch_id"]
        _update(root, task_id, children=children)
        frames = _run_ai_queue(frames, tasks.frames.list_frame_selection_batches,
                               tasks.frames.resume_frame_selection_batch, out_dir)
        for result in frames["items"]:
            if result["status"] == "failed":
                targets[out_dir / result["folder"]].update(status="failed", error=result.get("error"))
        steps[2]["status"] = frames["status"]
        phase(3, "indexing")
        indexed = store.index_recipes()
        for item in items:
            if item["status"] == "running":
                item["status"] = "completed"
        errors = [error["error"] for error in indexed.get("errors", [])]
        steps[3]["status"] = "completed_with_errors" if errors else "completed"
        failed = any(item["status"] == "failed" for item in items) or bool(errors)
        _update(root, task_id, status="completed_with_errors" if failed else "completed", active=False,
                current=None, phase="indexed", finished_at=_now(), items=items, steps=steps,
                needs_review=frames.get("needs_review", 0), error="；".join(errors[:3]) or None)
    except Exception as exc:
        for step in steps:
            if step["status"] == "running":
                step["status"] = "failed"
        _update(root, task_id, status="failed", active=False, steps=steps, finished_at=_now(), error=str(exc))
    return get_task(root, task_id)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        raise ValueError("完整更新任务参数无效")
    state = run_task(args[0], args[1])
    return 0 if state["status"] in {"completed", "completed_with_errors"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
