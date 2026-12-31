"""Bind a manually read player caption to a cue and one displayed recipe row.

The reviewer reads the actual frame. No player, network request or automatic
substitution runs when a reading is submitted, displayed or revalidated.
"""
from __future__ import annotations

import math
import re

from .review_policy import fingerprint_review_content


_FOLD = str.maketrans('醬鍋溫熱後適開將顆分鐘個雞黃輔鹽蔥調單', '酱锅温热后适开将颗分钟个鸡黄辅盐葱调单')
_NUMBER = r'[\d一二三四五六七八九十百千万半两兩零〇.]'
_WEIGHT = re.compile(r'([\u4e00-\u9fff]{2})(\d+(?:\.\d+)?克)')
_GRADE = re.compile(r'([1-9一二三四五六七八九])成热')
_GRADE_DIGITS = str.maketrans('一二三四五六七八九', '123456789')
_FRACTION = re.compile(r'(?<![零一二三四五六七八九十百千万两半点\d])([二三四五六七八九])分之'
                       r'([一二三四五六七八九])(?![零一二三四五六七八九十百千万两半点\d])')


def normalized_fraction(text):
    """Compare the same written numerator and denominator, without calculating a ratio."""
    return _FRACTION.sub(lambda m: f'{m[2]}/{m[1]}'.translate(_GRADE_DIGITS), text)


def _shared_words(text, quote):
    # Spaces between consecutive ASR cues and list entries are not characters
    # in the food names. A digit sequence alone is never a common anchor.
    raw, printed = (re.sub(r'(?<=[\u4e00-\u9fff]) +(?=[\u4e00-\u9fff])', '', s) for s in (text, quote))
    if any(part in printed for part in re.findall(r'(?=([\u4e00-\u9fff]{2}))', raw)):
        return True
    ratio = r'[\u4e00-\u9fff][1-9]/[2-9](?![\d./])'
    return bool(set(re.findall(ratio, normalized_fraction(raw))) & set(re.findall(ratio, printed)))


def _added_weight(record, inputs):
    """A one-character seasoning and an action can survive as separate syllables.

    Keep this limited to the entire, on-time instruction and a named ingredient
    already in the recipe. Never interpret a time word as a weight on its own.
    """
    if (record['section'] != 'steps' or record['offset'] or 'following' in record
            or record['quote'] != record['phrase']):
        return False
    raw = re.fullmatch(r'([\u4e00-\u9fff])在加时刻', record['heard'])
    if not raw or record['quote'] != raw[1] + '再加十克':
        return False
    return any(isinstance(item, dict) and item.get('name') == raw[1]
               for section in ('ingredients', 'seasonings')
               for item in inputs['recipe'].get(section) or [])


def _in_text(phrase, text):
    """Do not quote 1克 out of 11克, 1/2 out of 1/20, or drop a range."""
    if text.count(phrase) != 1:
        return False
    left, _, right = text.partition(phrase)
    if re.match(_NUMBER, phrase) and re.search(rf'(?:{_NUMBER}|[/．到至~～-]|分之)$', left):
        return False
    if re.match(_NUMBER, phrase[-1]) and re.match(rf'(?:{_NUMBER}|[/．~～-])', right):
        return False
    if re.search(r'\d(?:克|斤|勺|个|分钟|秒|小时|毫升)$', phrase) and re.match(r'半|左右|上下|多|至\d|到\d|[~～-]', right):
        return False
    return True


def frames(record):
    """Return the actual captions separately, even for a split measurement."""
    yield record['line'], record['url'], record['quote']
    if 'next_frame' in record:
        other = record['next_frame']
        yield record['line'] + 1, other['url'], other['quote']


def names_second_ingredient(record):
    """In a pair of named ingredients the first caption only locates the second."""
    return 'next_frame' in record and record['next_frame']['quote'] == record['phrase']


def _delayed_ratio(record, cues, inputs, last, second):
    """A merged caption can appear in the silence *after* both spoken cues.

    Require separate, ordered anchors for both lines, no intervening speech
    and a literal measurement shared by the first cue and the selected phrase.
    """
    transcript = inputs['transcript']
    next_line = record['line'] + len(cues)
    if (len(cues) != 2 or record['section'] != 'steps' or record['offset'] or 'next_frame' in record
            or not last < second <= last + 2 or next_line >= len(transcript)):
        return False
    following_cue = transcript[next_line]
    if not isinstance(following_cue, dict):
        return False
    next_start = following_cue.get('start', following_cue.get('start_time'))
    if type(next_start) not in (int, float) or not math.isfinite(next_start) or next_start <= second:
        return False
    measure = r'(?:[1-9]\d*|[一二三四五六七八九十百两]+)(?:克|斤|两|毫升)'
    first, tail = cues[0]['text'], cues[1]['text']
    quote, phrase = record['quote'], record['phrase']
    ratio = re.fullmatch(rf'{measure}([\u4e00-\u9fff]{{1,6}}?)({measure}[\u4e00-\u9fff]{{1,6}})', phrase)
    if (not ratio or not quote.startswith(phrase) or not first.endswith(ratio[2])
            or not _in_text(ratio[2], first) or re.search(measure, first[:-len(ratio[2])] + ' ' + tail)):
        return False
    if not any(isinstance(item, dict) and str(item.get('name', '')).endswith(ratio[1])
               for item in inputs['recipe'].get('ingredients') or []):
        return False
    anchors = re.findall(r'(?=([\u4e00-\u9fff]{3}))', tail)
    return any(anchor in quote[len(phrase):] for anchor in anchors)


