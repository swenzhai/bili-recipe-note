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
from .automation import Automation, read_state

_PROCESSES: dict[str, subprocess.Popen] = {}
STAGES = {'generation': '菜谱生成', 'review': 'AI 整理做法并检查', 'frames': '成品选帧', 'illustrations': '补充示意图',
          'dish-info': '菜品介绍', 'indexing': '更新数据库'}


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
    from .link_only import canonical_video_urls
    links_root = creators_dir(project_root)
    urls = []
    if links_root.is_dir():
        for path in sorted(links_root.glob("*/video_links.txt")):
            if path.is_symlink() or path.parent.is_symlink():
                continue
            urls.extend(path.read_text(encoding="utf-8-sig").splitlines())
    canonical = canonical_video_urls(urls) if urls else []
    return missing_urls(canonical, out_dir, store)


def missing_urls(canonical, out_dir, store):
    """Preview and execution share one check of all selected sources, including multi-dish videos."""
    from .link_only import records, reason_for
    if not canonical:
        return []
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
        if not reason_for(excluded, url) and normalize_source_url(url) not in existing
        and classifications.get(normalize_source_url(url)) not in {"non_recipe", "technique"}
    ]


def start_task(project_root: str | Path, out_dir: str | Path, *, selected_urls=None, resume_id=None, use_current=False, input_urls=None) -> dict:
    root = _root(project_root)
    task_root = state_dir(root) / "full-refresh"
    task_root.mkdir(parents=True, exist_ok=True)
    with file_lock(task_root / "control", timeout=15):
        active = next((item for item in list_tasks(root) if item.get("active")), None)
        if active:
            if input_urls is not None and not set(input_urls).issubset(active.get("urls", [])):
                raise ValueError("另一批视频正在处理，请等它结束后再提交这批链接")
            return {**active, "already_running": True}
        from .mobile_sync import MobileSyncStore
        store = MobileSyncStore(root, out_dir=out_dir)
        previous = get_task(root, resume_id) if resume_id else None
        if previous and (previous['out_dir'] != str(Path(out_dir).resolve()) or previous['status'] not in {
            'interrupted', 'failed', 'completed_with_errors', 'paused',
        }):
            raise ValueError('仅可继续当前菜谱库的暂停、失败或中断任务')
        if previous:
            urls = previous['urls']
        elif input_urls is not None:
            from .video_sources import canonical_video_urls
            urls = missing_urls(canonical_video_urls(input_urls), out_dir, store)
        else:
            urls = _new_video_urls(root, out_dir, store)
        if selected_urls is not None:
            selected = set(selected_urls)
            urls = [url for url in urls if url in selected]
        stamp = _now()
        task_id = resume_id or 'full-' + uuid.uuid4().hex[:16]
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
            "steps": [{'key': key, 'name': name, 'status': 'pending'} for key, name in STAGES.items()],
            'policy': read_state(root)['policy'],
            "needs_review": 0,
            "error": None,
        }
        if previous:
            state.update(created_at=previous['created_at'], children=previous['children'], items=previous['items'],
                         scopes=previous.get('scopes', {}), resuming=True, use_current=use_current)
            if not use_current and previous.get('policy'):
                state['policy'] = previous['policy']
            for step, old in zip(state['steps'], previous['steps']):
                if old.get('key') == step['key']:
                    step.update(old)
        _write(root, state)
        if not urls:
            for step in state['steps']:
                step['status'] = 'skipped'
            try:
                result = store.index_recipes()
            except Exception as exc:
                state.update(status='failed', error=str(exc))
                state['steps'][-1]['status'] = 'failed'
                return _write(root, state)
            state['steps'][-1]['status'] = 'completed_with_errors' if result['errors'] else 'completed'
            state.update(report={'新增来源': 0, '索引更新': result['changed'], '索引移除': result['deleted'],
                                 '索引异常': len(result['errors'])}, errors=result['errors'], status=state['steps'][-1]['status'])
            return _write(root, state)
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


class ChildPaused(RuntimeError):
    pass


