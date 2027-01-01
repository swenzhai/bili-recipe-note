"""Read-only task list projections. Never turn a past error into a fabricated success."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone

from . import ai_review_runner as reviews
from .batch_consolidation import item_has_result, video_key
from .data_paths import resolve_stored_path
from .file_cache import file_fingerprint, fingerprint_is_stable

ACTIVE = {"queued", "starting", "running", "pausing", "stopping"}


def _after(newer, older):
    def date(value):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    try:
        return date(newer) > date(older)
    except (ValueError, TypeError):
        return False


def _mark(result, found, total):
    if found:
        result["resolved_later"] = found
        result["superseded"] = (found == total and not result.get("needs_review")
                                and not result.get("not_found") and result["status"] not in ACTIVE)


def generation_results(states):
    """Retain references to possible later successes only for URLs with a failure or pending job."""
    targets = {video_key(item.url) for batch in states for item in batch.items
               if item.status not in {"done", "skipped", "uncertain", "technique", "non_recipe"}}
    results = defaultdict(list)
    for batch in states:
        for item in batch.items:
            if (item.status in ("done", "raw_ready") or any(v.status == "done" for v in item.stages.values())):
                key = video_key(item.url)
                if key in targets and item.output_folder:
                    results[key].append((batch.batch_id, item))
    return results


def annotate_generation(ctx, result, state, options, items, results):
    if not results or result["status"] in ACTIVE or not options.get("skip_existing", True):
        return
    stage = options.get("target_stage", "recipe")
    total = found = 0
    for original, item in zip(state.items, items):
        if item["status"] not in {"pending", "failed", "running"}:
            continue
        total += 1
        cutoff = original.stages[stage].finished_at or original.finished_at or state.updated_at or state.created_at
        for job_id, other in results.get(video_key(original.url), []):
            if (state.batch_id == job_id or (other.stages[stage].status != "done"
                    and not (stage == "recipe" and other.status == "done"))):
                continue
            if not _after(other.stages[stage].finished_at or other.finished_at, cutoff):
                continue
            actual = resolve_stored_path(other.output_folder, ctx.store.project_root)
            if item_has_result(replace(other, output_folder=str(actual)), options, ctx.root):
                item["resolved_by"] = job_id
                found += 1
                break
    _mark(result, found, total)


def annotate_review(root, result, batch):
    from .review_policy import get_review_state

    if result["status"] in ACTIVE or not (result["failed"] or result["pending"]):
        return
    total = found = 0
    for item in batch["items"]:
        if item["status"] not in {"pending", "failed", "running"}:
            continue
        total += 1
        cutoff = item.get("finished_at") or batch.get("updated_at") or batch["created_at"]
        try:
            folder = reviews._folder(root, item["folder"], allow_raw="prepared_review" in item)
            current = get_review_state(folder)
            if not current["ai_valid"]:
                continue
            ai = current["ai_review"]
            if batch.get("correction_review"):
                prepared = item["correction_review"]
                if not reviews.corrections_applied(folder, prepared):
                    continue
                applied = {**current["ai_corrections"], **current["ai_verifications"]}
                if not all(_after(applied[k].get("reviewed_at"), cutoff) for k in prepared["bindings"]):
                    continue
            elif (batch.get("reading") or batch.get("cooking_review") or batch.get("cover_review")
                    or batch.get("kitchen_finalize") or "prepared_review" in item):
                # Prepared evidence, custom captions and cover choices require a matching result.
                continue
            elif not _after(ai.get("reviewed_at"), cutoff):
                continue
            found += 1
        except (TypeError, KeyError, OSError, ValueError):
            continue
    _mark(result, found, total)


def review_summaries(ctx, summarize, active_only):
    """Cache only small, finished projections. Re-evaluate errors and running jobs every time."""
    root = reviews._root(ctx.root)
    reviews._reap_finished_processes()
    previous, pending = ctx.review_history or {}, {}
    for path in (root / ".ai-review").glob("*.json"):
        try:
            stamp = file_fingerprint(reviews._state_path(root, path.stem))
            cached = previous.get(path)
            if cached and cached[0] == stamp and stamp and fingerprint_is_stable(stamp):
                pending[path] = cached
                if cached[1] is not None:
                    if not active_only:
                        yield cached[1]
                    continue
                if active_only:
                    continue
            if active_only and reviews._inactive_header(path):
                if stamp and fingerprint_is_stable(stamp):
                    pending[path] = (stamp, None)
                continue
            batch = reviews._current_state(root, path.stem)
            if not batch or (active_only and not batch["active"]):
                continue
            summary = summarize("review", batch)
            if not batch["active"] and summary["status"] == "completed" and not summary["failed"] and not summary["pending"]:
                if stamp and fingerprint_is_stable(stamp) and stamp == file_fingerprint(path):
                    pending[path] = (stamp, summary)
            else:
                annotate_review(root, summary, batch)
            yield summary
        except (OSError, ValueError, TypeError, KeyError):
            continue
    ctx.review_history = pending


def matches(task, scope):
    if scope == "active":
        return task["status"] in ACTIVE
    if scope == "completed":
        return task["status"] == "completed"
    if scope == "superseded":
        return bool(task.get("superseded"))
    if scope == "attention":
        return not task.get("superseded") and bool(
            task["failed"] or task.get("needs_review") or task.get("not_found")
            or task["status"] in ("paused", "interrupted", "failed"))
    if scope == "pending":
        return not task.get("superseded") and bool(task["status"] == "pending" or task.get("pending"))
    return True
