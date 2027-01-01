"""Explicit evidence for cooking that continues into a dish from an unassigned gap."""
from __future__ import annotations

import math
from pathlib import Path

from .output_layout import DISH_PLAN_FILE_NAME, iter_dish_output_folders
from .review_policy import fingerprint_review_content
from .storage import read_json
from .video_sources import parse_source


def dependencies(folder: Path):
    if folder.parent.name != 'dishes' or folder.absolute() != folder.resolve():
        return
    parent = folder.parent.parent
    yield parent / 'source.json'
    yield parent / 'transcript.json'
    yield parent / DISH_PLAN_FILE_NAME
    yield parent / 'dishes'
    for child in iter_dish_output_folders(parent):
        yield child / 'recipe.json'


def checked_context(folder: Path, inputs):
    from .source_recovery import checked_split

    if (folder.parent.name != 'dishes' or folder.absolute() != folder.resolve()
            or any((folder / name).is_symlink() for name in ('source.json', 'transcript.json', 'recipe.json'))):
        raise ValueError('需要指定本菜的原始分段目录')
    recipe = inputs['recipe']
    child = read_json(folder / 'source.json', expected_type=dict)
    original, lines, plan, children, taken, _ = checked_split(folder.parent.parent, child)
    url = recipe.get('source_url')
    source = parse_source(url or '')
    digest = original.get('video_sha256')
    if (source.platform != 'douyin' or not digest or children.get(recipe.get('dish_id')) != folder
            or child.get('dish_id') != folder.name or original.get('source_url') != url
            or original.get('video_id') != source.video_id or not original.get('creator_uid')
            or any(original.get(key) != child.get(key) for key in
                   ('video_id', 'creator_uid', 'source_url', 'duration', 'video_sha256'))
            or any(recipe.get(key) != child.get(key) for key in ('source_segment_ranges', 'source_time_ranges'))):
        raise ValueError('相邻画面须与原片、作者和本菜完全一致')
    binding = fingerprint_review_content([digest, original['creator_uid'], plan['input_fingerprint'],
                                          [[d['dish_id'], d['segment_ranges']] for d in plan['dishes']]])
    return original, lines, plan, children, taken, binding


def context(folder: Path, inputs, selection):
    if not isinstance(selection, dict) or set(selection) != {'start_index', 'next_index', 'ingredient'}:
        raise ValueError('需要指定本菜之前的未分配字幕')
    start, stop, name = (selection[k] for k in ('start_index', 'next_index', 'ingredient'))
    recipe = inputs['recipe']
    if (type(start) is not int or type(stop) is not int or not 0 <= start < stop
            or not isinstance(name, str) or not name.strip()
            or not any(row.get('name') == name for row in recipe.get('ingredients', []))):
        raise ValueError('需要给出关联的原食材和准确的相邻字幕范围')
    original, lines, plan, _, taken, binding = checked_context(folder, inputs)
    if (stop >= len(lines) or name not in lines[stop].text
            or not any(span['start_index'] == stop for span in recipe['source_segment_ranges'])):
        raise ValueError('后续字幕必须是点明该食材的本菜片段开头')
    gap = lines[start:stop]
    left, right = gap[0].start, lines[stop].start
    if (not 0 <= left < right <= original['duration']
            or any(line.end > right for line in gap)
            or any(left < span['end'] and span['start'] < right for span in taken)
            or any(start <= span['end_index'] and span['start_index'] < stop
                   for dish in plan['dishes'] for span in dish['segment_ranges'])):
        raise ValueError('所选前序字幕越界或已归入菜品')
    return {'selection': dict(selection), 'binding': binding}, gap, original['video_sha256']


def check(scope, when, text=None):
    if (type(when) not in (int, float) or not math.isfinite(when)
            or not any(line.start <= when < line.end and (text is None or text in line.text) for line in scope[1])):
        raise ValueError('回看时间或字幕不在核对过的未分配片段内')


def restore(folder, inputs, marker, cache):
    if not isinstance(marker, dict) or not isinstance(marker.get('selection'), dict):
        raise ValueError('缺少前序片段来源')
    if cache.get('scope') is None:
        cache['scope'] = context(folder, inputs, marker['selection'])
    if marker != cache['scope'][0]:
        raise ValueError('前序片段或原分菜依据已变化')
    return cache['scope']
