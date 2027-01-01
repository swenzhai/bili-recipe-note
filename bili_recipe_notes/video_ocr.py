from __future__ import annotations

import re
from collections import Counter
from difflib import SequenceMatcher
from math import isclose
from pathlib import Path

from .automation import resource_slot
from .recipe_models import TranscriptSegment

_SUPPLEMENT_INTERVAL = 0.6


def meaningful_segments(segments: list[TranscriptSegment]) -> list[TranscriptSegment]:
    return [segment for segment in segments if not re.fullmatch(
        r"\s*(?:字幕\s*(?:by|制作|组|翻译|[：:]).*|[\[【(（]?(?:音乐|背景音乐|music|掌声)[\]】)）]?|[♪♫\s]+)\s*",
        segment.text, re.IGNORECASE,
    )]


def _segments(samples, duration: float) -> list[TranscriptSegment]:
    samples = [(timestamp, {text.strip(): (score, confirmed) for text, score, confirmed in lines
                           if len(text.strip()) >= 2 and re.search(r"[\u4e00-\u9fff0-9]", text)})
               for timestamp, lines in samples]
    counts = Counter(text for _, lines in samples for text in lines)
    segments = []
    for index, (timestamp, lines) in enumerate(samples):
        neighbors = [samples[position][1] for position in (index - 1, index + 1) if 0 <= position < len(samples)]
        text = "，".join(line for line, (score, confirmed) in lines.items()
                        if (len(samples) < 6 or counts[line] < len(samples) * 0.9)
                        and (confirmed or score >= 0.76 or (score >= 0.65 and any(line in other for other in neighbors))))
        if not text:
            continue
        end = samples[index + 1][0] if index + 1 < len(samples) else duration
        if segments and text == segments[-1].text and timestamp <= segments[-1].end + 0.05:
            segments[-1].end = end
        else:
            segments.append(TranscriptSegment(start=timestamp, end=end, text=text))
    return segments


def _caption_lines(engine, frame):
    scale = min(1.0, 960 / max(frame.width, frame.height))
    image = frame.reformat(width=int(frame.width * scale), height=int(frame.height * scale), format="bgr24")
    lines, _ = engine(image.to_ndarray())
    original = None
    for box, text, score in lines or []:
        horizontal, vertical = zip(*box)
        if max(vertical) - min(vertical) < image.height * 0.022:
            continue
        confirmed = False
        if len(text.strip()) <= 3 and 0.55 <= float(score) < 0.76:
            if original is None:
                original = frame.to_ndarray(format="bgr24")
            top, bottom = round(min(vertical) / scale), round(max(vertical) / scale)
            left, right = round(min(horizontal) / scale), round(max(horizontal) / scale)
            crop = original[top:bottom, left:right]
            if crop.size:
                matches, _ = engine.text_recognizer([crop])
                confirmed = bool(matches and matches[0][0] == text and matches[0][1] >= 0.55)
        yield text, float(score), confirmed


def _align_early_cues(spoken: list[TranscriptSegment], groups: list[list[TranscriptSegment]]) -> None:
    """Separate a new instruction that appears just before the speech changes."""
    for index, following in enumerate(spoken[1:]):
        current = spoken[index]
        cues = groups[index]
        if len(cues) < 2 or groups[index + 1] or current.end != following.start:
            continue
        previous, cue = cues[-2:]
        # Limit this adjustment to half a normal collection sampling interval.
        if previous.end > cue.start or current.end - cue.start > _SUPPLEMENT_INTERVAL / 2:
            continue
        # The next utterance must cover most of the entire cue, even when
        # the cue runs past that utterance. Keep ties and repetitions in place.
        overlap = min(cue.end, following.end) - following.start
        half = (cue.end - cue.start) / 2
        if overlap <= half or isclose(overlap, half):
            continue
        # Small OCR variations can make a continuing instruction look new.
        # Similarity can veto a move, never substitute words or drop a cue.
        text = "".join(cue.text.split())
        prior = ("".join(line.text.split()) for line in (current, previous))
        if any(text in old or old in text or SequenceMatcher(None, old, text).ratio() >= 0.5 for old in prior):
            continue
        groups[index + 1].append(cues.pop())


def combine_captions(spoken: list[TranscriptSegment], captions: list[TranscriptSegment]) -> list[dict]:
    """Retain speech verbatim and keep OCR timestamps, including actions during silence."""
    from bisect import bisect_right

    rows = [line.model_dump() for line in spoken]
    groups: list[list[TranscriptSegment]] = [[] for _ in spoken]
    starts = [line.start for line in spoken]
    if starts != sorted(starts):
        raise ValueError("口播时间乱序，不能对齐画面字幕")
    for caption in captions:
        if not caption.text.strip() or not re.search(r"[\u4e00-\u9fff]", caption.text):
            continue
        next_index = bisect_right(starts, caption.start)
        if next_index and caption.start < spoken[next_index - 1].end:
            groups[next_index - 1].append(caption)
        else:
            end = min(caption.end, starts[next_index]) if next_index < len(starts) else caption.end
            rows.append({"start": caption.start, "end": end, "text": ""})
            groups.append([caption])
    _align_early_cues(spoken, groups)
    for index, (row, cues) in enumerate(zip(rows, groups, strict=True)):
        if not cues:
            continue
        if index < len(spoken):
            row["speech"] = row["text"]
        row["screen"] = [cue.model_dump() for cue in cues]
        for cue in cues:
            if re.sub(r"\s", "", cue.text) not in re.sub(r"\s", "", row["text"]):
                row["text"] += "【画面识别】" + cue.text.strip()
    return sorted(rows, key=lambda row: row["start"])


def read_captions(video: Path, duration: float, *, supplement: bool = False) -> list[TranscriptSegment]:
    import av
    from rapidocr_onnxruntime import RapidOCR

    def samples(container, engine):
        stream = container.streams.video[0]
        offset = float((stream.start_time or 0) * stream.time_base)
        # Short ingredient labels in multi-dish clips often appear for less than one second.
        interval = max(_SUPPLEMENT_INTERVAL, duration / 1500) if supplement else max(0.5, duration / 120)
        target = 0.0
        for frame in container.decode(stream):
            if frame.time is None or frame.time - offset < target:
                continue
            timestamp = frame.time - offset
            if timestamp >= duration:
                break
            yield timestamp, list(_caption_lines(engine, frame))
            target += interval

    with resource_slot("model"), av.open(str(video)) as container:
        return _segments(samples(container, RapidOCR()), duration)