def _run_ai_queue(queue, list_states, resume, out_dir, *, retry, options, waiting, lookup=None):
    identity = queue['batch_id']
    while True:
        status = queue['status']
        if status == 'completed' or (status == 'completed_with_errors' and not retry):
            return queue
        if status == 'paused' and not retry:
            reason = queue.get('error') or queue.get('pause_reason') or '已手动暂停'
            raise ChildPaused(f'子任务 {identity} 暂停，{reason}')
        if status in {'failed', 'interrupted'} and not retry:
            raise RuntimeError(queue.get('error') or f'子任务 {identity} 已中断')
        states = [] if lookup else list_states(out_dir)
        queue = lookup(out_dir, identity) if lookup else next((item for item in states if item['batch_id'] == identity), None)
        if queue is None:
            raise RuntimeError(f'未找到子任务 {identity}')
        if queue['status'] != status:
            retry = False
            continue
        if status in {'pending', 'paused', 'interrupted', 'failed', 'completed_with_errors'}:
            if lookup:
                from .ai_review_runner import iter_ai_review_batches
                states = iter_ai_review_batches(out_dir, active_only=True)
            active = next((item for item in states if item.get('active')), None)
            if active:
                waiting(f"等待同类子任务 {active['batch_id']} 释放资源")
            else:
                waiting(None)
                started = resume(out_dir, identity, retry_failed=retry, **options)
                if started['batch_id'] == identity:
                    queue = started
                    retry = False
                    if queue['status'] == 'pending':
                        raise RuntimeError('子任务未能启动')
                    continue
        elif status not in {'queued', 'running'}:
            raise RuntimeError(f'子任务状态无效 {status}')
        else:
            retry = False
        time.sleep(5)


