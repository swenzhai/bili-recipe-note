"""Explicit item corrections. The generated recipe and its original verdict stay immutable."""
from __future__ import annotations

import math
import re
from pathlib import Path

from .file_cache import file_sha256
from .reading_review import load_reading
from .review_policy import (AI_REVIEW_FILE_NAME, _now, archive_review, fingerprint_review_content,
                            get_review_state)
from .storage import atomic_write_json, file_lock

_TARGET = re.compile(r'(ingredients|seasonings|steps):(0|[1-9]\d*)')
_LINK = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9/?&=%#_~+.,:-]*")
_OPTIONAL = {'lines', 'notes', 'omit', 'verify'}
_PLAN = {'targets', 'reason'} | _OPTIONAL
_METADATA = {'provider', 'reviewed_at'}


def _indices(values, source):
    if (not isinstance(values, list) or not all(type(n) is int and 0 <= n < len(source) for n in values)
            or values != sorted(set(values))):
        raise ValueError('补充证据须按原顺序引用有效的行号')
    return values


def _quote(index, line, suggestion):
    text = line.get('text')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('纠正所引的证据为空')
    kind = 'transcript'
    digest = line.get('image') or line.get('sha256') or line.get('local_page')
    if 'frame' in line:
        digest = next(row['sha256'] for row in suggestion['captions'] if row['line'] == index)
    if 'page' in line:
        kind = 'page'
    elif line.get('observation'):
        kind = 'observation'
    elif digest:
        kind = 'caption'
    quote = {'line': index, 'kind': kind, 'text': text}
    when = line.get('start', line.get('start_time'))
    if type(when) in (int, float) and math.isfinite(when) and when >= 0:
        quote['start'] = when
    if 'page' in line:
        quote['page'] = line['page']
    if digest:
        quote['sha256'] = digest
    if 'archive_step' in line or (kind == 'transcript' and suggestion.get('sibling')):
        quote['archive'] = True
    return quote


def _item(review, reading, check, plan):
    """Use the exact text and citations from the rows the reviewer selected."""
    if (not isinstance(plan, dict) or not {'targets', 'reason'} <= set(plan) <= _PLAN
            or not isinstance(plan['reason'], str) or not 4 <= len(plan['reason'].strip()) <= 500
            or type(plan.get('omit', False)) is not bool or type(plan.get('verify', False)) is not bool):
        raise ValueError('纠正须指定整理稿条目和具体理由')
    targets = plan['targets']
    if (not isinstance(targets, list) or not targets or not all(isinstance(k, str) and _TARGET.fullmatch(k)
            for k in targets) or len(targets) != len(set(targets))):
        raise ValueError('纠正的整理稿条目无效或重复')
    lines = _indices(plan.get('lines', []), reading['lines'])
    notes = _indices(plan.get('notes', []), reading['questions'])
    omit = plan.get('omit', False)
    verify = plan.get('verify', False)
    is_step = check['id'].startswith('steps:')
    if not omit and not any(k.startswith('steps:') == is_step for k in targets):
        raise ValueError('纠正原步骤须有整理步骤，纠正用料须有对应用料')
    refs = set(lines)
    rows = []
    texts = []
    for target in targets:
        section, pos = target.split(':')
        if int(pos) >= len(reading[section]):
            raise ValueError('整理条目不存在')
        name, value, citations = reading[section][int(pos)]
        if (not value and any(q.startswith(name + '的用量需核对') for q in reading['questions'])):
            raise ValueError('该项整理用量仍待核对')
        if not any(not reading['lines'][i].get('observation') for i in citations):
            raise ValueError('画面观察不能单独作为纠正依据')
        rows.append([name, value, citations])
        refs.update(citations)
        texts.append(' '.join(filter(None, (name, value))))
    if omit:
        texts[0] = '去掉原项，按以下内容操作。' + texts[0]
    suggestion = review['reading_suggestion']
    evidence = [_quote(i, reading['lines'][i], suggestion) for i in sorted(refs)]
    if verify and (omit or not any(q['kind'] in ('page', 'caption') or q.get('archive') for q in evidence)):
        raise ValueError('原稿原样核实须有相符的原书、画面字幕或同源存档依据，不能同时删项')
    explanations = [reading['questions'][i] for i in notes]
    units = [u for u in reading.get('checked_units', [])
             if f"{u['section']}:{u['row']}" in targets]
    links = [u['url'] for u in units]
    for entry in [*explanations, check['reason'], review['reason']]:
        links.extend(url.rstrip('.,:') for url in _LINK.findall(entry))
    for entry in explanations:
        texts.append(_LINK.sub('', entry).strip())
    item = {'targets': targets, 'lines': lines, 'notes': notes, 'omit': omit, 'verify': verify,
            'reason': plan['reason'].strip(), 'correction': '\n'.join(filter(None, texts)),
            'evidence': evidence, 'sources': list(dict.fromkeys(links))}
    # Bind the original finding and the actual replacement. Unrelated formatting,
    # display order of pictures, ratings and edits to other rows do not revoke it.
    item['binding'] = fingerprint_review_content({
        'version': 1, 'original': review['input_fingerprint'], 'check': check,
        'reading': suggestion['source_fingerprint'], 'sibling': suggestion.get('sibling'),
        'rows': rows, 'notes': explanations, 'units': units, 'item': item,
    })
    return item


