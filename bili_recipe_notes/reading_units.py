"""Row-scoped unit readings and explicit recipe choices, independent of the transcript."""
from __future__ import annotations

import math
import re

from . import playback_evidence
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
_VIDEO_REPLY = re.compile(r'https://www\.bilibili\.com/video/(BV[A-Za-z0-9]{10})/#reply[1-9]\d*')
_PLAYBACK = re.compile(r'https://www\.bilibili\.com/video/(BV[A-Za-z0-9]{10})\?t=(0|[1-9]\d{0,6})')
_RECIPE_SOURCE = re.compile(
    r'https://(?:m\.xiachufang\.com/recipe/[0-9]{8,10}/|k\.sina\.cn/article_[0-9]+_[a-z0-9]+\.html\?from=food)'
)
_PREP_WEIGHT = re.compile(r'(?:几|[1-9][0-9]?)克')
_HUNDREDS = re.compile(r'([一二三四五六七八九两])百([一二三四五六七八九])十([一二三四五六七八九])')
_FIELDS = {'section', 'row', 'line', 'heard', 'amount', 'bvid', 'uploader', 'quote', 'url'}
_SPOON_FIELDS = _FIELDS | {'written_spoon_for'}
_CAPTION_FIELDS = (_FIELDS - {'amount'}) | {'phrase', 'offset'}
_CHINESE = str.maketrans('時鐘兩醬薑顆壓鍋蔥黃鹽', '时钟两酱姜颗压锅葱黄盐')


def _matches(number, unit, text):
    return re.findall(_PREFIX + re.escape(number + unit) + _SUFFIX, re.sub(r'\s+', '', text))


def _check_phrase(heard, text, quote):
    if not heard or heard not in text or len(_matches(heard, '', text)) != 1 or len(quote) > 60:
        raise ValueError('校读用量需要唯一的原句和简短的同版出处')


def _quantity(heard, text, quote):
    _check_phrase(heard, text, quote)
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


def _ingredient_list(record, item, cues, quote):
    """Validate a run of weighed vegetables, not a standalone count such as two onions."""
    names = {'刀牙': '豆芽', '煮黄': '韭黄', '豆芽': '豆芽', '葱': '葱', '韭黄': '韭黄', '洋葱': '洋葱'}
    parts = re.split('[，、,]', quote)
    if len(quote) > 60 or not 3 <= len(parts) <= 8 or record['section'] != 'ingredients':
        raise ValueError('需逐行核对同版配菜表')
    matches = []
    index = record['line']
    for start in range(max(0, index - len(parts) + 1), index + 1):
        rows = []
        direct = 0
        for cue, part in zip(cues[start:start + len(parts)], parts):
            text = cue.get('text') or ''
            heard = re.fullmatch(r'(([1-9]\d*)\s*颗)的(.+)', text)
            if not heard:
                break
            name = names.get(heard[3])
            if not name or part != heard[2] + '克' + name:
                break
            direct += name == heard[3]
            rows.append((heard[1], heard[2], name))
        if (len(rows) == len(parts) and direct >= 2 and len({row[2] for row in rows}) == len(rows)
                and len({row[1] for row in rows}) >= 2):
            matches.append(rows[index - start])
    if len(matches) != 1 or matches[0][0] != record['heard'] or matches[0][2] != item[0]:
        raise ValueError('连续配菜的名称、顺序或克数不匹配')
    return matches[0][1], '克'


