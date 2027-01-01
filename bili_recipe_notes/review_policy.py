"""Versioned AI evidence, independent human decisions, and one display policy."""
from __future__ import annotations

from .output_layout import review_location

import hashlib
import base64
import json
import math
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .file_cache import read_json_cached, file_sha256
from .storage import atomic_write_json, file_lock

AI_REVIEW_FILE_NAME = "recipe.ai-review.json"
AI_REVIEW_SCHEMA_VERSION = 2
AI_REVIEW_RULES_VERSION = "recipe-audit-2"
AI_REVIEW_PROMPT_VERSION = "recipe-audit-2"
AI_REVIEW_CLASSIFICATIONS = frozenset({"recipe", "non_recipe", "technique", "uncertain"})
AI_REVIEW_STATUSES = frozenset({"completed", "needs_review"})
_SECTIONS = ("ingredients", "seasonings", "steps")
_RECIPE_FIELDS = (
    "title", "source_url", "video_title", "uploader", "creator_name",
    "servings", "total_time", "difficulty", "ingredients", "seasonings", "tools", "prep_items",
    "shopping_list", "steps", "summary_tips", "uncertain_points",
    "dish_id", "source_time_ranges", "source_segment_ranges",
)
_SOURCE_FIELDS = ("title", "video_title", "description", "source_url", "webpage_url", "url", "id", "bvid", "uploader", "creator_name", "duration",
                  "dish_id", "source_time_ranges", "source_segment_ranges")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _semantic(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _semantic(item) for key, item in value.items()
                if not key.startswith(("screenshot_", "cover_")) and not key.endswith("_rating")
                and item is not None and item != "" and item != []}
    if isinstance(value, list):
        return [_semantic(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def read_review_inputs(output_folder: str | Path) -> dict[str, Any]:
    """Read exactly the semantic inputs supplied to the model; notes are renderings."""
    folder = Path(output_folder)
    recipe = _review_recipe_input(folder)
    if not isinstance(recipe, dict):
        raise ValueError("recipe.json 必须是对象")
    for section in _SECTIONS:
        if not isinstance(recipe.get(section, []), list):
            raise ValueError(f"recipe.json 的 {section} 必须是数组")
    transcript = read_json_cached(folder / "transcript.json") if (folder / "transcript.json").exists() else []
    if not isinstance(transcript, list) or not all(isinstance(item, dict) and isinstance(item.get("text"), str) for item in transcript):
        raise ValueError("字幕必须由包含 text 字符串的对象组成")
    source = read_json_cached(folder / "source.json") if (folder / "source.json").exists() else {}
    if not isinstance(source, dict):
        raise ValueError("source.json 必须是对象")
    return {
        "recipe": _semantic({key: recipe[key] for key in _RECIPE_FIELDS if key in recipe}),
        "transcript": [_semantic({key: item[key] for key in ("text", "start", "end", "start_time", "end_time") if key in item}) for item in transcript],
        "source": _semantic({key: source[key] for key in _SOURCE_FIELDS if key in source}),
    }


def _review_recipe_input(folder: Path) -> dict:
    if not (folder / "recipe.json").exists() and (folder / "transcript.json").is_file():
        if (folder / "dish-plan.json").exists():
            plan = read_json_cached(folder / "dish-plan.json")
            if isinstance(plan, dict) and plan.get("status") == "needs_review":
                return {}
        elif (folder / "source.json").is_file() and not (folder / "dishes").exists():
            source = read_json_cached(folder / "source.json")
            if isinstance(source, dict) and str(source.get("source_url") or "").strip():
                return {}
    return read_json_cached(folder / "recipe.json")


def fingerprint_review_inputs(inputs: dict[str, Any]) -> str:
    value = {"rules_version": AI_REVIEW_RULES_VERSION, "prompt_version": AI_REVIEW_PROMPT_VERSION,
             "content_fingerprint": fingerprint_review_content(inputs)}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def fingerprint_review_content(inputs: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def review_input_fingerprint(output_folder: str | Path) -> str:
    return fingerprint_review_inputs(read_review_inputs(output_folder))


def review_content_fingerprint(output_folder: str | Path) -> str:
    return fingerprint_review_content(read_review_inputs(output_folder))


def review_recipe_hash(output_folder: str | Path) -> str:
    """Legacy byte fingerprint, retained for v1 compatibility and provenance."""
    return file_sha256(Path(output_folder) / "recipe.json")


def load_review_record(output_folder: str | Path) -> dict[str, Any] | None:
    """Read the raw sidecar. Stale AI evidence does not erase human decisions."""
    try:
        value = read_json_cached(Path(output_folder) / AI_REVIEW_FILE_NAME)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _valid_evidence(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            return False
        if "start" in item:
            start = item["start"]
            if type(start) not in (int, float) or start < 0 or not math.isfinite(start):
                return False
    return True


_PROMOTIONAL = re.compile(r"广告|赞助|下单|购买|链接|折扣|优惠|三连|关注|点赞|带货|直播间|品牌合作|订阅|sponsor|subscribe", re.I)


def substantive_evidence(quote: dict) -> bool:
    lines = [re.sub(r"\s+", "", line) for line in quote["text"].splitlines()]
    text = "".join(lines)
    return len(text) >= 12 and len(set(lines)) == len(lines) and not _PROMOTIONAL.search(text)


def _adjacent_lines(lines: list[str], segments: list[dict]) -> bool:
    """A split sentence must cite each entire cue in order, with continuous timing."""
    if len(lines) != len(segments) or not all(lines):
        return False
    previous_end = None
    for line, segment in zip(lines, segments):
        if not isinstance(segment, dict) or line != str(segment.get("text") or "").strip():
            return False
        start = segment.get("start", segment.get("start_time"))
        end = segment.get("end", segment.get("end_time"))
        if not all(type(t) in (int, float) and math.isfinite(t) for t in (start, end)) or not 0 <= start < end:
            return False
        if previous_end is not None and not math.isclose(previous_end, start, rel_tol=0, abs_tol=0.001):
            return False
        previous_end = end
    return True


def evidence_matches(quote: dict, transcript: list[dict]) -> bool:
    text = re.sub(r"\s+", "", quote["text"])
    if not text:
        return False
    lines = quote["text"].strip().splitlines()
    for index, segment in enumerate(transcript):
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            continue
        start = segment.get("start", segment.get("start_time"))
        if "start" in quote and not (type(start) in (int, float) and abs(start - quote["start"]) <= 1):
            continue
        if text in re.sub(r"\s+", "", segment["text"]):
            return True
        if (len(lines) > 1 and "start" in quote and start == quote["start"]
                and _adjacent_lines(lines, transcript[index:index + len(lines)])):
            return True
    return False


def _verified_hiding_evidence(folder: Path, evidence: list[dict]) -> bool:
    try:
        transcript = read_json_cached(folder / "transcript.json")
    except (OSError, ValueError):
        return False
    if not isinstance(transcript, list) or not evidence:
        return False
    return any(map(substantive_evidence, evidence)) and all(evidence_matches(quote, transcript) for quote in evidence)


def _validated_review(folder: Path, review: dict | None, fingerprint: str | None) -> dict | None:
    try:
        # V1 stored only a recipe byte hash. Without a transcript/rules baseline
        # its evidence cannot be certified current; retain it for history and
        # independent manual decisions, and request a one-time upgrade review.
        if not review or type(review.get("schema_version")) is not int or review["schema_version"] != 2:
            return None
        if review.get("status") not in AI_REVIEW_STATUSES or review.get("classification") not in AI_REVIEW_CLASSIFICATIONS:
            return None
        if review.get("visibility") not in {"visible", "hidden"}:
            return None
        if review.get("visibility_override") not in {None, "visible", "hidden"}:
            return None
        confidence = review.get("confidence")
        if type(confidence) not in (int, float) or not 0 <= confidence <= 1 or not math.isfinite(confidence):
            return None
        if not isinstance(review.get("tags"), list) or not all(isinstance(tag, str) for tag in review["tags"]):
            return None
        if not isinstance(review.get("reason"), str) or not review["reason"].strip() or not _valid_evidence(review.get("evidence")):
            return None
        checks = review.get("item_checks")
        if not isinstance(checks, list):
            return None
        seen = set()
        for item in checks:
            if not isinstance(item, dict):
                return None
            key = item.get("id")
            if not isinstance(key, str) or not re.fullmatch(r"(?:ingredients|seasonings|steps):\d+", key):
                return None
            if key in seen or item.get("verdict") not in {"supported", "needs_review"} or not isinstance(item.get("reason"), str):
                return None
            seen.add(key)
        recipe = _review_recipe_input(folder)
        if not isinstance(recipe, dict) or any(not isinstance(recipe.get(section, []), list) for section in _SECTIONS):
            return None
        expected = {f"{section}:{index}" for section in _SECTIONS for index, _ in enumerate(recipe.get(section, []))}
        if not seen <= expected or (review["classification"] == "recipe" and seen != expected):
            return None
        if review["status"] == "completed" and any(item["verdict"] == "needs_review" for item in checks):
            return None
        if (not fingerprint or review.get("input_fingerprint") != fingerprint
                or review.get("rules_version") != AI_REVIEW_RULES_VERSION):
                return None
        if (review["status"] == "completed" and review["visibility"] == "hidden"
                and review["classification"] in {"non_recipe", "technique"}
                and not _verified_hiding_evidence(folder, review["evidence"])):
            return None
        return review
    except (OSError, ValueError, TypeError, OverflowError):
        return None


def load_ai_review(output_folder: str | Path) -> dict[str, Any] | None:
    folder = Path(output_folder)
    record = load_review_record(folder)
    fingerprint = None
    if record and record.get("schema_version") == 2:
        try:
            fingerprint = review_input_fingerprint(folder)
        except (OSError, ValueError, TypeError):
            return None
    return _validated_review(folder, record, fingerprint)


def ai_review_is_hidden(review: dict[str, Any] | None) -> bool:
    """Compatibility helper; callers should pass a validated AI result."""
    if not review:
        return False
    override = review.get("visibility_override")
    if override in ("visible", "hidden"):
        return override == "hidden"
    return bool(review.get("status") == "completed" and review.get("classification") in {"non_recipe", "technique"}
                and review.get("confidence", 0) >= 0.9 and review.get("visibility") == "hidden"
                and _valid_evidence(review.get("evidence")) and any(item["text"].strip() for item in review["evidence"]))


def resolve_record_visibility(record: dict | None, ai_review: dict | None, *, source_classification: str | None = None, published: bool = True) -> dict:
    record = record or {}
    override = record.get("visibility_override")
    manual_class = record.get("classification_override")
    if manual_class not in ("recipe", "non_recipe", "technique", "uncertain"):
        manual_class = None
    source_class = source_classification if source_classification in ("recipe", "non_recipe", "technique", "uncertain") else None
    classification = manual_class or (ai_review or {}).get("classification") or source_class or "uncertain"
    if override == "hidden":
        hidden, code, reason = True, "manual_hidden", "人工设为隐藏"
    elif override == "visible":
        hidden, code, reason = False, "manual_visible", "人工恢复展示，覆盖 AI 和旧来源分类"
    elif manual_class == "recipe":
        hidden, code, reason = False, "manual_recipe", "人工确认是菜谱，覆盖旧来源分类"
    elif manual_class == "uncertain":
        hidden, code, reason = False, "manual_uncertain", "人工标记待确认，保留展示以便进一步核实"
    elif manual_class in ("non_recipe", "technique"):
        hidden, code, reason = True, "manual_classification", "人工分类为非菜谱或独立技巧"
    elif source_classification in ("non_recipe", "technique"):
        hidden, code, reason = True, "source_classification", "旧来源分类排除；可人工恢复展示或修正为菜谱"
    elif ai_review_is_hidden(ai_review):
        hidden, code, reason = True, "ai_hidden", "有效 AI 审核判断为非菜谱或独立技巧"
    else:
        hidden, code, reason = False, "visible", "正常展示" if ai_review else "尚无有效 AI 审核，保留展示"
    content_reason = reason
    if not hidden and published is False:
        code, reason = "unpublished", "菜单已手动下架；恢复审核展示不会自动上架"
    return {"visible": not hidden and published is not False, "hidden": hidden,
            "content_visible": not hidden, "content_reason": content_reason, "published": published,
            "reason": reason, "reason_code": code, "classification": classification, "ai_valid": ai_review is not None}


def get_review_state(output_folder: str | Path) -> dict:
    folder = Path(output_folder)
    record = load_review_record(folder)
    fingerprint = None
    content_fingerprint = None
    error = None
    inputs = None
    try:
        inputs = read_review_inputs(folder)
        fingerprint = fingerprint_review_inputs(inputs)
        content_fingerprint = fingerprint_review_content(inputs)
    except (OSError, ValueError, TypeError) as exc:
        error = str(exc)
    valid = _validated_review(folder, record, fingerprint)
    policy = resolve_record_visibility(record, valid)
    manual = (record or {}).get("manual_review")
    current = isinstance(manual, dict) and content_fingerprint and manual.get("content_fingerprint") == content_fingerprint
    decisions = manual.get("items", {}) if current else {}
    if not isinstance(decisions, dict):
        decisions = {}
    expected = {f"{section}:{index}" for section in _SECTIONS for index, _ in enumerate((inputs or {}).get("recipe", {}).get(section, []))}
    decisions = {key: value for key, value in decisions.items() if key in expected and isinstance(value, dict)
                 and value.get("verdict") in ("supported", "needs_review")}
    classification = policy["classification"]
    all_supported = (classification in ("non_recipe", "technique") or (classification == "recipe" and bool(expected)
                     and expected == set(decisions) and all(value["verdict"] == "supported" for value in decisions.values())))
    completed = bool(current and manual.get("completed_at") and manual.get("classification") == classification and all_supported)
    state = {"record": record, "ai_review": valid, "ai_valid": valid is not None, "classification": classification,
            "has_transcript": bool((inputs or {}).get("transcript")),
            "manual_completed": completed, "item_decisions": decisions, "content_fingerprint": content_fingerprint,
            "requires_upgrade": (record or {}).get("schema_version") == 1,
            "ai_invalid_reason": ("旧版审核缺少完整来源指纹，需要重新审核" if (record or {}).get("schema_version") == 1
                else "审核内容、来源或规则已变化，或记录不完整" if record and valid is None else ""),
            "needs_confirmation": not completed and ((record or {}).get("classification_override") == "uncertain"
                or valid is None or valid.get("status") == "needs_review"
                or any(item["verdict"] == "needs_review" for item in decisions.values())), "error": error, **policy}
    # Keep the original model contract intact. A correction is evidence about a
    # particular reading of the source, never a vote that the original was right.
    corrections, verifications = {}, {}
    if valid and (valid.get("ai_corrections") or valid.get("ai_verifications")) and classification == "recipe" and not completed:
        from .ai_corrections import active_corrections

        corrections, verifications = active_corrections(folder, state)
    state.update(ai_corrections=corrections, ai_corrected_count=len(corrections), ai_verifications=verifications)
    if (corrections or verifications) and not pending_item_ids(state) and valid["confidence"] >= 0.9:
        # Do not clear a separate classification/evidence issue. A source with
        # no ASR can have verified page excerpts or burned-in captions instead.
        evidence = valid["evidence"]
        verified = (all(evidence_matches(q, inputs["transcript"]) for q in evidence) if evidence
                    else any(e["kind"] in ("page", "caption") or e.get("archive")
                             for group in (corrections, verifications) for item in group.values() for e in item["evidence"]))
        if verified:
            state["needs_confirmation"] = False
    return state


def pending_item_ids(state: dict) -> list[str]:
    """Return original item positions only. Current human decisions take precedence."""
    if not state.get("needs_confirmation") or state.get("classification") != "recipe":
        return []
    review = state.get("ai_review") or {}
    checks = {item["id"]: item for item in review.get("item_checks", [])
              if item["id"] not in state.get("ai_corrections", {}) and item["id"] not in state.get("ai_verifications", {})}
    checks.update(state.get("item_decisions", {}))
    return sorted(key for key, item in checks.items() if item["verdict"] == "needs_review")


def resolve_recipe_visibility(output_folder: str | Path, *, source_classification: str | None = None, published: bool = True) -> dict:
    record = load_review_record(output_folder)
    valid = load_ai_review(output_folder)
    return resolve_record_visibility(record, valid, source_classification=source_classification, published=published)


def is_recipe_hidden(output_folder: str | Path) -> bool:
    return resolve_recipe_visibility(output_folder)["hidden"]


def reviewed_source_outcome(folder: Path) -> str | None:
    if (folder / "recipe.json").exists() or not (folder / AI_REVIEW_FILE_NAME).is_file():
        return None
    state = get_review_state(folder)
    if state["hidden"] and state["classification"] in {"technique", "non_recipe"}:
        return state["classification"]
    return "uncertain" if state["ai_valid"] else None


def archive_review(output_folder: str | Path, record: dict | None, *, event: str) -> None:
    folder = Path(output_folder).resolve()
    if record is None:
        target = folder / AI_REVIEW_FILE_NAME
        if not target.exists():
            return
        original = target.read_bytes()
        record = {"_unparsed_record": True, "raw_base64": base64.b64encode(original).decode("ascii"),
                  "raw_text": original.decode("utf-8", errors="replace")}
    root, identity = review_location(folder)
    runtime = root / ".ai-review"
    history = runtime / "history"
    bucket = history / hashlib.sha256(identity.encode()).hexdigest()[:20]
    if any(path.is_symlink() for path in (runtime, history, bucket)):
        raise ValueError("审核历史目录不能是符号链接")
    filename = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f") + "-" + uuid.uuid4().hex[:8] + ".json"
    atomic_write_json(bucket / filename, {"event": event, "archived_at": _now(), "folder": identity, "review": record}, backup=False)


def list_review_history(output_folder: str | Path) -> list[dict]:
    """Return readable snapshots newest first; never restore or alter any input."""
    folder = Path(output_folder).resolve()
    root, identity = review_location(folder)
    runtime = root / ".ai-review"
    history = runtime / "history"
    bucket = history / hashlib.sha256(identity.encode()).hexdigest()[:20]
    if any(path.is_symlink() for path in (runtime, history, bucket)):
        raise ValueError("审核历史目录不能是符号链接")
    records = []
    for path in bucket.glob("*.json"):
        if path.is_symlink():
            continue
        try:
            value = read_json_cached(path)
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value.get("folder") in {identity, folder.name} and isinstance(value.get("review"), dict):
            records.append({**value, "history_id": path.stem})
    return sorted(records, key=lambda item: item.get("archived_at", ""), reverse=True)


def _manual_record(folder: Path) -> dict:
    if (folder / AI_REVIEW_FILE_NAME).is_symlink():
        raise ValueError("审核记录不能是符号链接")
    if not (folder / "recipe.json").is_file():
        if not (folder / AI_REVIEW_FILE_NAME).is_file() or any(
                (folder / name).is_symlink() for name in ('recipe.json', 'source.json', 'transcript.json', 'dish-plan.json')):
            raise ValueError("菜谱不存在")
        read_review_inputs(folder)
    return load_review_record(folder) or {"schema_version": 2}


def set_ai_review_visibility(output_folder: str | Path, visibility: str | None, *,
                             expected_review_sha256: str | None = None) -> dict:
    if visibility not in (None, "visible", "hidden"):
        raise ValueError("展示状态必须是 visible、hidden 或 None")
    folder = Path(output_folder)
    path = folder / AI_REVIEW_FILE_NAME
    with file_lock(path):
        record = _manual_record(folder)
        if expected_review_sha256 is not None and file_sha256(path) != expected_review_sha256:
            raise ValueError('展示决定已更新，请刷新任务后重试')
        archive_review(folder, load_review_record(folder), event="manual_visibility")
        record.update(visibility_override=visibility, override_at=_now())
        atomic_write_json(path, record, backup=False)
    return record


def set_ai_review_classification(output_folder: str | Path, classification: str | None, *, comment: str = "") -> dict:
    if classification not in (None, "recipe", "non_recipe", "technique", "uncertain"):
        raise ValueError("人工分类无效")
    folder = Path(output_folder)
    path = folder / AI_REVIEW_FILE_NAME
    with file_lock(path):
        record = _manual_record(folder)
        archive_review(folder, load_review_record(folder), event="manual_classification")
        record.pop("classification_override_source", None)
        record.update(classification_override=classification, classification_override_at=_now(), classification_override_comment=str(comment))
        atomic_write_json(path, record, backup=False)
    return record


KITCHEN_REASONS = {"回顾盘点": "non_recipe", "广告推广": "non_recipe",
                   "烹饪技巧": "technique", "其他非菜谱": "non_recipe"}


def kitchen_removal(record: dict | None) -> dict | None:
    """Only the shortcut's own active classification can be undone by the shortcut."""
    if not record or record.get("classification_override_source") != "kitchen":
        return None
    manual = record.get("manual_review") or {}
    reason = record.get("classification_override_comment")
    at = record.get("classification_override_at")
    if (isinstance(reason, str) and reason in KITCHEN_REASONS and isinstance(at, str) and at
            and record.get("classification_override") == KITCHEN_REASONS[reason]
            and not record.get("visibility_override") and isinstance(manual, dict) and not manual.get("completed_at")):
        return {"reason": reason, "removed_at": at}
    return None


def change_kitchen_classification(folder: Path, *, reason: str | None = None, removed_at: str | None = None) -> dict:
    """Record one explicit owner choice. Never replace another reviewer's decisions."""
    path = folder / AI_REVIEW_FILE_NAME
    with file_lock(path):
        record = _manual_record(folder)
        previous = load_review_record(folder)
        manual = record.get("manual_review") or {}
        if (path.exists() and not previous) or not isinstance(manual, dict):
            raise ValueError("审核记录无法读取，请先在管理台核对")
        if reason is not None:
            if reason not in KITCHEN_REASONS or removed_at is not None:
                raise ValueError("请选择移出原因")
            if (record.get("visibility_override") or record.get("classification_override")
                    or record.get("classification_override_comment") or manual.get("completed_at")):
                raise ValueError("已有人工分类或展示决定，请到管理台核对后调整")
            archive_review(folder, previous, event="kitchen_remove")
            record.update(classification_override=KITCHEN_REASONS[reason], classification_override_at=_now(),
                          classification_override_comment=reason, classification_override_source="kitchen")
        else:
            removal = kitchen_removal(record)
            if not removal or removal["removed_at"] != removed_at:
                raise ValueError("移出记录已变化，请刷新后重新核对")
            archive_review(folder, previous, event="kitchen_restore")
            record.pop("classification_override_source")
            record.update(classification_override=None, classification_override_at=_now(), classification_override_comment="")
        atomic_write_json(path, record, backup=False)
    return record


def set_ai_review_item_decision(output_folder: str | Path, item_id: str, verdict: str, *, comment: str = "",
                                evidence: list[dict] | None = None, expected_content_fingerprint: str | None = None) -> dict:
    if verdict not in ("supported", "needs_review") or not isinstance(item_id, str):
        raise ValueError("人工逐项决定无效")
    if evidence is not None and not _valid_evidence(evidence):
        raise ValueError("人工证据必须是带 text 和可选 start 的数组")
    if verdict == "supported" and not evidence and not str(comment).strip():
        raise ValueError("没有字幕引用时，请说明人工确认依据，例如对照视频核实")
    folder = Path(output_folder)
    path = folder / AI_REVIEW_FILE_NAME
    with file_lock(path):
        record = _manual_record(folder)
        inputs = read_review_inputs(folder)
        fingerprint = fingerprint_review_content(inputs)
        if expected_content_fingerprint is not None and expected_content_fingerprint != fingerprint:
            raise ValueError("显示后菜谱内容已变更，请刷新后重新确认该项")
        expected = {f"{section}:{index}" for section in _SECTIONS for index, _ in enumerate(inputs["recipe"].get(section, []))}
        if item_id not in expected:
            raise ValueError("人工审核项不属于当前菜谱")
        if evidence:
            for quote in evidence:
                matches = [segment for segment in inputs["transcript"] if quote["text"].strip() and quote["text"] in segment["text"]]
                if not matches:
                    raise ValueError("人工引用无法在当前字幕中核实")
                if "start" in quote and not any(type(segment.get("start", segment.get("start_time"))) in (int, float)
                    and abs(segment.get("start", segment.get("start_time")) - quote["start"]) <= 1 for segment in matches):
                    raise ValueError("人工引用时间与字幕不符")
        archive_review(folder, load_review_record(folder), event="manual_item")
        manual = record.get("manual_review")
        if not isinstance(manual, dict) or manual.get("content_fingerprint") != fingerprint:
            manual = {"content_fingerprint": fingerprint, "items": {}}
        manual.setdefault("items", {})[item_id] = {"verdict": verdict, "comment": str(comment), "evidence": evidence or [], "updated_at": _now()}
        manual["completed_at"] = None
        record["manual_review"] = manual
        if review_content_fingerprint(folder) != fingerprint:
            raise ValueError("审核期间内容已变更，请刷新后重试")
        atomic_write_json(path, record, backup=False)
    return record


def complete_manual_ai_review(output_folder: str | Path, *, expected_content_fingerprint: str | None = None) -> dict:
    folder = Path(output_folder)
    path = folder / AI_REVIEW_FILE_NAME
    with file_lock(path):
        record = _manual_record(folder)
        state = get_review_state(folder)
        classification = state["classification"]
        inputs = read_review_inputs(folder)
        fingerprint = fingerprint_review_content(inputs)
        if expected_content_fingerprint is not None and expected_content_fingerprint != fingerprint:
            raise ValueError("显示后菜谱内容已变更，请刷新后重新确认审核")
        expected = {f"{section}:{index}" for section in _SECTIONS for index, _ in enumerate(inputs["recipe"].get(section, []))}
        if classification not in ("recipe", "non_recipe", "technique"):
            raise ValueError("请先确认内容分类，待确认分类不能完成审核")
        decisions = state["item_decisions"]
        if classification == "recipe" and (not expected or set(decisions) != expected or any(item["verdict"] != "supported" for item in decisions.values())):
            raise ValueError("请逐项确认所有食材、调料和步骤；待确认项不能标记完成")
        if state["content_fingerprint"] != fingerprint:
            raise ValueError("审核期间内容已变更")
        archive_review(folder, load_review_record(folder), event="manual_complete")
        if record.get("classification_override") is None:
            record.update(classification_override=classification, classification_override_at=_now(),
                          classification_override_comment="人工完成审核时确认分类")
        record["manual_review"] = {"content_fingerprint": fingerprint, "items": decisions,
                                   "completed_at": _now(), "classification": classification}
        if review_content_fingerprint(folder) != fingerprint:
            raise ValueError("审核期间内容已变更")
        atomic_write_json(path, record, backup=False)
    return record
