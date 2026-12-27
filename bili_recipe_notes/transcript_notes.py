"""Cited, explicitly public clarifications for unresolved items in original recipes."""

from __future__ import annotations

import re
from pathlib import Path

from .reading_review import parameters_supported
from .review_policy import fingerprint_review_inputs, read_review_inputs

_NUMBER = re.compile(r"\d+(?:[.．/]\d+)*(?:\s*(?:kg|ml|g|%|℃|毫米|毫克))?", re.I)
_QUOTE = re.compile(r'“([^“”"]+)”|"([^“”"]+)"')


def _supported(text: str, quoted: list[str]) -> bool:
    # Keep distinct cues separate. Neither the denominator of a fraction nor a
    # phrase stitched together from two lines is a verbatim citation.
    evidence = "，".join(quoted)
    if not parameters_supported(text, evidence):
        return False
    if not set(_NUMBER.findall(text)) <= set(_NUMBER.findall(evidence)):
        return False
    if re.search('[“”"]', _QUOTE.sub("", text)):
        return False
    return all(any((left or right) in cue for cue in quoted) for left, right in _QUOTE.findall(text))


def _pending(decision: dict) -> set[str]:
    return {item["id"] for item in decision["item_checks"] if item["verdict"] == "needs_review"}


def _cues(note: dict, pending: set[str], transcript: list[dict]) -> list[dict]:
    if not isinstance(note, dict) or set(note) != {"text", "items", "lines"}:
        raise ValueError("字幕提示只能包含公开文字、原稿条目和字幕行号")
    text, items, lines = note["text"], note["items"], note["lines"]
    if (not isinstance(items, list) or not items
            or not all(isinstance(key, str) and key in pending for key in items)
            or len(items) != len(set(items))):
        raise ValueError("字幕提示须对应待核对的原稿条目，不能重复")
    if (not isinstance(lines, list) or not 1 <= len(lines) <= 12
            or not all(type(n) is int and 0 <= n < len(transcript) and transcript[n].get("text", "").strip()
                       for n in lines) or lines != sorted(set(lines))):
        raise ValueError("请按原顺序提供不重复的有效字幕行号")
    if not isinstance(text, str) or not text.strip() or len(text) > 180:
        raise ValueError("字幕提示为空或过长")
    quoted = [transcript[n]["text"] for n in lines]
    if not _supported(text, quoted):
        raise ValueError("字幕提示中的用量、火候或引文缺少相应字幕依据")
    # Never serialize the source objects, AI reasons or private manual annotations.
    cues = []
    for n in lines:
        cue = {"index": n, "text": transcript[n]["text"]}
        start = transcript[n].get("start", transcript[n].get("start_time"))
        if type(start) in (float, int) and 0 <= start <= 2**53 - 1:
            cue["start"] = start
        cues.append(cue)
    return cues


def validate_transcript_notes(notes: list[dict], decision: dict, transcript: list[dict]) -> None:
    """Accept public notes only via the prepared review path, never from model JSON."""
    if decision["classification"] != "recipe" or not isinstance(notes, list) or len(notes) > 20:
        raise ValueError("仅可为菜谱添加字幕提示，最多二十条")
    pending = _pending(decision)
    seen = set()
    for note in notes:
        _cues(note, pending, transcript)
        text = note["text"].strip()
        if text in seen:
            raise ValueError("字幕提示重复")
        seen.add(text)


def display_transcript_notes(folder: Path, state: dict) -> list[dict]:
    review = state["ai_review"]
    if (not review or state["hidden"] or not state["needs_confirmation"]
            or state["classification"] != "recipe" or review["classification"] != "recipe"):
        return []
    notes = review.get("transcript_notes")
    if not isinstance(notes, list) or not 0 < len(notes) <= 20:
        return []
    try:
        inputs = read_review_inputs(folder)
    except (OSError, ValueError, TypeError):
        return []
    if fingerprint_review_inputs(inputs) != review["input_fingerprint"]:
        return []
    pending = _pending(review) - state["item_decisions"].keys()
    result = []
    for note in notes:
        try:
            cues = _cues(note, pending, inputs["transcript"])
        except ValueError:
            continue
        result.append({"items": note["items"], "text": note["text"], "quotes": cues})
    return result