def _weighed_seasoning(record, item, cues, quote):
    """Check a short weighing utterance and the corresponding entry in a written formula."""
    if record['section'] != 'seasonings':
        return None
    index, heard = record['line'], record['heard']
    weight = re.fullmatch(r'([一二三四五六七八九两]|[1-9]\d*)[颗顆](半?)', heard)
    if not weight:
        return None
    name = item[0]
    if name not in ('盐', '糖', '味精', '香醋', '香油', '酱油', '黄酒（料酒）'):
        return None
    raw = cues[index]['text']
    _check_phrase(heard, raw, quote)
    digits = _SINGLE.get(weight[1], weight[1]) + ('.5' if weight[2] else '')
    literal = re.escape(heard)
    text = re.sub(r'\s+', '', raw).strip('。，')
    written = '黄酒' if name == '黄酒（料酒）' else name
    # Do not accept a different product (e.g. 盐水), a range, or the tail of a decimal.
    entry = re.escape(digits + '克' + written)
    if not re.search(r'(?:^|[，、,放加和入])' + entry + r'(?=[，、,。和；]|$)', quote):
        if quote != f'{written}（{digits}克）':
            return None

    def cited(offset):
        j = index + offset
        return cues[j]['text'] if 0 <= j < len(cues) and j in item[2] else ''

    if name == '盐' and text in (heard, '大概就是' + heard):
        if cited(-1) not in ('盐', '就是盐的话'):
            raise ValueError('单独报数时必须引用紧接在前面的调料名')
    elif name == '味精' and text == heard + '围巾':
        # The name is also mistranscribed. Only accept it within the same
        # ordered seasoning sequence, with the next weight independently matched.
        salt = re.fullmatch(r'([一二三四五六七八九两])颗', cited(2))
        if (not salt or cited(1) != '盐' or not cited(3).startswith('胡椒粉')
                or not re.search(entry + '、' + _SINGLE[salt[1]] + r'克盐、\d+(?:\.\d+)?克胡椒粉', quote)):
            raise ValueError('调料名称误转时须逐一核对相邻的盐量和胡椒粉顺序')
    elif name == '酱油' and text == heard + '酵油':
        if (cited(-1) != '糖和醋是一比一' or '香油' not in cited(1)
                or not re.search(r'^(\d+)克糖、\d+克盐、\1克白醋、' + entry + r'和\d+克香油', quote)):
            raise ValueError('酱油需与糖醋比例及香油的顺序同时核对')
    elif name == '黄酒（料酒）' and text == '大约有' + heard + '料酒':
        if ('料酒' not in cited(-2) or '胡椒粉' not in cited(-4)
                or '克胡椒粉、' + entry not in quote):
            raise ValueError('酒的品种和克数须与相邻的调味顺序吻合')
    elif not (re.fullmatch(r'(?:来|夹上|哥他有)?' + literal + re.escape(name) + '吧?', text)
              or re.fullmatch(r'(?:最后加入)?' + re.escape(name) + r'(?:我也割|还割)?' + literal + '(?:左右)?', text)):
        return None
    # Do not silently make an estimated amount exact.
    approx = '约' if text.startswith(('大约', '大概')) or text.endswith('左右') else ''
    return approx + (digits if weight[2] else weight[1]), '克'


def _verify_seasoning(record, item, cue, number, quote):
    # 颗 is a real counter for garlic, peppercorns, etc. Only allow named,
    # non-countable condiments with the amount attached to the same name.
    text = re.sub(r'\s+', '', cue['text']).translate(_CHINESE)
    quote = re.sub(r'\s+', '', quote)
    heard = record['heard'].translate(_CHINESE)
    names = [name for name in ('老抽', '生抽酱油', '味精', '胡椒粉') if name + heard in text]
    # Limit number-first speech to an isolated clause. A list such as
    # 大蒜六颗味精适量 must not move the garlic count to the next seasoning.
    amount_first = re.fullmatch(r'(?:有|放入|加|加入|再加)' + re.escape(heard)
                                + '(味精|胡椒粉|盐|白糖)(?:提鲜)?[。，]?', text)
    if heard.endswith('个'):
        amount_first = re.fullmatch(r'(?:差不多)?(?:有割了|放了|加了)' + re.escape(heard) + '(蜂蜜)', text)
        if not amount_first:
            raise ValueError('不能将计件的食材按克换算')
    if amount_first:
        names.append(amount_first[1])
    if heard.endswith('颗') and re.fullmatch(
            r'(?:还有就是这儿有|放入|加|加入|再加)?' + re.escape(heard) + r'的泡打粉[。，]?', text):
        # Keep the unit attached to the powder, never a nearby count of eggs.
        if not any(re.search(_PREFIX + re.escape(n) + r'克泡打粉(?:[，、。]|$)', quote)
                   for n in {number, _SINGLE.get(number, number)}):
            raise ValueError('同版说明未单列泡打粉克数')
        names.append('泡打粉')
    if (any(alias + heard + '从锅边淋入' in text for alias in ('生猪酱油', '生猪酱有', '生抽酱有'))
            and '从锅边淋入' in quote):
        names.append('生抽酱油')
    if len(names) != 1:
        raise ValueError('原句未明确校读的调料名')
    name = names[0]
    digits = {number, _SINGLE.get(number, number)}
    amounts = {n + '克' for n in digits}
    reverse = (amount_first or name == '泡打粉') and any(_matches(n, '克' + name, quote) for n in digits)
    if not reverse and not any(name + value in quote or name + '（' + value + '）' in quote for value in amounts):
        raise ValueError('同版说明须明确调料名和对应克数')
    if record['section'] == 'seasonings' and item[0] in (name, name + '（拌米）'):
        return
    if (record['section'] == 'steps' and isinstance(item[1], str)
            and name + record['amount'] in item[1]):
        return
    raise ValueError('校读克数须与指定调料或步骤中的调料名相符')


