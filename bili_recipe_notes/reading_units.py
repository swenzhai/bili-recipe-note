"""Row-scoped corrections to misheard units, independent of the original transcript."""
from __future__ import annotations

import math
import re

from .review_policy import fingerprint_review_content


# Only unambiguous transcription patterns reviewed in context are eligible.
# A bare number, a different valid unit or a missing digit needs more evidence.
_READINGS = {'色': '克', '套': '克', '颗': '克', '小一上': '小时', '小以上': '小时',
             '盆油': '成', '个葱': '分钟', '熟': '勺'}
_SINGLE = dict(zip('一二三四五六七八九两', '1234567892'))
_NUMERIC = r'\d一二三四五六七八九十百千万萬零半两兩点'
_PREFIX = rf'(?<![{_NUMERIC}])(?<![{_NUMERIC}][.．/])(?<!分之)'
_SUFFIX = r'(?![0-9]|[.．/][0-9])'
_SOURCE = re.compile(r'https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}')
_RECIPE_SOURCE = re.compile(
    r'https://(?:m\.xiachufang\.com/recipe/[0-9]{8,10}/|k\.sina\.cn/article_[0-9]+_[a-z0-9]+\.html\?from=food)'
)
_FIELDS = {'section', 'row', 'line', 'heard', 'amount', 'bvid', 'uploader', 'quote', 'url'}
_CHINESE = str.maketrans('時鐘兩醬薑顆', '时钟两酱姜颗')


def _matches(number, unit, text):
    return re.findall(_PREFIX + re.escape(number + unit) + _SUFFIX, re.sub(r'\s+', '', text))


def _quantity(heard, text, quote):
    if not heard or heard not in text or len(_matches(heard, '', text)) != 1 or len(quote) > 60:
        raise ValueError('校读用量需要唯一的原句和简短的同版出处')
    # A garbled decimal separator may only be restored between existing digits.
    # Retain the spoken unit. An unqualified decimal needs the named ingredient
    # immediately attached to the number in the second source.
    decimal = re.fullmatch(r'([0-9]+)边([0-9]+)(克|毫升)', heard)
    if decimal:
        literal = f'{decimal[1]}.{decimal[2]}'
        if not _matches(literal, decimal[3], quote) and not _matches(literal, '的', quote):
            raise ValueError('校读小数须有同版原值')
        return literal, decimal[3]
    # In a mixed fraction the linking sound 又 can be transcribed as 用.
    # Require the *same* whole number, numerator, denominator and spoken unit.
    mixed = re.fullmatch(r'([一二三四五六七八九两])用([二三四五六七八九])分之([一二三四五六七八])(杯|勺)', heard)
    if mixed:
        whole, denominator, numerator, unit = mixed.groups()
        if _SINGLE[numerator] >= _SINGLE[denominator]:
            raise ValueError('校读带分数的分子或分母无效')
        literal = heard[:-len(unit)].replace('用', '又')
        digits = f'{_SINGLE[whole]}+{_SINGLE[numerator]}/{_SINGLE[denominator]}'
        spellings = [literal, digits]
    else:
        match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?|[一二三四五六七八九两])(.+)', heard)
        if not match or match[2] not in _READINGS:
            raise ValueError('无法确认原句的单位误写')
        literal = match[1]
        unit = _READINGS[match[2]]
        spellings = [literal, _SINGLE.get(literal, literal)]
    if not any(_matches(n, unit, quote) for n in spellings):
        raise ValueError('同版原句不支持校读后的用量或单位')
    return literal, unit


def _verify_seasoning(record, item, cue, number, quote):
    # 颗 is a real counter for garlic, peppercorns, etc. Only allow named,
    # non-countable condiments with the amount immediately after the same name.
    text = re.sub(r'\s+', '', cue['text'])
    quote = re.sub(r'\s+', '', quote)
    heard = record['heard']
    names = [name for name in ('老抽', '生抽酱油', '味精') if name + heard in text]
    if '生猪酱油' + heard + '从锅边淋入' in text and '从锅边淋入' in quote:
        names.append('生抽酱油')
    if len(names) != 1:
        raise ValueError('原句未明确校读的调料名')
    name = names[0]
    digits = {number, _SINGLE.get(number, number)}
    amounts = {n + '克' for n in digits}
    if not any(name + value in quote or name + '（' + value + '）' in quote for value in amounts):
        raise ValueError('同版说明须明确调料名和对应克数')
    if record['section'] == 'seasonings' and item[0] == name:
        return
    if (record['section'] == 'steps' and isinstance(item[1], str)
            and name + record['amount'] in item[1]):
        return
    raise ValueError('校读克数须与指定调料或步骤中的调料名相符')


def _verify_unit(record, inputs, content, lines):
    section, row, index = record['section'], record['row'], record['line']
    source = inputs['source']
    verified_link = _SOURCE.fullmatch(record['url']) or (
        record['heard'].endswith('颗') and _RECIPE_SOURCE.fullmatch(record['url']))
    if (not re.fullmatch(r'BV[A-Za-z0-9]{10}', record['bvid']) or record['bvid'] != source.get('bvid')
            or record['uploader'] != source.get('uploader') or not verified_link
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
    quote = record['quote'].translate(_CHINESE)
    number, unit = _quantity(record['heard'], cue['text'], quote)
    if record['heard'].endswith('颗'):
        _verify_seasoning(record, item, cue, number, quote)
    if record['heard'].endswith('熟'):
        # 熟 may actually describe doneness. Require a matching named sauce in both
        # sources and bind the spoon count to its seasoning row alone.
        ingredient = item[0]
        if (section != 'seasonings' or not isinstance(ingredient, str) or not ingredient.endswith('酱')
                or len(ingredient) < 2 or ingredient + record['heard'] not in cue['text']
                or not any(_matches(n, unit + ingredient, quote) for n in {number, _SINGLE.get(number, number)})):
            raise ValueError('校读勺数时须有两处相符的酱料名')
    if '边' in record['heard'] and not _matches(number, unit, quote):
        if (section == 'steps' or not isinstance(item[0], str) or not item[0]
                or not _matches(number, '的' + item[0], quote)):
            raise ValueError('同版小数未指明所校读的食材')
    if (not isinstance(item[1], str) or record['amount'] != number + unit
            or (section == 'steps' and not _matches(number, unit, item[1]))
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