def _checks(review):
    return {v['id']: v for v in review['item_checks'] if v['verdict'] == 'needs_review'}


def active_corrections(folder: Path, state: dict) -> tuple[dict, dict]:
    """Recheck each item independently; one expired attachment cannot clear a pending item."""
    review = state['ai_review']
    if (review['classification'] != 'recipe' or state['classification'] != 'recipe' or state['manual_completed']):
        return {}, {}
    reading = load_reading(folder, state)
    if not reading:
        return {}, {}
    corrected, verified = {}, {}
    changes = review.get('ai_corrections', {})
    matches = review.get('ai_verifications', {})
    if not isinstance(changes, dict) or not isinstance(matches, dict):
        return {}, {}
    for key, check in _checks(review).items():
        if key in state['item_decisions'] or (key in changes) == (key in matches):
            continue
        item = matches.get(key) if key in matches else changes[key]
        if (not isinstance(item, dict) or item.get('verify') is not (key in matches)
                or not all(isinstance(item.get(k), str) and item[k].strip() for k in _METADATA)):
            continue
        try:
            rebuilt = _item(review, reading, check, {k: item[k] for k in _PLAN})
            if rebuilt == {k: v for k, v in item.items() if k not in _METADATA}:
                (verified if key in matches else corrected)[key] = item
        except (ValueError, TypeError, KeyError, IndexError, StopIteration, OverflowError):
            continue
    return corrected, verified


def _build(folder, state, items):
    review = state['ai_review']
    if (not review or review['classification'] != 'recipe' or state['classification'] != 'recipe'
            or state['hidden'] or state['manual_completed']):
        raise ValueError('仅可纠正有有效原稿审核、可展示且未人工完成的菜谱')
    if not isinstance(items, dict) or not items:
        raise ValueError('请逐项提供审核意见')
    checks = _checks(review)
    if not items.keys() <= checks.keys() or items.keys() & state['item_decisions'].keys():
        raise ValueError('只可纠正原稿待核项，不得替代人工逐项决定')
    reading = load_reading(folder, state)
    if not reading:
        raise ValueError('需要有可核实来源和引用的有效整理稿')
    return {key: _item(review, reading, checks[key], plan) for key, plan in items.items()}


def _target(folder):
    target = folder / AI_REVIEW_FILE_NAME
    if any((folder / name).is_symlink() for name in (AI_REVIEW_FILE_NAME, 'source.json', 'recipe.json', 'transcript.json')):
        raise ValueError('拒绝符号链接审核记录或来源')
    return target


def prepare_corrections(folder: Path, *, review_sha256: str, items: dict) -> dict:
    """Freeze only the reviewed choices and their digests in the queue; rebuild quotes on save."""
    target = _target(folder)
    if file_sha256(target) != review_sha256:
        raise ValueError('审核记录已改变，请重新核对')
    checked = _build(folder, get_review_state(folder), items)
    return {'review_sha256': review_sha256,
            'items': {key: {k: item[k] for k in _PLAN} for key, item in checked.items()},
            'bindings': {key: item['binding'] for key, item in checked.items()}}


def corrections_applied(folder: Path, prepared: dict) -> bool:
    state = get_review_state(folder)
    current = {**state['ai_corrections'], **state['ai_verifications']}
    bindings = prepared.get('bindings') if isinstance(prepared, dict) else None
    return bool(isinstance(bindings, dict) and bindings and isinstance(prepared.get('items'), dict)
                and bindings.keys() == prepared['items'].keys() and all(
        key in current and current[key]['binding'] == value for key, value in bindings.items()))


def save_corrections(folder: Path, prepared: dict, *, provider: str) -> dict:
    if (not isinstance(prepared, dict) or set(prepared) != {'review_sha256', 'items', 'bindings'}
            or not isinstance(provider, str) or not provider.strip()):
        raise ValueError('逐项纠正任务字段无效')
    target = _target(folder)
    with file_lock(target):
        _target(folder)
        state = get_review_state(folder)
        current = state['ai_review']
        checked = _build(folder, state, prepared['items'])
        bindings = {key: item['binding'] for key, item in checked.items()}
        if bindings != prepared['bindings']:
            raise ValueError('纠正内容、依据或整理稿已改变')
        active = {**state['ai_corrections'], **state['ai_verifications']}
        if all(active.get(key, {}).get('binding') == value for key, value in bindings.items()):
            return current
        if file_sha256(target) != prepared['review_sha256']:
            raise ValueError('审核记录已改变，请重新核对')
        prior = current.get('ai_corrections', {})
        matches = current.get('ai_verifications', {})
        if not isinstance(prior, dict) or not isinstance(matches, dict):
            raise ValueError('原纠正记录损坏')
        now = _now()
        saved, verified = dict(prior), dict(matches)
        for key, item in checked.items():
            if active.get(key, {}).get('binding') != item['binding']:
                bucket, other = (verified, saved) if item['verify'] else (saved, verified)
                other.pop(key, None)
                bucket[key] = {**item, 'reviewed_at': now, 'provider': provider}
        updated = dict(current)
        for key, entries in (('ai_corrections', saved), ('ai_verifications', verified)):
            if entries:
                updated[key] = entries
            else:
                updated.pop(key, None)
        archive_review(folder, current, event='ai_corrections')
        atomic_write_json(target, updated, backup=False)
        return updated