def _span(record, inputs, lines, item, second, time_at):
    """A card may cover several consecutive short transcription segments."""
    from .frame_selection_service import _recipe_time_ranges

    following = record['following']
    if not isinstance(following, list) or not 1 <= len(following) <= 5:
        raise ValueError('画面引文需要连续的短字幕')
    first = record['line']
    cues = inputs['transcript'][first:first + 1 + len(following)]
    if len(cues) != len(following) + 1:
        raise ValueError('缺少后续原句')
    start = last = None
    for i, (expected, cue) in enumerate(zip([record['heard'], *following], cues), first):
        begin, end = cue.get('start', cue.get('start_time')), cue.get('end', cue.get('end_time'))
        if (i not in item[2] or i >= len(lines) or lines[i] != cue
                or not isinstance(expected, str) or not expected.strip() or cue['text'] != expected
                or any(type(v) not in (float, int) or not math.isfinite(v) for v in (begin, end))
                or not 0 <= begin < end or (last is not None and not last <= begin <= last + 1)):
            raise ValueError('须逐行引用相邻、按时间排序的完整转写')
        if start is None:
            start, first_end = begin, end
        last = end
    ranges = _recipe_time_ranges(inputs['recipe'])
    aligned = start <= second - record['offset'] < last
    if (last - start > 10 or (not aligned and not _delayed_ratio(record, cues, inputs, last, second))
            or (ranges and not any(r['start'] <= start and last <= r['end'] for r in ranges))):
        raise ValueError('回看位置超出本菜谱的连续短字幕')
    if 'next_frame' in record:
        other = record['next_frame']
        if (not isinstance(other, dict) or set(other) != {'quote', 'url'} or len(following) != 1
                or not all(isinstance(v, str) for v in other.values())):
            raise ValueError('需核对紧接用料名称的下一帧字幕')
        at = time_at(other['url'])
        if (at is None or other['url'] != record['url'].split('?')[0] + f'?t={at}'
                or not second < at <= second + 4 or at >= inputs['source']['duration']
                or not second - record['offset'] < first_end
                or not begin <= at - record['offset'] < last
                or (ranges and not any(r['start'] <= second < at < r['end'] for r in ranges))):
            raise ValueError('第二帧必须在同一原片紧接的下一句中')
    elif record['offset']:
        raise ValueError('跨行画面不能单独平移')
    return cues


def _split_measure(record):
    """Only the ingredient at the end of the first card can own the next weight."""
    match = re.fullmatch(r'(?:放|加)?(\d{1,4}(?:\.\d{1,2})?克)(?:就可以了)?', record['next_frame']['quote'])
    name = record['phrase'].removesuffix(match[1]) if match else ''
    if (not match or name == record['phrase'] or not re.fullmatch(r'[\u4e00-\u9fff]{2,10}', name)
            or not record['quote'].endswith(name) or record['quote'].count(name) != 1
            or not re.fullmatch(r'(?:放|加)?\d+(?:\.\d+)?克(?:就可以了)?', record['following'][0])):
        raise ValueError('两帧报量只允许上一帧末尾的用料与下一帧独立的克数')
    return name + match[1]


def _prepared_ingredient(record, inputs, item, lines, span):
    """A short name by itself is ambiguous. Require a matching preparation
    cue and an independently aligned ingredient immediately before it.
    """
    from .frame_selection_service import _recipe_time_ranges

    first, printed, raw = record['heard'], record['phrase'], record['following'][0]
    names = {i['name'] for i in inputs['recipe'].get('ingredients') or []
             if isinstance(i, dict) and isinstance(i.get('name'), str)}
    # Only a single-character substitution in a two-character name.
    # Do not discard longer cues such as “不要蒜片” or “两片蒜片”.
    if (record['section'] != 'ingredients' or item[1] != '' or record['offset']
            or not re.fullmatch(r'[\u4e00-\u9fff][片丝末丁条块段]', printed)
            or first not in names or printed[0] not in names or first == printed or raw == printed
            or not re.fullmatch(r'[\u4e00-\u9fff]{2,6}', first)
            or not re.fullmatch(r'(?:然后是这个|然后是|先放|加入|放入|下入)?' + first, record['quote'])
            or not re.fullmatch(r'[\u4e00-\u9fff]' + printed[1], raw)
            or re.search(_NUMBER, raw + printed)):
        raise ValueError('相邻下料字幕须保留前料原名，后料须有相同切法且不含用量')
    ranges = _recipe_time_ranges(inputs['recipe'])
    begin = span[0].get('start', span[0].get('start_time'))
    end = span[-1].get('end', span[-1].get('end_time'))
    for index in item[2]:
        if type(index) is not int or not 0 <= index < record['line']:
            continue
        prep = inputs['transcript'][index]
        at = prep.get('start', prep.get('start_time'))
        until = prep.get('end', prep.get('end_time'))
        if (prep == lines[index] and all(type(t) in (int, float) and math.isfinite(t) for t in (at, until))
                and 0 <= at < until <= begin
                and (not ranges or any(r['start'] <= at and end <= r['end'] for r in ranges))
                and re.fullmatch(r'(?:这个)?' + printed + r'是用来[\u4e00-\u9fff]{1,8}的。?', prep['text'])):
            return prep
    raise ValueError('需要直接引用本菜前段说明该切配食材用途的原句')


