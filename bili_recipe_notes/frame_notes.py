"""Independent notes on a recipe's original screenshots and saved book excerpts."""

import re
from pathlib import Path

from .file_cache import read_json_cached
from .reading_review import original_caption
from .review_policy import fingerprint_review_content, read_review_inputs


def _valid_crop(crop) -> bool:
    return (isinstance(crop, list) and len(crop) == 4 and all(type(n) in (int, float) for n in crop)
            and 0 <= crop[0] < crop[2] <= 1 and 0 <= crop[1] < crop[3] <= 1)


def book_caption(folder: Path, index: int, *, sha256: str, text: str) -> dict:
    """Bind a checked PDF caption to the original step, its page and its existing crop."""
    from .step_media import verified_images

    recipe = read_json_cached(folder / "recipe.json")
    if (type(index) is not int or not str(recipe.get("source_url", "")).startswith("pdf:")
            or not isinstance(text, str) or not 0 < len(text.strip()) <= 250):
        raise ValueError("书页摘图或文字无效")
    fingerprint = fingerprint_review_content(read_review_inputs(folder))
    frame = verified_images(folder, recipe, fingerprint).get(index)
    if (not frame or frame["sha256"] != sha256 or not _valid_crop(frame.get("crop"))
            or not re.fullmatch(r"[a-f0-9]{64}", str(frame.get("page_sha256", "")))):
        raise ValueError("原稿书页摘图已失效")
    return {"book_step": index, "page": frame["page"], "page_sha256": frame["page_sha256"],
            "sha256": sha256, "crop": list(frame["crop"]), "text": text.strip()}


def _check_note(folder: Path, note: dict, ids: set[str]) -> None:
    if not isinstance(note, dict) or set(note) != {"items", "text", "frames"}:
        raise ValueError("截图提示字段不完整")
    items, text, frames = note["items"], note["text"], note["frames"]
    if (not isinstance(items, list) or not items or not all(isinstance(key, str) and key in ids for key in items)
            or len(set(items)) != len(items)):
        raise ValueError("截图提示须指向不重复的原稿条目")
    if not isinstance(text, str) or not text.strip() or len(text) > 180:
        raise ValueError("截图提示为空或过长")
    if not isinstance(frames, list) or not 1 <= len(frames) <= 6:
        raise ValueError("每条提示须提供一至六张已核对的原图")
    for frame in frames:
        if isinstance(frame, dict) and "book_step" in frame:
            if (type(frame.get("page")) is not int or not _valid_crop(frame.get("crop"))
                    or frame != book_caption(folder, frame["book_step"], sha256=frame.get("sha256"),
                                             text=frame.get("text"))):
                raise ValueError("原稿书页或摘图已变化")
            continue
        if (not isinstance(frame, dict) or set(frame) != {"original_step", "time", "sha256", "text"}
                or type(frame["time"]) is bool
                or frame != original_caption(folder, frame["original_step"], sha256=frame["sha256"], text=frame["text"])):
            raise ValueError("截图依据不完整或时间已变化")


def validate_frame_notes(folder: Path, notes: list[dict], decision: dict) -> None:
    """Only the explicit prepared-review API accepts these, never a model response."""
    if decision["classification"] != "recipe" or not isinstance(notes, list) or len(notes) > 20:
        raise ValueError("仅可为菜谱添加截图提示，最多二十条")
    ids = {item["id"] for item in decision["item_checks"]}
    seen = set()
    for note in notes:
        _check_note(folder, note, ids)
        if note["text"].strip() in seen:
            raise ValueError("截图提示重复")
        seen.add(note["text"].strip())


def display_frame_notes(folder: Path, state: dict) -> list[dict]:
    """Project just the public notes for original text. A stale frame affects only its note."""
    review = state["ai_review"]
    if (not review or review["classification"] != "recipe" or state["classification"] != "recipe"
            or state["hidden"] or state["manual_completed"]):
        return []
    notes = review.get("frame_notes")
    if not isinstance(notes, list) or not 0 < len(notes) <= 20:
        return []
    ids = {item["id"] for item in review["item_checks"]} - state["item_decisions"].keys()
    result = []
    for note in notes:
        try:
            _check_note(folder, note, ids)
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        frames = [
            {"step": frame["book_step"], "page": frame["page"], "sha256": frame["sha256"], "caption": frame["text"]}
            if "book_step" in frame else {"step": frame["original_step"], "caption": frame["text"]}
            for frame in note["frames"]
        ]
        result.append({"text": note["text"], "items": note["items"], "frames": frames})
    return result