def _heat_reading(record, item, cues, quote):
    """Match the warning or the timing of the same operation before restoring heat."""
    index = record['line']
    text = cues[index]['text']
    heard = record['heard']
    _check_phrase(heard, text, quote)
    if record['section'] != 'steps' or not isinstance(item[1], str):
        raise ValueError('火候校读仅适用于相符的操作步骤')
    if heard == '保持中和':
        # 中和 can actually refer to balancing flavours. Require the explicit
        # warning in the next cited line and dry-frying in the same step.
        if (index + 1 < len(cues) and index + 1 in item[2] and '防止炒糊' in cues[index + 1]['text']
                and any('干炒' in cues[j]['text'] for j in item[2] if type(j) is int and 0 <= j < index)
                and '保持中火防止炒糊' in quote and '中火干炒' in item[1]):
            return '中', '火'
    if heard == '转中途':
        match = re.search(r'([\u4e00-\u9fff]{2}鱼)下锅转中途煎([一二三四五六七八九两])分钟', text)
        if (match and match[1] + '下锅转中火煎' + _SINGLE[match[2]] + '分钟' in quote
                and match[1] + '下锅，转中火煎' + match[2] + '分钟' in item[1]):
            return '中', '火'
    raise ValueError('校读火候须核对同版原句中的动作、时间或防糊提示')


def _spoken_weight(record, item, cues, quote):
    """Keep the digits of a spoken weight and verify what was being weighed."""
    i, heard = record['line'], record['heard']
    text = cues[i]['text']
    _check_phrase(heard, text, quote)
    if i + 1 >= len(cues) or i + 1 not in item[2] or not isinstance(item[1], str):
        raise ValueError('校读口述重量须同时引用相邻的对象')
    next_text = cues[i + 1]['text']
    # A scale reading followed by the spice name and the purpose of adding it.
    # Do not treat 则 in a longer sentence as a unit, or use the next weight.
    decimal = re.fullmatch('([一二三四五六七八九两])点([一二三四五六七八九])则', heard)
    if decimal and text == heard and next_text in ('白芷', '白质'):
        number = _SINGLE[decimal[1]] + '.' + _SINGLE[decimal[2]]
        if (i + 2 < len(cues) and i + 2 in item[2] and cues[i + 2]['text'] in ('增香', '增香的')
                and _matches(number, '克白芷', quote)
                and ((record['section'] == 'seasonings' and item[0] == '白芷')
                     or (record['section'] == 'steps' and '白芷' + number + '克' in item[1]))):
            return number, '克'
    # 两十二克 is a spoken tens construction. Never interpret an isolated
    # 十二克, or a batch weight, as the weight of each piece.
    portion = re.fullmatch('两十([一二三四五六七八九])克', heard)
    if (portion and record['section'] == 'steps'
            and re.fullmatch('(?:多大|每个|每剂)?' + heard + '左右', text)
            and re.fullmatch('一个小?[剂镜]子(?:就行了)?', next_text)):
        number = '2' + _SINGLE[portion[1]]
        if (re.search('分成' + number + '克一[个個]的小[剂劑]子', quote)
                and re.search('每(?:个小?剂子|剂)约' + number + '克', item[1])):
            return number, '克'
    raise ValueError('口述重量须与上下文、同版用量和整理条目相符')