def check_phrase(record, inputs, item, cue, second, lines, time_at):
    from .frame_selection_service import _in_ranges, _recipe_time_ranges

    heard, quote, phrase = record['heard'], record['quote'], record['phrase']
    span = _span(record, inputs, lines, item, second, time_at) if 'following' in record else None
    selected = quote
    context = span or cue
    if names_second_ingredient(record):
        context = [_prepared_ingredient(record, inputs, item, lines, span), *span]
        selected = record['next_frame']['quote']
    elif 'next_frame' in record:
        selected = _split_measure(record)
    if (not _in_ranges(second, _recipe_time_ranges(inputs['recipe']))
            or heard != cue['text'] or len(heard) > 180
            or not 2 <= len(phrase) <= len(selected) or not _in_text(phrase, selected)
            or (len(phrase) == 2 and record['section'] == 'steps')
            or not re.search(r'[\u4e00-\u9fff]{2}', phrase)
            or quote != quote.strip() or phrase != phrase.strip()
            or any(c in quote for c in '\r\t<>')):
        raise ValueError('原片字幕须保留整条转写，逐字选取同一菜谱的画面短句')
    # Even if a seasoning itself was misheard, there has to be a common
    # ingredient or action in the verbatim caption and the raw cue.
    text = (' '.join(c['text'] for c in span) if span else heard).translate(_FOLD)
    if len(text) > 180:
        raise ValueError('回看字幕过长')
    if not _shared_words(text, quote) and not _added_weight(record, inputs):
        raise ValueError('回看字幕与原句缺少共同的食材或操作')
    grades = _GRADE.findall(text.translate(_GRADE_DIGITS))
    if grades and grades != _GRADE.findall(quote.translate(_GRADE_DIGITS)):
        raise ValueError('不能用回看字幕覆盖与原句冲突的明确油温')
    for name, weight in _WEIGHT.findall(text):
        if (name not in ('加入', '放入') and re.search(re.escape(name) + r'\d+(?:\.\d+)?克', quote)
                and name + weight not in quote):
            raise ValueError('不能覆盖同一用料已明确且冲突的克数')
    name, value, _ = item
    if record['section'] == 'steps':
        if not _in_text(phrase, value):
            raise ValueError('整理步骤应恰好引用一次校读短句')
    else:
        # Parentheses may distinguish e.g. salt used for marinating and
        # salt used later in the sauce. Do not accept an unnamed number.
        if not isinstance(name, str):
            raise ValueError('需要用料名')
        name = re.sub(r'（[^（）]+）$', '', name)
        if not name or (phrase not in (name + value, value + name)
                        and not (value and phrase == value + '的' + name)):
            raise ValueError('须在同一句画面字幕中核对完整用料名和用量')
        if value.endswith('克') and re.search(re.escape(name) + r'\d+(?:\.\d+)?克', text) and name + value not in text:
            raise ValueError('不能覆盖同一用料已明确且冲突的克数')
    return fingerprint_review_content({'item': item, 'cue': context, 'caption': record})


def check_alignment(records, time_at):
    """An offset is valid only across adjacent, distinct, ordered captions."""
    cues = {}
    for rec in records:
        if 'phrase' not in rec:
            continue
        for line, url, quote in frames(rec):
            sample = (time_at(url), quote, rec['offset'])
            if cues.setdefault(line, sample) != sample:
                raise ValueError('同一转写行的回看时间与画面引文不一致')
    for line, (second, quote, offset) in cues.items():
        if not offset:
            continue
        for step in (-1, 1):
            adjacent = cues.get(line + step)
            if (adjacent and adjacent[2] == offset and adjacent[1] != quote
                    and 0 < (adjacent[0] - second) * step <= 10):
                break
        else:
            raise ValueError('错时回看需要相邻原句和同一偏移量的连续画面，不能单条平移')
