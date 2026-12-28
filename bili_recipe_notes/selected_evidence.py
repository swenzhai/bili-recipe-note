"""Cite a verified, uncropped video still without depending on the displayed cover."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from .file_cache import file_sha256
from .output_layout import review_location
from .review_policy import fingerprint_review_content


def _path(folder: Path, area: str, digest: str) -> Path:
    if area not in ('covers', 'candidates') or not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('选帧证据的目录或摘要无效')
    root, relative = review_location(folder)
    key = hashlib.sha256(relative.encode()).hexdigest()[:32]
    return root / '.frame-selection' / area / key / f'{digest}.webp'


def _dependencies(image: Path) -> list[Path]:
    # On a rejected link, watch its parent for recovery without following it.
    for node in (image.parents[2], image.parents[1], image.parent, image):
        if node.is_symlink():
            return [node.parent]
    return [image.parent, image]


def dependencies(folder: Path, frame: dict) -> list[Path]:
    return _dependencies(_path(folder, frame['selected_frame'], frame['sha256']))


def image_path(folder: Path, frame: dict) -> Path:
    image = _path(folder, frame['selected_frame'], frame['sha256'])
    if image not in _dependencies(image) or not image.is_file() or file_sha256(image) != frame['sha256']:
        raise ValueError('原片选帧缺失、为链接或内容已变')
    return image


def _bound(folder: Path, inputs: dict, area: str, digest: str, when: float, text: str, observation: bool) -> dict:
    from .frame_selection_service import _in_ranges, _recipe_time_ranges

    recipe = inputs['recipe']
    duration = inputs['source'].get('duration')
    if (not recipe.get('source_url') or str(recipe['source_url']).startswith('pdf:')
            or type(when) not in (int, float) or not math.isfinite(when) or when < 0
            or not _in_ranges(when, _recipe_time_ranges(recipe))
            or (type(duration) in (int, float) and math.isfinite(duration) and duration > 0 and when >= duration)):
        raise ValueError('原片选帧不在本菜视频范围内')
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 250 or type(observation) is not bool:
        raise ValueError('原片选帧文字或观察标记无效')
    frame = {'selected_frame': area, 'sha256': digest, 'time': when, 'text': text.strip()}
    if observation:
        frame['observation'] = True
    image = image_path(folder, frame)
    binding = [fingerprint_review_content(inputs), image.parent.name, frame]
    frame['selection_fingerprint'] = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    return frame


def selected_frame(folder: Path, *, sha256: str, text: str, observation: bool = False) -> dict:
    """Only the current full-resolution video candidate may introduce a new citation."""
    from .frame_selection_service import load_frame_candidate
    from .review_policy import read_review_inputs

    root, _ = review_location(folder)
    candidate = load_frame_candidate(root, folder)
    inputs = read_review_inputs(folder)
    if (not candidate or candidate['status'] != 'ok' or candidate.get('source_type', 'video') != 'video'
            or candidate.get('source_url') != inputs['recipe'].get('source_url')):
        raise ValueError('请核对当前菜谱的原视频选帧')
    image = Path(candidate['image_path'])
    area = image.parents[1].name
    if image != _path(folder, area, sha256):
        raise ValueError('选帧证据必须是本菜已核对的原始画面')
    return _bound(folder, inputs, area, sha256, candidate['timestamp'], text, observation)


def checked_line(folder: Path, inputs: dict, frame: dict, previous: dict | None) -> dict:
    saved = ((previous or {}).get('ai_review') or {}).get('reading_suggestion') or {}
    observation = frame.get('observation', False)
    # Both prepare and the locked save recheck a new selection. Later cover
    # changes can leave the exact same, content-addressed original in place.
    if previous is not None and frame not in saved.get('source_captions', []):
        checked = selected_frame(folder, sha256=frame['sha256'], text=frame['text'], observation=observation)
    else:
        checked = _bound(folder, inputs, frame['selected_frame'], frame['sha256'], frame['time'],
                         frame['text'], observation)
    if frame != checked or type(frame['time']) is not float:
        raise ValueError('原片选帧的时间、内容或来源与核对记录不符')
    return {'selected_frame': checked['selected_frame'], 'sha256': checked['sha256'], 'text': checked['text'],
            'start': checked['time'], 'end': checked['time'], **({'observation': True} if observation else {})}
