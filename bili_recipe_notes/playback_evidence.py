"""Bind a manually read player caption to a cue and one displayed recipe row.

The reviewer reads the actual frame. No player, network request or automatic
substitution runs when a reading is submitted, displayed or revalidated.
"""
from __future__ import annotations

import re

from .review_policy import fingerprint_review_content


_FOLD = str.maketrans('醬鍋溫熱後適開將顆分鐘個雞黃輔鹽蔥調單', '酱锅温热后适开将颗分钟个鸡黄辅盐葱调单')
_NUMBER = r'[\d一二三四五六七八九十百千万半两兩零〇.]'
_WEIGHT = re.compile(r'([\u4e00-\u9fff]{2})(\d+(?:\.\d+)?克)')
_GRADE = re.compile(r'([1-9一二三四五六七八九])成热')
_GRADE_DIGITS = str.maketrans('一二三四五六七八九', '123456789')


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


def check_phrase(record, inputs, item, cue, second):
    from .frame_selection_service import _in_ranges, _recipe_time_ranges

    heard, quote, phrase = record['heard'], record['quote'], record['phrase']
    if (not _in_ranges(second, _recipe_time_ranges(inputs['recipe']))
            or heard != cue['text'] or len(heard) > 180
            or not 3 <= len(phrase) <= len(quote) or not _in_text(phrase, quote)
            or not re.search(r'[\u4e00-\u9fff]{2}', phrase)
            or quote != quote.strip() or phrase != phrase.strip()
            or any(c in quote for c in '\r\t<>')):
        raise ValueError('原片字幕须保留整条转写，逐字选取同一菜谱的画面短句')
    # Even if a seasoning itself was misheard, there has to be a common
    # ingredient or action in the verbatim caption and the raw cue.
    text = heard.translate(_FOLD)
    if not any(text[i:i + 2] in quote and re.fullmatch(r'[\u4e00-\u9fff]{2}', text[i:i + 2])
               for i in range(len(text) - 1)):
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
    return fingerprint_review_content({'item': item, 'cue': cue, 'caption': record})


def check_alignment(records, time_at):
    """An offset is valid only across adjacent, distinct, ordered captions."""
    cues = {}
    for rec in records:
        if 'phrase' not in rec:
            continue
        line = rec['line']
        sample = (time_at(rec['url']), rec['quote'], rec['offset'])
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