def _filling_weight(record, item, cues, lines, quote, digits):
    """A unitless scale reading needs a second weighed ingredient in the same filling."""
    i = record['line']
    indices = range(i - 2, i + 3)
    if (record['section'] != 'ingredients' or i < 2 or i + 2 >= len(cues)
            or any(j not in item[2] or j >= len(lines) or lines[j] != cues[j] for j in indices)):
        raise ValueError('馅料报数须完整引用前后相邻的原片字幕')
    times = [cues[j].get('start', cues[j].get('start_time')) for j in indices]
    if (not all(type(t) in (float, int) and math.isfinite(t) and t >= 0 for t in times)
            or times != sorted(times) or times[-1] - times[0] > 12):
        raise ValueError('馅料称量须在同一段连续口述中')
    subject, filling, spoken, powder, topping = (cues[j]['text'] for j in indices)
    # Match the whole formula so that neither the next weight nor the weight
    # of a different filling can be borrowed for this ingredient.
    written = re.fullmatch(r'([\u4e00-\u9fff]{2,4})切碎，混合([1-9]\d{2})克([\u4e00-\u9fff]{1,3}豆沙)、'
                           r'([1-9])克([\u4e00-\u9fff]{2,4})粉', quote)
    adjunct = re.fullmatch('要有([一二三四五六七八九])克的([\u4e00-\u9fff]{2,4})在里边', powder)
    number = ''.join(_SINGLE[n] for n in digits.groups())
    if (not written or not adjunct or spoken != record['heard'] or number != written[2]
            or item[0] != written[3] + '馅' or not subject.endswith('就是' + written[3])
            or filling not in ('把这个' + written[1] + '馅', '把这个' + written[1][0] + '馅')
            or (_SINGLE[adjunct[1]], adjunct[2]) != (written[4], written[5])
            or topping != '搁上咱的' + written[1]):
        raise ValueError('馅料、两种用量和配料顺序须与同版配方相符')
    return number, '克'


def _prep_count(record, item, text, quote):
    """克 and 颗 are both plausible. Bind the count to one complete preparation line."""
    heard = record['heard']
    _check_phrase(heard, text, quote)
    if item[2] != [record['line']]:
        raise ValueError('校读颗数须单独引用备料原句')
    if (record['section'] == 'seasonings' and item[0] == '青花椒' and heard == '几克'
            and text == '准备几克青花椒放入碗中备用' and quote == '准备几颗青花椒放入碗中备用'):
        return '几', '颗'
    cut = re.fullmatch(r'准备大蒜' + re.escape(heard) + r'(切成小粒|剁碎)备用', text)
    if not cut or record['section'] != 'ingredients' or item[0] != '大蒜':
        raise ValueError('校读颗数须核对相同食材和备料动作')
    count = heard[:-1]
    # A named but unquantified list entry can only restore an unquantified count.
    # Numeric changes also require the same cut in the author's instructions.
    quote = quote.replace('幾', '几')
    if count == '几' and quote == '大蒜（几颗）':
        return count, '颗'
    if quote not in (f'准备大蒜（{count}颗）{cut[1]}备用', f'准备大蒜{count}颗{cut[1]}备用'):
        raise ValueError('大蒜的数量、单位和切法须与同版原句吻合')
    return count, '颗'


def _context_reading(record, item, text, quote):
    """An isolated numeral is insufficient for these errors. Match the action as well."""
    heard = record['heard']
    section = record['section']
    if heard == '50成热':
        # A stray zero in an impossible oil-heat grade. Do not change degrees,
        # percentages, valid grades or any other number containing '50'.
        _check_phrase(heard, text, quote)
        match = re.search(r'(油温[升烧]至)50成热(之后将(?:处理好的)?([^，。]{2,14})下锅)', text)
        if (match and section == 'steps' and isinstance(item[1], str)
                and re.search('油温(?:烧至|升至)?5成热', item[1]) and match[3] in item[1]
                and any(match[1] + grade + match[2] in quote for grade in ('5成热', '5成'))):
            return '5', '成热'
        raise ValueError('校读油温须核实相同的下锅动作')
    press = re.fullmatch(r'([1-9][0-9]?)度', heard)
    if press:
        _check_phrase(heard, text, quote)
        if (section == 'steps' and re.search('[高刀]压锅压了' + heard, text)
                and '压' + press[1] + '分钟' in quote and isinstance(item[1], str)
                and '高压锅' in item[1] and re.search('压(?:约)?' + press[1] + '分钟', item[1])):
            return press[1], '分钟'
        raise ValueError('压制时间须有同版的压锅动作及相同分钟数')
    tens = re.fullmatch('时([1-9])克', heard)
    if tens:
        _check_phrase(heard, text, quote)
        # 时 and 十 sound alike. Require the same pair of ingredients, the
        # distributive 各 and the same cut on both sides, not just a similar weight.
        digits = '1' + tens[1]
        match = re.search('(大蒜和生姜|生姜和大蒜)各' + heard + '(切成.{1,4}备用)', text)
        if match and match[1] + '各' + digits + '克' + match[2] in quote:
            if section == 'ingredients' and item[0] in ('大蒜', '生姜', '生姜（炒料用）'):
                return digits, '克'
            if (section == 'steps' and isinstance(item[1], str)
                    and match[1] + '各' + digits + '克' in item[1]):
                return digits, '克'
        raise ValueError('校读合用的姜蒜重量须核对两种食材和切法')
    # Keep the actual characters exactly as heard in the evidence and binding.
    if heard not in text:
        raise ValueError('校读用量须保留原始字幕')
    return _quantity(heard.translate(_CHINESE), text.translate(_CHINESE), quote)


