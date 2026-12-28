"""An explicit AI assessment of the displayed recipe, separate from source and human verdicts."""

from __future__ import annotations

from pathlib import Path

from .file_cache import file_sha256, read_json_cached
from .frame_notes import display_frame_notes
from .reading_review import reading_document
from .review_policy import AI_REVIEW_FILE_NAME, _now, archive_review, fingerprint_review_content, get_review_state
from .storage import atomic_write_json, file_lock
from .transcript_notes import display_transcript_notes


_FIELDS = {'edition', 'verdict', 'reason', 'binding'}
_META = {'provider', 'reviewed_at'}


def _display(folder, state):
    original = read_json_cached(folder / 'recipe.json')
    reading = reading_document(folder, original, state)
    if reading is not None:
        return reading
    return {'steps': original.get('steps'), 'frame_notes': display_frame_notes(folder, state),
            'transcript_notes': display_transcript_notes(folder, state)}


def _decision(state, payload, *, edition, verdict, reason):
    review = state.get('ai_review')
    if (not state.get('ai_valid') or not review or review.get('classification') != 'recipe'
            or state['classification'] != 'recipe' or state['hidden'] or state['manual_completed']
            or any(v['verdict'] == 'needs_review' for v in state['item_decisions'].values())):
        raise ValueError('只核对有有效审核、可展示且没有人工异议的菜谱')
    if (verdict not in ('ready', 'reference') or not isinstance(reason, str)
            or reason != reason.strip() or len(reason) > 250 or (verdict == 'reference' and not reason)):
        raise ValueError('请明确给出做菜判断，仅供参考时需说明实际缺口')
    reading = review.get('reading_suggestion')
    if (edition != ('reading' if payload.get('reading_suggestion') else 'original')
            or (edition == 'reading') != (reading is not None)
            or not isinstance(payload.get('steps'), list) or not payload['steps']):
        raise ValueError('做菜判断须对应当前有效且有步骤的版本')
    decision = {'edition': edition, 'verdict': verdict, 'reason': reason}
    # Do not depend on automatic covers, search tags, introductions or image layout.
    basis = {k: review.get(k) for k in ('input_fingerprint', 'status', 'item_checks', 'evidence', 'reason',
                                        'classification_override', 'manual_review')}
    if reading is not None:
        basis['reading'] = {k: reading.get(k) for k in ('version', 'sibling', 'source_fingerprint', 'content',
                                                        'source_captions', 'captions', 'checked_units')}
    else:
        for key in ('frame_notes', 'transcript_notes'):
            basis[key] = payload.get(key) or []
    return {**decision, 'binding': fingerprint_review_content({'version': 1, 'decision': decision, 'basis': basis})}


def review_for_payload(state: dict | None, payload: dict) -> dict | None:
    """Project only a valid judgement for the resolved, verified document."""
    saved = ((state or {}).get('ai_review') or {}).get('cooking_review')
    if (not isinstance(saved, dict) or set(saved) != _FIELDS | _META
            or not all(isinstance(saved[k], str) and saved[k].strip() for k in _META)):
        return None
    try:
        decision = _decision(state, payload, **{k: saved[k] for k in _FIELDS - {'binding'}})
        if decision.pop('binding') == saved['binding']:
            return decision
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    return None


def load_cooking_review(folder: Path, state: dict | None = None) -> dict | None:
    state = state or get_review_state(folder)
    if not (state.get('ai_review') or {}).get('cooking_review'):
        return None
    return review_for_payload(state, _display(folder, state))


def prepare_cooking_review(folder: Path, *, review_sha256: str, edition: str, verdict: str,
                           reason: str = '') -> dict:
    """Accept a reviewer determination only for the exact version inspected."""
    target = folder / AI_REVIEW_FILE_NAME
    if target.is_symlink() or file_sha256(target) != review_sha256:
        raise ValueError('审核记录已改变，请重新检查当前版本')
    state = get_review_state(folder)
    decision = _decision(state, _display(folder, state), edition=edition, verdict=verdict, reason=reason)
    return {'review_sha256': review_sha256, 'decision': decision}


def save_cooking_review(folder: Path, prepared: dict, *, provider: str) -> dict:
    if (not isinstance(prepared, dict) or set(prepared) != {'review_sha256', 'decision'}
            or not isinstance(prepared['decision'], dict) or set(prepared['decision']) != _FIELDS):
        raise ValueError('做菜判断字段无效')
    target = folder / AI_REVIEW_FILE_NAME
    with file_lock(target):
        if target.is_symlink():
            raise ValueError('拒绝符号链接审核记录')
        state = get_review_state(folder)
        current = state['ai_review']
        if not current:
            raise ValueError('原稿审核已失效')
        data = prepared['decision']
        payload = _display(folder, state)
        decision = _decision(state, payload, **{k: data[k] for k in _FIELDS - {'binding'}})
        if decision != data:
            raise ValueError('做菜判断或所依据的内容已经变化')
        if review_for_payload(state, payload) == {k: v for k, v in decision.items() if k != 'binding'}:
            return current
        if file_sha256(target) != prepared['review_sha256']:
            raise ValueError('审核记录已改变，请重新检查当前版本')
        updated = {**current, 'cooking_review': {**decision, 'provider': provider, 'reviewed_at': _now()}}
        archive_review(folder, current, event='ai_cooking_review')
        atomic_write_json(target, updated, backup=False)
        return updated
