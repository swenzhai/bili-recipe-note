"""Row-scoped corrections to misheard units, independent of the original transcript."""
from __future__ import annotations

import math
import re

from .review_policy import fingerprint_review_content


# Only unambiguous transcription patterns reviewed in context are eligible.
# A bare number, a different valid unit or a missing digit needs more evidence.
_READINGS = {'色': '克', '套': '克', '小一上': '小时', '小以上': '小时',
             '盆油': '成', '个葱': '分钟'}
_SINGLE = dict(zip('一二三四五六七八九两', '1234567892'))
_NUMERIC = r'\d一二三四五六七八九十百千万萬零半两兩点'
_PREFIX = rf'(?<![{_NUMERIC}])(?<![{_NUMERIC}][.．/])(?<!分之)'
_SUFFIX = r'(?![0-9]|[.．/][0-9])'
_SOURCE = re.compile(r'https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}')
_FIELDS = {'section', 'row', 'line', 'heard', 'amount', 'bvid', 'uploader', 'quote', 'url'}


def _matches(number, unit, text):
    return re.findall(_PREFIX + re.escape(number + unit) + _SUFFIX, re.sub(r'\s+', '', text))


def _verify_unit(record, inputs, content, lines):
    section, row, index = record['section'], record['row'], record['line']
    source = inputs['source']
    if (not re.fullmatch(r'BV[A-Za-z0-9]{10}', record['bvid']) or record['bvid'] != source.get('bvid')
            or record['uploader'] != source.get('uploader') or not _SOURCE.fullmatch(record['url'])
            or str(inputs['recipe'].get('source_url', '')).startswith('pdf:')):
        raise ValueError('校读单位需要同一作者、视频和已核对的同版出处')
    if (section not in ('ingredients', 'seasonings', 'steps') or type(row) is not int
            or not isinstance(content.get(section), list) or not 0 <= row < len(content[section])
            or type(index) is not int or not 0 <= index < len(inputs['transcript'])):
        raise ValueError('校读单位引用的条目或字幕无效')
    item = content[section][row]
    cue = inputs['transcript'][index]
    when = cue.get('start', cue.get('start_time'))
    if (not isinstance(item, list) or len(item) != 3 or not isinstance(item[2], list) or index not in item[2]
            or lines[index] != cue or type(when) not in (float, int) or not math.isfinite(when) or when < 0):
        raise ValueError('校读单位须直接引用带时间的原始字幕')
    match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?|[一二三四五六七八九两])(.+)', record['heard'])
    if not match or match[2] not in _READINGS or len(_matches(match[1], match[2], cue['text'])) != 1:
        raise ValueError('原句没有唯一可核对的单位误写')
    unit = _READINGS[match[2]]
    number = _SINGLE.get(match[1], match[1])
    quote = record['quote'].translate(str.maketrans('時鐘兩', '时钟两'))
    if (not isinstance(item[1], str) or len(quote) > 60 or record['amount'] != match[1] + unit
            or not any(_matches(n, unit, quote) for n in {number, match[1]})
            or (section == 'steps' and not _matches(match[1], unit, item[1]))
            or (section != 'steps' and item[1] != record['amount'])):
        raise ValueError('校读单位须保留原数值，并与同版原句和指定条目相符')
    return fingerprint_review_content({'item': item, 'cue': cue, 'check': record})


def checked_units(records, inputs, content, lines, *, saved=True):
    """Validate the explicit reviewer input without fetching any third-party content."""
    if not isinstance(records, list) or not 0 < len(records) <= 40 or not isinstance(content, dict):
        raise ValueError('校读单位格式无效')
    seen = set()
    result = []
    for entry in records:
        if (not isinstance(entry, dict) or set(entry) != (_FIELDS | {'sha256'} if saved else _FIELDS)
                or any(not isinstance(entry[k], str) or not entry[k].strip()
                       for k in _FIELDS - {'row', 'line'})):
            raise ValueError('校读单位字段无效')
        record = {key: entry[key] for key in _FIELDS}
        binding = _verify_unit(record, inputs, content, lines)
        key = (entry['section'], entry['row'], entry['line'], entry['heard'])
        if key in seen or (saved and binding != entry['sha256']):
            raise ValueError('校读单位重复或对应的引用已变化')
        seen.add(key)
        result.append({**record, 'sha256': binding})
    return result