def run_task(project_root: str | Path, task_id: str) -> dict:
    from . import admin_tasks as tasks
    from .cover_policy import automatic_cover
    from .quality import browsing_quality
    from .admin_common import AdminContext
    from .mobile_sync import MobileSyncStore
    from .output_layout import iter_dish_output_folders
    from .review_policy import load_ai_review, review_input_fingerprint
    from .data_paths import resolve_stored_path

    root = _root(project_root)
    state = get_task(root, task_id)
    out_dir = Path(state["out_dir"])
    children = state["children"]
    steps = state["steps"]
    policy = Automation.model_validate(state.get('policy', {}))
    resuming = state.get('resuming', False)
    current = state.get('use_current', False)
    waiting_for = None

    def waiting(message):
        nonlocal waiting_for
        if message != waiting_for:
            _update(root, task_id, waiting=message)
            waiting_for = message

    def phase(index, name):
        steps[index]["status"] = "running"
        _update(root, task_id, phase=name, current=steps[index]["name"], steps=steps, waiting=None)

    def run_queue(key, folders, options, *, enabled=True):
        index = list(STAGES).index(key)
        phase(index, key)
        if not enabled or not folders:
            steps[index]['status'] = 'skipped'
            return {'items': []}
        kind = 'frames' if key == 'illustrations' else key
        create, listing, resume = {
            'review': (tasks.reviews.start_ai_review_batch, tasks.reviews.list_ai_review_batches, tasks.reviews.resume_ai_review_batch),
            'frames': (tasks.frames.start_frame_selection_batch, tasks.frames.list_frame_selection_batches, tasks.frames.resume_frame_selection_batch),
            'dish-info': (tasks.introductions.start_dish_info_batch, tasks.introductions.list_dish_info_batches, tasks.introductions.resume_dish_info_batch),
        }[kind]
        scope = {}
        for folder in folders:
            try:
                fingerprint = review_input_fingerprint(folder)
            except (ValueError, OSError, TypeError):
                fingerprint = None
            scope[folder.relative_to(out_dir).as_posix()] = fingerprint
        lookup = tasks.reviews.get_ai_review_batch if kind == "review" else None
        previous = None
        if key in children:
            previous = lookup(out_dir, children[key]) if lookup else next(
                (row for row in listing(out_dir) if row['batch_id'] == children[key]), None)
        if previous and (state.get('scopes', {}).get(key) != scope or None in scope.values()):
            if previous.get('active'):
                raise ChildPaused('菜谱范围已改变，请等待原子任务完成后继续')
            previous = None
        finalize = {"kitchen_finalize": True, "check_images": True, "workers": 2} if key == "review" else {}
        queue = previous or create(out_dir, limit=None, folders=folders, create_only=True, **options, **finalize)
        children[key] = queue['batch_id']
        state.setdefault('scopes', {})[key] = scope
        _update(root, task_id, children=children, scopes=state['scopes'])
        queue = _run_ai_queue(queue, listing, resume, out_dir, retry=bool(resuming and previous),
                              options=options if current else {}, waiting=waiting, lookup=lookup)
        steps[index].update(status=queue['status'], processed=len(queue['items']), failed=queue.get('failed', 0))
        for result in queue['items']:
            if result['status'] == 'failed' and out_dir / result['folder'] in targets:
                targets[out_dir / result['folder']].update(status='failed', error=result.get('error') or STAGES[key] + '失败')
        _update(root, task_id, steps=steps, items=items)
        return queue

    try:
        store = MobileSyncStore(root, out_dir=out_dir)
        ctx = AdminContext(store, None)
        config = ctx.config()
        phase(0, "generation")
        if 'generation' in children:
            generation = tasks._find(ctx, 'generation', children['generation'])
            if generation['status'] in {'failed', 'interrupted', 'paused', 'pending', 'completed_with_errors'}:
                action = 'retry' if generation['status'] == 'completed_with_errors' else 'resume'
                generation = tasks._generation_action(ctx, children['generation'], action, tasks.TaskAction(use_current_config=current))
        else:
            generation = tasks._start(ctx, tasks.StartTask(kind="generation", urls=state["urls"]))
        children["generation"] = generation["id"]
        _update(root, task_id, children=children)
        while generation["status"] in {"running", "queued", "pending"}:
            time.sleep(5)
            generation = tasks._generation_state(ctx, tasks.load_batch_state(children["generation"], root), detail=True)
        if generation['status'] == 'paused':
            raise ChildPaused('采集与生成已暂停，继续后将复用已完成的菜谱')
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
        audit = run_queue('review', list(targets), tasks._llm_options(config))
        eligible = []
        scores = []
        visibility = store.recipe_visibility_states(list(targets))
        for dish, item in targets.items():
            report = browsing_quality(dish)
            scores.append(report.score)
            item.setdefault('quality', []).append({'dish': dish.name, 'score': report.score, 'summary': report.summary})
            if load_ai_review(dish) is None:
                item.update(status="failed", error="未获得有效的 AI 审核结果")
            elif visibility.get(str(dish), {}).get('visible'):
                eligible.append(dish)
        _update(root, task_id, items=items)
        frames = run_queue('frames', eligible, {**policy.frame_options(), 'cookies': config.cookies})
        missing = [folder for folder in eligible if not automatic_cover(folder, out_dir)] if policy.generate_missing else []
        generated = run_queue('illustrations', missing, {'backend': 'flux', 'generation_reference': True,
                              'generation_auto_reference': True}, enabled=policy.generate_missing)
        run_queue('dish-info', eligible, tasks._llm_options(config), enabled=policy.introductions)
        phase(5, 'indexing')
        indexed = store.index_recipes()
        for item in items:
            if item["status"] == "running":
                item["status"] = "completed"
        errors = [error["error"] for error in indexed.get("errors", [])]
        steps[5]["status"] = "completed_with_errors" if errors else "completed"
        failed = any(item["status"] == "failed" for item in items) or bool(errors)
        report = {'新增来源': len(items), '检查菜谱': len(scores), '平均质量分': round(sum(scores) / len(scores), 1) if scores else 0,
                  '可照做': sum(row.get("cooking_verdict") == "ready" for row in audit["items"]),
                  '仅供参考': sum(row.get("cooking_verdict") == "reference" for row in audit["items"]),
                  '新增纠正项': sum(len(row.get("corrected_items", [])) for row in audit["items"]),
                  '仍需核实': sum(bool(row.get("needs_confirmation")) for row in audit["items"]),
                  '索引更新': indexed['changed'], '索引移除': indexed['deleted'], '索引异常': len(errors),
                  '无匹配原帧': frames.get('not_found', 0), '生成示意图': generated.get('needs_review', 0)}
        _update(root, task_id, status="completed_with_errors" if failed else "completed", active=False,
                current=None, phase="indexed", finished_at=_now(), items=items, steps=steps,
                report=report, needs_review=frames.get('needs_review', 0) + generated.get('needs_review', 0),
                error="；".join(errors[:3]) or None)
    except ChildPaused as exc:
        for step in steps:
            if step['status'] == 'running':
                step['status'] = 'paused'
        _update(root, task_id, status='paused', active=False, steps=steps, waiting=str(exc), error=None)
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
