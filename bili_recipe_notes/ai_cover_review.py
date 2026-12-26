"""Review the current automatic cover without selecting, replacing or publishing an image."""

from __future__ import annotations

import re
from pathlib import Path

from .cover_policy import automatic_cover, has_manually_approved_cover
from .file_cache import file_sha256, read_json_cached
from .reading_review import load_reading
from .review_policy import AI_REVIEW_FILE_NAME, _now, archive_review, get_review_state
from .storage import atomic_write_json, file_lock

_FIELDS = {'image_sha256', 'title', 'source_kind', 'verdict', 'reason'}
_VERDICTS = ('matched', 'needs_review')


def _valid(value: dict) -> bool:
    return (isinstance(value, dict) and all(isinstance(value.get(key), str) for key in _FIELDS)
            and bool(re.fullmatch('[a-f0-9]{64}', value['image_sha256']))
            and value['source_kind'] in ('video_frame', 'ai_generated')
            and value['verdict'] in _VERDICTS and bool(value['title'].strip())
            and 0 < len(value['reason'].strip()) <= 500)


def review_for_payload(review: dict | None, payload: dict) -> dict | None:
    """Check against the resolved menu title and image, including any display crop."""
    saved = (review or {}).get('cover_review')
    if (not _valid(saved) or has_manually_approved_cover(payload)
            or payload.get('cover_image_status') in ('no_suitable', 'unavailable')
            or saved['image_sha256'] != payload.get('cover_image_sha256')
            or saved['source_kind'] != payload.get('cover_source_kind')
            or saved['title'] != payload.get('title')):
        return None
    return saved


def _display(folder: Path, state: dict) -> dict:
    recipe = read_json_cached(folder / 'recipe.json')
    if has_manually_approved_cover(recipe) or recipe.get('cover_image_status') in ('no_suitable', 'unavailable'):
        return {}
    image = automatic_cover(folder)
    if not image:
        return {}
    reading = load_reading(folder, state)
    return {'title': (reading or recipe).get('title'), 'cover_image_sha256': file_sha256(Path(image['image_path'])),
            'cover_source_kind': 'ai_generated' if image.get('source_type') == 'generated' else 'video_frame'}


def load_cover_review(folder: Path, state: dict | None = None) -> dict | None:
    state = state or get_review_state(folder)
    review = state['ai_review']
    if not review or not _valid(review.get('cover_review')):
        return None
    try:
        return review_for_payload(review, _display(folder, state))
    except (KeyError, OSError, ValueError, TypeError):
        return None


def prepare_cover_review(folder: Path, *, image_sha256: str, title: str, source_kind: str,
                         verdict: str, reason: str) -> dict:
    """Bind a visual assessment to the exact image, dish and review shown during inspection."""
    decision = dict(image_sha256=image_sha256, title=title, source_kind=source_kind, verdict=verdict, reason=reason)
    target = folder / AI_REVIEW_FILE_NAME
    if not _valid(decision) or target.is_symlink():
        raise ValueError('封面核对字段无效')
    digest = file_sha256(target)
    state = get_review_state(folder)
    if not state['ai_valid'] or not review_for_payload({'cover_review': decision}, _display(folder, state)):
        raise ValueError('当前自动封面、菜名或审核已变化，请重新核对')
    return {'decision': decision, 'review_sha256': digest}


def save_cover_review(folder: Path, prepared: dict, *, provider: str) -> dict:
    if not isinstance(prepared, dict) or set(prepared) != {'decision', 'review_sha256'}:
        raise ValueError('封面审核字段无效')
    decision = prepared['decision']
    if not _valid(decision) or set(decision) != _FIELDS:
        raise ValueError('封面核对意见不完整')
    target = folder / AI_REVIEW_FILE_NAME
    with file_lock(target):
        if target.is_symlink():
            raise ValueError('拒绝符号链接审核记录')
        state = get_review_state(folder)
        current = state['ai_review']
        if not current or not review_for_payload({'cover_review': decision}, _display(folder, state)):
            raise ValueError('自动封面或审核已失效，请重新核对')
        existing = current.get('cover_review')
        if isinstance(existing, dict) and all(existing.get(k) == v for k, v in decision.items()):
            return current
        if file_sha256(target) != prepared['review_sha256']:
            raise ValueError('封面核对期间审核记录已更新，请刷新后再核对')
        updated = {**current, 'cover_review': {**decision, 'provider': provider, 'reviewed_at': _now()}}
        archive_review(folder, current, event='ai_cover_review')
        atomic_write_json(target, updated, backup=False)
        return updated
