"""Explicit item corrections. The generated recipe and its original verdict stay immutable."""
from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path

from . import playback_evidence
from .file_cache import file_sha256
from .reading_review import load_reading, parameters_supported
from .reading_units import playback_time
from .review_policy import (AI_REVIEW_FILE_NAME, _now, archive_review, fingerprint_review_content,
                            get_review_state, read_review_inputs)
from .storage import atomic_write_json, file_lock

_TARGET = re.compile(r'(ingredients|seasonings|steps):(0|[1-9]\d*)')
_LINK = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9/?&=%#_~+.,:-]*")
_OPTIONAL = {'lines', 'notes', 'omit', 'verify', 'observed_action'}
_PLAN = {'targets', 'reason'} | _OPTIONAL
_METADATA = {'provider', 'reviewed_at'}
_AUTHOR_URL = re.compile(r'https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}')
_COUNT_DIGITS = dict(zip('一二三四五六七八九两兩', '12345678922'))
_COUNT = re.compile(r'(?<![零一二三四五六七八九十百千万两兩点分之\d.])[一二三四五六七八九两兩](?=个|個|颗|顆|只|隻|根|片|块|塊)')


def _author_excerpt(folder: Path, source_text: dict) -> dict:
    """Keep a short, verbatim excerpt of a reviewer-checked same-edition description.

    Source identity and whether the quote supports *this* item must be reviewed
    before submission. Never fetch a URL embedded in a recipe or in a review.
    """
    if not isinstance(source_text, dict) or set(source_text) != {'url', 'description', 'quote'}:
        raise ValueError('请提供同版链接、作者说明原文和短引文')
    description, quote = source_text['description'], source_text['quote']
    if (not isinstance(description, str) or not isinstance(quote, str) or not quote
            or description.count(quote) != 1):
        raise ValueError('请在同版作者说明中逐字选取唯一的短引文')
    source = read_review_inputs(folder)['source']
    return {'url': source_text['url'], 'quote': quote, 'uploader': source.get('uploader'), 'bvid': source.get('bvid'),
            'description_sha256': hashlib.sha256(description.encode()).hexdigest()}


def _check_author(folder, key, author, evidence, notes, targets):
    inputs = read_review_inputs(folder)
    source = inputs['source']
    if (not isinstance(author, dict) or set(author) != {'url', 'quote', 'uploader', 'bvid', 'description_sha256'}
            or not all(isinstance(v, str) and v and v == v.strip() for v in author.values())
            or not _AUTHOR_URL.fullmatch(author['url']) or not re.fullmatch(r'BV[A-Za-z0-9]{10}', author['bvid'])
            or any(author[k] != source.get(k) for k in ('bvid', 'uploader'))
            or not re.fullmatch('[0-9a-f]{64}', author['description_sha256'])
            or not 4 <= len(author['quote']) <= 60 or '://' in author['quote'] or '\n' in author['quote']
            or not any(author['url'] in _LINK.findall(text) for text in notes)
            or not any(q['kind'] == 'transcript' and 'start' in q for q in evidence)):
        raise ValueError('同版核实须对应当前作者、视频、带时间的原片字幕和已引用该出处的整理稿附注')
    # Matching quantities is a necessary check only. It cannot determine which
    # ingredient a count refers to or establish the identity of a re-upload.
    section, index = key.split(':')
    original = inputs['recipe'][section][int(index)]
    if isinstance(original, dict):
        fields = ('action', 'heat', 'duration') if section == 'steps' else ('amount',)
        claim = ' '.join(str(original.get(k) or '') for k in fields)

        def counts(text):
            return _COUNT.sub(lambda m: _COUNT_DIGITS[m[0]], text).replace('隻', '只')

        if not all(parameters_supported(counts(claim), counts(text))
                   for text in (author['quote'], ' '.join(targets))):
            raise ValueError('同版引文和整理稿须同时支持原项的数量、火力和时长')


def _playback_match(folder, key, units, texts):
    """Permit corroboration only for claims already in the original item.

    The reviewer checks meaning and attribution. A matching time or a caption
    for a different ingredient in the same step is insufficient on its own.
    """
    selected = [u for u in units if 'phrase' in u]
    if not selected:
        return False
    section, index = key.split(':')
    original = read_review_inputs(folder)['recipe'][section][int(index)]
    if not isinstance(original, dict):
        return False

    def counted(value):
        value = re.sub(r'(?<![\d一二三四五六七八九十百千万零两点分之])([一二三四五六七八九两])(?=克|斤)',
                       lambda m: _COUNT_DIGITS[m[1]], value)
        return re.sub(r'(\d+)(?=[到至]\d+克)', r'\1克', value)

    if section == 'steps':
        action = original.get('action') or ''
        claim = ' '.join(str(original.get(k) or '') for k in ('action', 'heat', 'duration'))
        steps = ' '.join(texts)
        return bool(action and parameters_supported(counted(claim), counted(steps)) and any(
            counted(u['phrase']) in counted(action) for u in selected))
    name, amount = original.get('name'), original.get('amount') or ''
    if not name or not isinstance(amount, str):
        return False
    for u in selected:
        if u['section'] == 'steps':
            continue
        phrase = counted(u['phrase'])
        # Require one matched name and its own quantity, not values pooled
        # from multiple captions. Preserve approximation language.
        quantity = playback_evidence.normalized_fraction(counted(amount.removeprefix('约')))
        if amount.startswith('约') and not re.search('约|大概|左右', u['quote']):
            continue
        if phrase in (name + quantity, quantity + name, quantity + '的' + name):
            return True
        # When a ratio is printed under a different label, both names must
        # already occur together in the original and in the selected row.
        if re.fullmatch(r'[1-9]/[2-9]', quantity) and phrase.endswith(quantity):
            label = phrase.removesuffix(quantity)
            if (len(label) >= 2 and label in (original.get('note') or '')
                    and f'{label}（{name}） {quantity}' in texts):
                return True
    return False