def playback_time(url: str) -> int | None:
    match = _PLAYBACK.fullmatch(url)
    return int(match[2]) if match else None


def _check_playback(record, inputs, item, cue, start, second, lines):
    """A short caption read in the original player, not a locally stored frame.

    The reviewer checks the picture. Offline validation restricts a reading to
    the same source, cue and action. It never fills a grade from a homophone.
    """
    source = inputs['source']
    expected = 'https://www.bilibili.com/video/' + record['bvid']
    end = cue.get('end', cue.get('end_time'))
    duration = source.get('duration')
    offset = record.get('offset', 0)
    if (record['url'] != f'{expected}?t={second}'
            or source.get('source_url') not in (expected, expected + '/')
            or inputs['recipe'].get('source_url') not in (expected, expected + '/')
            or any(type(v) not in (float, int) or not math.isfinite(v) for v in (end, duration))
            or type(offset) is not int or abs(offset) > 4
            or ('following' not in record and not start <= second - offset < end)
            or not second < duration or end - start > 12):
        raise ValueError('原片回看必须定位到当前视频的同一条带时间字幕')
    heard, quote = record['heard'], record['quote']
    if (not (2 if 'next_frame' in record else 4) <= len(quote) <= 60 or '://' in quote or '\n' in quote
            or not isinstance(item[1], str) or cue['text'].count(heard) != 1):
        raise ValueError('需要原片画面短引文和唯一对应的原始转写')
    if 'phrase' in record:
        return playback_evidence.check_phrase(record, inputs, item, cue, second, lines, playback_time)
    amount = record['amount']
    # A valid spoken grade conflicting with the caption needs separate review.
    # In particular a caption with the same number elsewhere in the video
    # is not evidence of this temperature or the step it belongs to.
    before, after = cue['text'].split(heard)
    if (record['section'] != 'steps' or not re.fullmatch(r'[1-9]成热', amount)
            or not re.fullmatch(r'[\u4e00-\u9fff]{1,2}热', heard)
            or re.search(r'[一二三四五六七八九十〇零两半]', heard)
            or not before.endswith('油温') or not after.startswith('之后加入')
            or len(after) < 6 or quote != before + amount + after
            or quote not in item[1] or heard in item[1]):
        raise ValueError('原片油温校读必须逐字匹配下料动作、同一食材与整理步骤')
    return fingerprint_review_content({'item': item, 'cue': cue, 'check': record})


def _written_spoon(record, inputs, item, cue, when):
    """Select a written teaspoon quantity for one seasoning. Neither amend nor convert the spoken measure."""
    raw = next((row for i, row in enumerate(inputs['recipe'].get('seasonings', []))
                if record['written_spoon_for'] == f'seasonings:{i}'), None)
    url = 'https://www.bilibili.com/video/' + record['bvid']
    if (not isinstance(raw, dict)
            or record['section'] != 'seasonings' or not _SOURCE.fullmatch(record['url'])
            or inputs['recipe'].get('source_url') not in (url, url + '/')
            or inputs['source'].get('source_url') not in (url, url + '/')):
        raise ValueError('选用同版勺量须指定原视频、配方和原稿调料')
    name = re.fullmatch(r'([\u4e00-\u9fff]+)(?:（[^（）]+）)?', item[0]) if isinstance(item[0], str) else None
    count = re.fullmatch(r'([1-9一二三四五六七八九两])大勺', record['heard'])
    if (not name or not count or raw.get('name') != item[0]
            or raw.get('amount') != record['heard'] or raw.get('source_time') != when
            or item[2] != [record['line']] or cue['text'].strip().removesuffix('。') != record['heard'] + name[1]
            or record['amount'] != _SINGLE.get(count[1], count[1]) + '茶勺' or item[1] != record['amount']
            or record['quote'].replace(' ', '') != name[1] + record['amount']):
        raise ValueError('同版勺量须对应同一调料、工序、口播原句与配方中的完整勺数')
    return fingerprint_review_content({'item': item, 'cue': cue, 'original': raw, 'check': record})


