from __future__ import annotations

import json
import math
import re
from typing import Any
from .recipe_models import (
    TranscriptSegment, RECIPE_CATEGORIES, RECIPE_CUISINES, CATEGORY_ALIASES, CUISINE_ALIASES,
    _clean_taxonomy_value, _clean_tags, _coerce_rating,
)


JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n(?P<body>.*?)(?:\n)?```\s*$", re.DOTALL | re.IGNORECASE)


def _parse_llm_json(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    match = JSON_FENCE_RE.match(cleaned)
    if match:
        cleaned = match.group("body").strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("LLM recipe extraction did not return a JSON object") from None
        data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("LLM recipe extraction must return a JSON object")
    return data


def _normalize_confidence(value: Any) -> float | None:
    if not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


def _normalize_timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    if not isinstance(value, str):
        return None
    cleaned = value.strip().strip("[]()（）")
    if not cleaned:
        return None
    cleaned = re.sub(r"\s*(?:秒|seconds?|secs?|s)\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.split(r"\s*(?:-->|–|—|至)\s*", cleaned, maxsplit=1)[0]
    try:
        if ":" not in cleaned:
            return max(0.0, float(cleaned))
        parts = [float(part) for part in cleaned.split(":")]
    except ValueError:
        return None
    if len(parts) == 2:
        minutes, seconds = parts
        return max(0.0, minutes * 60 + seconds)
    if len(parts) == 3:
        hours, minutes, seconds = parts
        return max(0.0, hours * 3600 + minutes * 60 + seconds)
    return None


def _normalize_optional_text(value: Any) -> str | None:
    """Accept occasional LLM string arrays while preserving the scalar schema."""
    values = value if isinstance(value, list) else [value]
    cleaned = [str(item).strip() for item in values if item is not None and str(item).strip()]
    return "；".join(cleaned) or None


def _source_dish_metadata(metadata: dict) -> dict:
    """Source identity and boundaries come from validated callers, never the LLM."""
    return {
        "dish_id": str(metadata.get("dish_id") or ""),
        "source_time_ranges": metadata.get("source_time_ranges"),
        "source_segment_ranges": metadata.get("source_segment_ranges"),
        "dish_index": metadata.get("dish_index"),
        "dish_count": metadata.get("dish_count"),
    }


def _validated_source_ranges(raw: Any) -> list[dict] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise ValueError("所属菜品的字幕时间范围不能为空")
    result = []
    for span in raw:
        if not isinstance(span, dict):
            raise ValueError("所属菜品的字幕时间范围无效")
        start, end = span.get("start"), span.get("end")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
               for value in (start, end)) or start < 0 or end < start:
            raise ValueError("所属菜品的字幕时间范围无效")
        if result and start < result[-1]["end"]:
            raise ValueError("所属菜品的字幕时间范围重叠或乱序")
        result.append({"start": float(start), "end": float(end)})
    return result


def _inside_one_range(start: Any, end: Any, ranges: list[dict]) -> bool:
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
           for value in (start, end)) or end < start:
        return False
    return any(span["start"] <= start <= end <= span["end"] for span in ranges)


def _validate_scoped_transcript(transcript: list[TranscriptSegment], ranges: list[dict]) -> None:
    if not transcript or any(not _inside_one_range(segment.start, segment.end, ranges) for segment in transcript):
        raise ValueError("输入字幕包含所属菜品时间范围外的内容")


def _validate_scoped_payload(payload: dict, transcript: list[TranscriptSegment], ranges: list[dict]) -> None:
    def evidence_supported(evidence: Any, start: float, end: float) -> bool:
        if not isinstance(evidence, str) or not evidence.strip():
            return False
        text = "".join(segment.text for segment in transcript if segment.start <= end and segment.end >= start)
        return re.sub(r"\s+", "", evidence) in re.sub(r"\s+", "", text)

    for key in ("ingredients", "seasonings"):
        for item in payload[key]:
            time = item.get("source_time")
            if not _inside_one_range(time, time, ranges) or not evidence_supported(item.get("evidence"), time, time):
                raise ValueError(f"{key}中的食材缺少所属菜品字幕范围内的时间与原文证据")
    for step in payload["steps"]:
        start, end = step.get("start_time"), step.get("end_time")
        if not _inside_one_range(start, end, ranges) or not evidence_supported(step.get("evidence"), start, end):
            raise ValueError("步骤缺少所属菜品字幕范围内的时间与原文证据，或跨越其他菜品片段")


def _resolve_segment_indices(payload: dict, transcript: list[TranscriptSegment]) -> None:
    def index_of(item, field):
        value = item.get(field)
        if type(value) is not int or not 0 <= value < len(transcript):
            raise ValueError(f"菜品证据行号无效：{field}")
        return value

    for key in ('ingredients', 'seasonings', 'steps'):
        items = payload.get(key, [])
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError('按菜抽取的结构化内容格式无效')
        for item in items:
            if key == 'steps':
                start = index_of(item, 'start_index')
                end = index_of(item, 'end_index')
                if end < start:
                    raise ValueError('步骤引用的字幕行号顺序错误')
                item.update(start_time=transcript[start].start, end_time=transcript[end].end,
                            evidence=''.join(segment.text for segment in transcript[start:end + 1]))
            else:
                segment = transcript[index_of(item, 'evidence_index')]
                item.update(source_time=segment.start, evidence=segment.text)


def _validate_scoped_raw_times(payload: dict) -> None:
    # The legacy normalizer tolerates missing/reversed times. An isolated dish
    # must not turn those guesses into apparently verified source boundaries.
    for key, fields in (("ingredients", ("source_time",)), ("seasonings", ("source_time",)),
                        ("steps", ("start_time", "end_time"))):
        items = payload.get(key, [])
        if not isinstance(items, list):
            raise ValueError("按菜抽取的结构化内容格式无效")
        for item in items:
            if not isinstance(item, dict) or any(
                isinstance(item.get(field), bool) or not isinstance(item.get(field), (int, float))
                or not math.isfinite(item[field]) for field in fields
            ):
                raise ValueError("按菜抽取必须提供原字幕中的有效数值时间")
            if key == "steps" and item["end_time"] < item["start_time"]:
                raise ValueError("按菜抽取的步骤结束时间早于开始时间")


def _normalize_recipe_payload(data: dict[str, Any], metadata: dict) -> dict[str, Any]:
    payload = dict(data)
    payload["title"] = str(metadata.get("target_dish_title") or payload.get("title") or metadata.get("recipe_title") or metadata.get("video_title") or "未命名菜谱")
    payload["source_url"] = str(metadata.get("source_url") or "")
    payload["video_title"] = metadata.get("video_title")
    payload["uploader"] = metadata.get("uploader")
    payload.update(_source_dish_metadata(metadata))
    payload["extraction_method"] = "llm"
    raw_category = _clean_taxonomy_value(payload.get("category"))
    normalized_category = CATEGORY_ALIASES.get(raw_category, raw_category)
    payload["category"] = normalized_category if normalized_category in RECIPE_CATEGORIES else "未分类"
    raw_cuisine = _clean_taxonomy_value(payload.get("cuisine"))
    normalized_cuisine = CUISINE_ALIASES.get(raw_cuisine, raw_cuisine)
    payload["cuisine"] = normalized_cuisine if normalized_cuisine in RECIPE_CUISINES else "未分类"
    payload["tags"] = _clean_tags(payload.get("tags"))
    payload["taste_rating"] = None
    payload["difficulty_rating"] = _coerce_rating(payload.get("difficulty_rating"))
    payload["time_rating"] = _coerce_rating(payload.get("time_rating"))
    for key in ("ingredients", "seasonings"):
        items = payload.get(key)
        if not isinstance(items, list):
            payload[key] = []
            continue
        normalized_items = []
        for item in items:
            if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                continue
            normalized = dict(item)
            normalized["name"] = str(normalized["name"]).strip()
            for text_key in ("amount", "note", "evidence"):
                normalized[text_key] = _normalize_optional_text(normalized.get(text_key))
            normalized["confidence"] = _normalize_confidence(normalized.get("confidence"))
            normalized["source_time"] = _normalize_timestamp(normalized.get("source_time"))
            normalized_items.append(normalized)
        payload[key] = normalized_items

    raw_steps = payload.get("steps")
    normalized_steps: list[dict[str, Any]] = []
    if isinstance(raw_steps, list):
        for index, item in enumerate(raw_steps, start=1):
            if not isinstance(item, dict):
                continue
            action = str(item.get("action") or "").strip()
            if not action:
                continue
            normalized = dict(item)
            normalized["title"] = str(normalized.get("title") or f"步骤{index}").strip()
            start = normalized.get("start_time")
            end = normalized.get("end_time")
            normalized["start_time"] = _normalize_timestamp(start) or 0.0
            normalized_end = _normalize_timestamp(end)
            normalized["end_time"] = max(normalized["start_time"], normalized_end) if normalized_end is not None else None
            normalized["action"] = action
            for text_key in ("heat", "duration", "tips", "evidence"):
                normalized[text_key] = _normalize_optional_text(normalized.get(text_key))
            normalized["confidence"] = _normalize_confidence(normalized.get("confidence"))
            normalized_steps.append(normalized)
    payload["steps"] = sorted(normalized_steps, key=lambda item: item["start_time"])

    for key in ("tools", "prep_items", "shopping_list", "summary_tips", "uncertain_points"):
        value = payload.get(key)
        payload[key] = [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else []
    return payload