def _plan(item):
    # Preserve the exact bindings of pre-existing corrections and queue entries.
    return {k: v for k, v in item.items() if k in _PLAN or k == 'author'}


def _check_observed_action(folder, key, reading, rows, plan):
    """Corroborate one unchanged, non-quantitative step after visual inspection.

    An observation must be an actual playback still cited by the same step as
    the original timed transcript. A free-standing note or merely adding a
    frame to the plan's extra lines cannot serve as visual evidence.
    """
    observed = plan['observed_action']
    if (not plan.get('verify') or plan.get('omit') or 'author' in plan
            or plan.get('notes') or plan.get('lines') or not key.startswith('steps:')
            or len(rows) != 1 or not plan['targets'][0].startswith('steps:')
            or not isinstance(observed, dict) or set(observed) != {'frame', 'cue', 'subject'}):
        raise ValueError('画面观察仅可补充核实原样保留的单个步骤')
    title, action, refs = rows[0]
    inputs = read_review_inputs(folder)
    step = inputs['recipe']['steps'][int(key.split(':')[1])]
    if (not isinstance(step, dict) or not action or step.get('action') != action
            or step.get('title') != title or any(step.get(k) for k in ('heat', 'duration', 'tips'))
            or not parameters_supported(title + action, '')
            or re.search(r'[\d零〇一二三四五六七八九十百千万半两兩几幾火温度]|适量|少许|少量|适当|片刻|成热',
                         title + action)):
        raise ValueError('画面观察不能核实改写的动作、数量、火力、时长或额外提示')
    cue, index, subject = observed['cue'], observed['frame'], observed['subject']
    if (type(cue) is not int or type(index) is not int or cue not in refs or index not in refs
            or not 0 <= cue < len(inputs['transcript']) <= index < len(reading['lines'])):
        raise ValueError('原步骤须直接引用同一份字幕和原片观察')
    line = inputs['transcript'][cue]
    frame = reading['lines'][index]
    start = line.get('start', line.get('start_time'))
    at = frame.get('start')
    if (not frame.get('playback_still') or not frame.get('observation') or not frame.get('sha256')
            or not all(type(t) in (int, float) and math.isfinite(t) and t >= 0 for t in (at, start))
            or abs(at - start) > 5 or len(line['text'].strip()) < 2
            or not isinstance(step.get('evidence'), str) or line['text'] not in step['evidence']
            or not isinstance(subject, str) or not re.fullmatch(r'[A-Za-z\u3400-\u9fff]{2,40}', subject)
            or subject not in action or subject not in frame['text']):
        raise ValueError('请核对原步骤的字幕、邻近原片画面和共同操作对象')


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


def _item(folder, review, reading, check, plan):
    """Use the exact text and citations from the rows the reviewer selected."""
    if (not isinstance(plan, dict) or not {'targets', 'reason'} <= set(plan) <= _PLAN | {'author'}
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
    explanations = [reading['questions'][i] for i in notes]
    if 'author' in plan:
        if not verify:
            raise ValueError('同版作者补充核实只适用于正确的原项')
        _check_author(folder, check['id'], plan['author'], evidence, explanations, texts)
    units = [u for u in reading.get('checked_units', [])
             if f"{u['section']}:{u['row']}" in targets]
    for unit in units:
        if 'written_spoon_for' in unit and (verify or omit or unit['written_spoon_for'] != check['id']):
            raise ValueError('同版配方的用量取舍只适用于对应的调料纠正，不能作为原稿核实依据')
    if 'observed_action' in plan:
        _check_observed_action(folder, check['id'], reading, rows, plan)
    elif verify and (omit or ('author' not in plan and not any(
            q['kind'] in ('page', 'caption') or q.get('archive') for q in evidence)
            and not _playback_match(folder, check['id'], units, texts))):
        raise ValueError('原稿原样核实须有原书、画面字幕、同源存档或已核对的作者说明，不能同时删项')
    links = []
    for unit in units:
        for line, url, quote in playback_evidence.frames(unit):
            links.append(url)
            second = playback_time(url)
            if second is not None:
                cue = {'line': line, 'kind': 'playback', 'start': second, 'text': quote}
                if cue not in evidence:
                    evidence.append(cue)
    for entry in [*explanations, check['reason'], review['reason']]:
        links.extend(url.rstrip('.,:') for url in _LINK.findall(entry))
    for entry in explanations:
        texts.append(_LINK.sub('', entry).strip())
    item = {'targets': targets, 'lines': lines, 'notes': notes, 'omit': omit, 'verify': verify,
            'reason': plan['reason'].strip(), 'correction': '\n'.join(filter(None, texts)),
            'evidence': evidence, 'sources': list(dict.fromkeys(links))}
    if 'author' in plan:
        item['author'] = plan['author']
    if 'observed_action' in plan:
        item['observed_action'] = plan['observed_action']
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
            rebuilt = _item(folder, review, reading, check, _plan(item))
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
    return {key: _item(folder, review, reading, checks[key], plan) for key, plan in items.items()}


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
    # The queue and history store only the selected excerpt and a digest, never
    # the full description. A supplied digest cannot replace a fresh check.
    if isinstance(items, dict):
        items = {key: {**plan, 'author': _author_excerpt(folder, plan['author'])}
                 if isinstance(plan, dict) and 'author' in plan else plan for key, plan in items.items()}
    checked = _build(folder, get_review_state(folder), items)
    return {'review_sha256': review_sha256,
            'items': {key: _plan(item) for key, item in checked.items()},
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