def _verify_unit(record, inputs, content, lines):
    section, row, index = record['section'], record['row'], record['line']
    source = inputs['source']
    heard = record['heard'].translate(_CHINESE)
    prep_weight = _PREP_WEIGHT.fullmatch(heard)
    reply = _VIDEO_REPLY.fullmatch(record['url'])
    second = playback_time(record['url'])
    if 'phrase' in record and second is None:
        raise ValueError('画面短句须使用本条原片的播放时间链接')
    verified_link = second is not None or _SOURCE.fullmatch(record['url']) or (
        reply and reply[1] == record['bvid'] and section == 'seasonings' and heard.endswith(('颗', '颗半'))) or (
        (heard.endswith('颗') or heard in ('50成热', '保持中和', '转中途') or re.fullmatch('时[1-9]克', heard)
         or prep_weight)
        and _RECIPE_SOURCE.fullmatch(record['url']))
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
            or index >= len(lines) or lines[index] != cue
            or type(when) not in (float, int) or not math.isfinite(when) or when < 0):
        raise ValueError('校读单位须直接引用带时间的原始字幕')
    if 'written_spoon_for' in record:
        return _written_spoon(record, inputs, item, cue, when)
    if second is not None:
        return _check_playback(record, inputs, item, cue, when, second, lines)
    quote = record['quote'].translate(_CHINESE)
    quote = re.sub(r'(?<=\d)g(?=盐|蜂蜜|泡打粉)', '克', quote)
    weighed = _weighed_seasoning(record, item, inputs['transcript'], quote)
    hundreds = _HUNDREDS.fullmatch(heard)
    if weighed:
        number, unit = weighed
    elif hundreds:
        number, unit = _filling_weight(record, item, inputs['transcript'], lines, quote, hundreds)
    elif prep_weight:
        number, unit = _prep_count(record, item, cue['text'], quote)
    elif section == 'ingredients' and heard.endswith('颗'):
        number, unit = _ingredient_list(record, item, inputs['transcript'], quote)
    elif heard in ('保持中和', '转中途'):
        number, unit = _heat_reading(record, item, inputs['transcript'], quote)
    elif heard.endswith('则') or heard.startswith('两十'):
        number, unit = _spoken_weight(record, item, inputs['transcript'], quote)
    elif re.fullmatch(r'[1-9]\d*个', heard):
        _check_phrase(heard, cue['text'], quote)
        number, unit = heard[:-1], '克'
    else:
        number, unit = _context_reading(record, item, cue['text'], quote)
    if not weighed and ((heard.endswith('颗') and section != 'ingredients') or heard.endswith('个')):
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
    context = lines[index - 2:index + 3] if hundreds else cue
    return fingerprint_review_content({'item': item, 'cue': context, 'check': record})


def checked_units(records, inputs, content, lines, *, saved=True):
    """Validate the explicit reviewer input without fetching any third-party content."""
    if not isinstance(records, list) or not 0 < len(records) <= 40 or not isinstance(content, dict):
        raise ValueError('校读单位格式无效')
    seen = set()
    result = []
    for entry in records:
        fields = _CAPTION_FIELDS if isinstance(entry, dict) and 'phrase' in entry else _FIELDS
        if isinstance(entry, dict) and 'written_spoon_for' in entry:
            fields = _SPOON_FIELDS
        if fields == _CAPTION_FIELDS and 'following' in entry:
            fields = fields | {'following'} | ({'next_frame'} if 'next_frame' in entry else set())
        if (not isinstance(entry, dict) or set(entry) != (fields | {'sha256'} if saved else fields)
                or any(not isinstance(entry[k], str) or not entry[k].strip()
                       for k in fields - {'row', 'line', 'offset', 'following', 'next_frame'})):
            raise ValueError('校读单位字段无效')
        record = {key: entry[key] for key in fields}
        binding = _verify_unit(record, inputs, content, lines)
        key = (entry['section'], entry['row'], entry['line'], entry['heard'])
        if key in seen or (saved and binding != entry['sha256']):
            raise ValueError('校读单位重复或对应的引用已变化')
        seen.add(key)
        result.append({**record, 'sha256': binding})
    playback_evidence.check_alignment(result, playback_time)
    choices = [r['written_spoon_for'] for r in result if 'written_spoon_for' in r]
    if len(choices) != len(set(choices)):
        raise ValueError('同一原稿调料不能重复选用同版勺量')
    return result
