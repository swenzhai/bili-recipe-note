"""Explicit, frame-backed context for a named dish in an interleaved programme."""
from __future__ import annotations

import math

from . import preceding_evidence
from .review_policy import (AI_REVIEW_FILE_NAME, fingerprint_review_content, get_review_state,
                            load_review_record)
from .storage import read_json


def _omitted_tail(folder, source, left, right):
    """Never borrow evidence still used by the other dish, or chain such reviews."""
    from .reading_review import load_reading

    if folder.resolve() != folder or any((folder / f).is_symlink()
                                         for f in ('source.json', 'transcript.json', AI_REVIEW_FILE_NAME)):
        raise ValueError('原分段的审核路径无效')
    child = read_json(folder / 'source.json', expected_type=dict)
    if (child.get('dish_id') != folder.name or any(child.get(k) != source.get(k) for k in
                                                   ('source_url', 'video_id', 'creator_uid', 'video_sha256', 'duration'))):
        raise ValueError('另一道菜的原片来源已变化')
    record = load_review_record(folder) or {}
    saved = record.get('reading_suggestion')
    if (not isinstance(saved, dict) or saved.get('sibling') or saved.get('captions')
            or not isinstance(saved.get('source_captions', []), list)
            or any(not isinstance(f, dict) or 'playback_still' not in f or 'continuity' in f
                   for f in saved.get('source_captions', []))):
        raise ValueError('需先独立整理另一道菜并核实分界')
    state = get_review_state(folder)
    reading = load_reading(folder, state)
    if (state['classification'] != 'recipe' or state['needs_confirmation'] or state['hidden']
            or state['item_decisions'] or not reading or not reading['steps']):
        raise ValueError('另一道菜的审核不完整或有人工意见')
    for key in ('ingredients', 'seasonings', 'steps'):
        for _, _, refs in reading[key]:
            for i in refs:
                line = reading['lines'][i]
                start = line.get('start')
                if start is None or (start < right and (start >= left or line.get('end', start) > left)):
                    raise ValueError('另一道菜仍引用所选片段')
    return fingerprint_review_content([state['content_fingerprint'], saved])


def context(folder, inputs, selection):
    if (not isinstance(selection, dict)
            or set(selection) != {'kind', 'start_index', 'end_index', 'name'}
            or selection['kind'] not in ('intro', 'cutback')):
        raise ValueError('请明确指定同片的食材介绍或切回镜头')
    kind, start, end, name = (selection[k] for k in ('kind', 'start_index', 'end_index', 'name'))
    source, lines, plan, children, taken, binding = preceding_evidence.checked_context(folder, inputs)
    dishes = plan['dishes']
    if (type(start) is not int or type(end) is not int or not 0 <= start < end < len(lines)
            or not isinstance(name, str) or len(name.strip()) < 2
            or [d['dish_id'] for d in dishes if name in d['title']] != [folder.name]):
        raise ValueError('时间范围或菜名不能唯一对应本菜')
    spans = inputs['recipe']['source_segment_ranges']
    segment = lines[start:end + 1]
    left, right = segment[0].start, segment[-1].end
    if (not 0 <= left < right <= source['duration'] or right - left > 15
            or any(not left <= cue.start < cue.end <= right for cue in segment)):
        raise ValueError('仅支持原片内的连续短片段')
    marker = {'selection': dict(selection), 'binding': binding}
    if kind == 'intro':
        # The name may be the first on-screen title of the recipe itself.
        if (name not in lines[end].text or end > spans[0]['start_index']
                or any(left < span['end'] and span['start'] < lines[end].start for span in taken)
                or any(cue.end > lines[end].start for cue in segment[:-1])
                or any(d['title'] in cue.text for d in dishes if d['dish_id'] != folder.name for cue in segment)):
            raise ValueError('只接受未分配且紧接本菜点名的食材介绍')
        segment = segment[:-1]
    else:
        owners = [(d, s) for d in dishes for s in d['segment_ranges']
                  if s['start_index'] < start and s['end_index'] == end and d['dish_id'] != folder.name]
        before = [s for s in spans if s['end_index'] < start]
        after = [s for s in spans if s['start_index'] > end]
        if (len(owners) != 1 or not before or not after
                or not any(name in cue.text for cue in lines[before[-1]['start_index']:before[-1]['end_index'] + 1])
                or name not in lines[after[0]['start_index']].text
                or left - lines[before[-1]['end_index']].end > 30 or lines[after[0]['start_index']].start - right > 30
                or lines[start - 1].end > left
                or sum(left < s['end'] and s['start'] < right for s in taken) != 1):
            raise ValueError('切回镜头须位于两次点名之间且只涉及另一段的末尾')
        owner = owners[0][0]
        if any(owner['title'] in cue.text for cue in segment):
            raise ValueError('所选片段仍点名另一道菜')
        marker.update(owner=owner['dish_id'], review=_omitted_tail(children[owner['dish_id']], source, left, right))
    return marker, segment, source['video_sha256']


def check(scope, when, text=None, *, observation=False):
    lines = scope[1]
    if (type(when) not in (int, float) or not math.isfinite(when)
            or not lines[0].start <= when < lines[-1].end
            or observation and scope[0]['selection']['kind'] == 'intro'
            or text is not None and not observation and not any(
                cue.start <= when < cue.end and text in cue.text for cue in lines)):
        raise ValueError('同片引用必须对上所选原句和画面位置')


def restore(folder, inputs, marker, cache):
    if not isinstance(marker, dict) or not isinstance(marker.get('selection'), dict):
        raise ValueError('缺少同片依据')
    key = fingerprint_review_content(marker)
    if key not in cache:
        cache[key] = context(folder, inputs, marker['selection'])
    if marker != cache[key][0]:
        raise ValueError('原分段或另一道菜的整理依据已改变')
    return cache[key]


def validate_refs(section, name, refs, lines):
    selected = [lines[i] for i in refs]
    for line in selected:
        marker = line.get('continuity')
        if not marker:
            continue
        if marker['kind'] == 'intro':
            if section != 'ingredients' or not any(
                    v.get('continuity') == marker and name in v['text'] for v in selected):
                raise ValueError('食材介绍仅用于核对有明确名称的食材')
            continue
        group = [v for v in selected if v.get('continuity') == marker]
        if (section != 'steps' or not any(v.get('observation') for v in group)
                or not any(not v.get('observation') for v in group)
                or not any(i < marker['original_count'] and marker['name'] in lines[i]['text'] for i in refs)):
            raise ValueError('切回镜头需同时引用本菜点名、操作字幕和画面观察')
