import json

import pytest

from bili_recipe_notes import ai_review, ai_review_runner, reading_review
from bili_recipe_notes.review_policy import get_review_state, list_review_history, load_ai_review, set_ai_review_visibility
from test_ai_review import answer, mock_answer, write_recipe
from test_ai_review_runner import launch_without_worker


def suggestion():
    return {'title': '炒鸡蛋', 'ingredients': [['鸡蛋', '两个', [0]]], 'seasonings': [['盐', '少许', [0]]],
            'steps': [['炒制', '加少许盐，中火炒熟。', [0]]], 'questions': []}


def test_filling_weight_requires_named_paste_second_weight_and_same_timed_sequence():
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    words = ['这是原料就是红豆沙', '把这个杏仁馅', '一百二十三', '要有四克的可可在里边', '搁上咱的杏仁']
    quote = '杏仁切碎，混合123克红豆沙、4克可可粉'
    record = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0,
              'section': 'ingredients', 'line': 2, 'heard': words[2], 'amount': '123克', 'quote': quote}

    def verify(refs=None, name='红豆沙馅', replace=None, saved=None, delay=0, **changes):
        cues = [{'text': (replace or {}).get(i, word), 'start': 10 + i + (delay if i == 4 else 0)}
                for i, word in enumerate(words)]
        inputs = {'source': source, 'recipe': {}, 'transcript': cues}
        item = {changes.get('section', 'ingredients'): [[name, '123克', refs or list(range(5))]]}
        return checked_units(saved or [{**record, **changes}], inputs, item, cues, saved=saved is not None)

    saved = verify()
    assert verify(saved=saved) == saved
    assert verify(replace={1: '把这个杏馅'})[0]['amount'] == '123克'
    for changes in ({'refs': [0, 1, 2, 3]}, {'name': '白豆沙馅'}, {'section': 'steps'}, {'delay': 20},
                    {'section': 'seasonings'}, {'heard': '一百二十四'}, {'amount': '123斤'},
                    {'replace': {0: '就是白豆沙'}}, {'replace': {1: '还有黄油'}},
                    {'replace': {2: '一百二十三毫升'}}, {'replace': {3: '要有五克的可可在里边'}},
                    {'replace': {4: '搁上咱的芝麻'}}, {'replace': {1: '把这个杏馅'}, 'saved': saved}):
        with pytest.raises(ValueError):
            verify(**changes)
    for bad in ('123克红豆沙', '杏仁切碎，混合4克可可粉、123克红豆沙', quote.replace('123', '1123'),
                quote.replace('123', '132'), quote.replace('红豆沙', '白豆沙'), quote.replace('4克', '5克'),
                quote.replace('可可', '抹茶'), quote.replace('杏仁', '腰果'), quote.replace('克', '两')):
        with pytest.raises(ValueError):
            verify(quote=bad)


def test_mixed_measure_preserves_every_spoken_digit_and_the_unit():
    from bili_recipe_notes.reading_units import checked_units

    cues = [{'text': '面粉两用三分之一杯', 'start': 4.12}]
    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    inputs = {'recipe': {}, 'source': source, 'transcript': cues}
    item = {'ingredients': [['面粉', '两又三分之一杯', [0]]]}
    record = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0, 'section': 'ingredients',
              'line': 0, 'heard': '两用三分之一杯', 'amount': '两又三分之一杯', 'quote': '面粉 2+1/3杯'}

    def verify(**values):
        return checked_units([{**record, **values}], inputs, item, cues, saved=False)

    saved = verify()
    assert checked_units(saved, inputs, item, cues) == saved
    for quote in ['1/3杯', '12+1/3杯', '2+1/4杯', '2+2/3杯', '2+1/3勺', '2.33杯']:
        with pytest.raises(ValueError):
            verify(quote=quote)
    with pytest.raises(ValueError):
        verify(amount='两又三分之二杯')
    cues[0]['text'] = '面粉十二用三分之一杯'
    with pytest.raises(ValueError):
        verify(heard='二用三分之一杯', amount='二又三分之一杯')


@pytest.mark.parametrize('text,name,heard,amount,quote,bad_quotes', [
    ('小茴香7边5克', '小茴香', '7边5克', '7.5克', '放7.5的小茴香', ['7.5的盐', '7.5', '17.5克', '7.5斤']),
    ('这里花生酱三熟', '花生酱', '三熟', '三勺', '3勺花生醬', ['3勺', '3勺麻醬', '13勺花生醬']),
])
def test_spoon_and_decimal_checks_require_the_original_measure_and_ingredient(text, name, heard, amount,
                                                                             quote, bad_quotes):
    from bili_recipe_notes.reading_units import checked_units

    cues = [{'text': text, 'start': 14}]
    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    inputs = {'recipe': {}, 'source': source, 'transcript': cues}
    item = {'seasonings': [[name, amount, [0]]]}
    record = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0, 'section': 'seasonings',
              'line': 0, 'heard': heard, 'amount': amount, 'quote': quote}
    assert checked_units([record], inputs, item, cues, saved=False)[0]['amount'] == amount
    for bad in bad_quotes:
        with pytest.raises(ValueError):
            checked_units([{**record, 'quote': bad}], inputs, item, cues, saved=False)
    cues[0]['text'] = '其他食材' + heard.rstrip('克')
    with pytest.raises(ValueError):
        checked_units([record], inputs, item, cues, saved=False)


@pytest.mark.parametrize('section,texts,heard,amount,quote,row,wrong', [
    ('seasonings', ['二点四则', '白质', '增香的'], '二点四则', '2.4克', '2.4克白芷', ['白芷', '2.4克'],
     ['胡椒粉', '2.4克']),
    ('steps', ['二点四则', '白芷', '增香'], '二点四则', '2.4克', '水、2.4克白芷、12克糖',
     ['调味', '用白芷2.4克增香。'], ['调味', '用白芷增香，放盐2.4克。']),
    ('steps', ['多大两十二克左右', '一个镜子就行了'], '两十二克', '22克', '分成22克一個的小劑子',
     ['分剂', '每剂约22克。'], ['分剂', '整团约22克。']),
    ('steps', ['两十三克左右', '一个剂子'], '两十三克', '23克', '分成23克一个的小剂子',
     ['分剂', '每个剂子约23克。'], ['分剂', '每个剂子23克。']),
])
def test_spoken_weights_require_adjacent_subject_and_same_digits(section, texts, heard, amount, quote, row, wrong):
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    record = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0, 'section': section,
              'line': 0, 'heard': heard, 'amount': amount, 'quote': quote}

    def verify(words=texts, entry=row, refs=None, saved=None, **changes):
        cues = [{'text': text, 'start': 23.0 + i} for i, text in enumerate(words)]
        inputs = {'recipe': {}, 'source': source, 'transcript': cues}
        data = {section: [[*entry, list(range(len(words))) if refs is None else refs]]}
        return checked_units(saved or [{**record, **changes}], inputs, data, cues, saved=saved is not None)

    saved = verify()
    assert verify(saved=saved) == saved
    with pytest.raises(ValueError):
        verify(entry=wrong)
    with pytest.raises(ValueError):
        verify(refs=[0])
    with pytest.raises(ValueError):
        verify(words=texts[:1])
    with pytest.raises(ValueError):
        verify(words=[texts[0], '黄酒', *texts[1:]], saved=saved)
    with pytest.raises(ValueError):
        verify(words=['一' + texts[0], *texts[1:]])
    for bad in (amount, quote.replace(amount, '1' + amount), quote.replace('克', '两')):
        with pytest.raises(ValueError):
            verify(quote=bad)
    if heard.endswith('则'):
        with pytest.raises(ValueError):
            verify(words=[*texts[:2], '下一味'])
        with pytest.raises(ValueError):
            verify(quote='12.4克白芷')
        with pytest.raises(ValueError):
            verify(words=['二点四', *texts[1:]], heard='二点四')


@pytest.mark.parametrize('text,name,heard,amount,quote,url', [
    ('加入老抽两颗转小火翻炒几下', '老抽', '两颗', '两克', '加入老抽2克转小火翻炒几下',
     'https://m.xiachufang.com/recipe/12345678/'),
    ('加入味精一颗', '味精', '一颗', '一克', '味精（1克）', 'https://m.xiachufang.com/recipe/87654321/'),
    ('加入胡椒粉兩顆拌勻', '胡椒粉', '兩顆', '两克', '胡椒粉（2克）', 'https://www.youtube.com/watch?v=abcdefghijk'),
    ('加入生猪酱有两颗从锅边淋入', '生抽酱油', '两颗', '两克', '加入生抽酱油2克从锅边淋入',
     'https://m.xiachufang.com/recipe/87654321/'),
    ('然后再加入生抽酱有两颗从锅边淋入翻炒均匀', '生抽酱油', '两颗', '两克', '生抽酱油2克从锅边淋入',
     'https://m.xiachufang.com/recipe/12345678/'),
    ('再加入生猪酱油3颗从锅边淋入', '生抽酱油', '3颗', '3克', '加入生抽酱油（3克）从锅边淋入',
     'https://k.sina.cn/article_1234567890_abc123.html?from=food'),
])
def test_check_condiment_grams_needs_both_sources_and_the_correct_target(text, name, heard, amount, quote, url):
    from bili_recipe_notes.reading_units import checked_units

    cues = [{'text': text, 'start': 101.56}]
    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    inputs = {'recipe': {}, 'source': source, 'transcript': cues}
    item = {'seasonings': [[name, amount, [0]]], 'steps': [['调味', '放入' + name + amount, [0]]]}
    record = {**source, 'url': url, 'row': 0, 'section': 'seasonings', 'line': 0, 'heard': heard,
              'amount': amount, 'quote': quote}

    def verify(**changes):
        return checked_units([{**record, **changes}], inputs, item, cues, saved=False)

    assert checked_units(verify(), inputs, item, cues)[0]['amount'] == amount
    verify(section='steps')
    for bad in (quote.replace(name, '白糖'), quote.replace('克', '颗'), quote.replace('克', '0克'),
                quote.replace('克', '毫升'), amount):
        with pytest.raises(ValueError):
            verify(quote=bad)
    with pytest.raises(ValueError):
        verify(url=url + '&redirect=123')
    item['seasonings'][0][0] = '花椒'
    item['steps'][0][1] = '放入' + name + '，白糖' + amount
    for section in ('steps', 'seasonings'):
        with pytest.raises(ValueError):
            verify(section=section)
    cues[0]['text'] = '大蒜' + heard
    item['seasonings'][0][0] = '大蒜'
    with pytest.raises(ValueError):
        verify(quote='大蒜' + amount)


@pytest.mark.parametrize('line,heard,amount,quote,action,bad,other', [
    ('油温烧至50成热之后将处理好的鸡肉下锅', '50成热', '5成热', '油温烧至5成热之后将处理好的鸡肉下锅',
     '油温烧至5成热，下鸡肉。', '油温烧至5成热之后将处理好的鸭肉下锅', '油温烧至5成热，下鱼块。'),
    ('油温升至50成热之后将青花椒和辣椒下锅', '50成热', '5成热', '油温升至5成之后将青花椒和辣椒下锅',
     '油温升至5成热，放入青花椒和辣椒。', '油温5成热', '青花椒和辣椒下锅，煎至5成热。'),
    ('刀压锅压了35度', '35度', '35分钟', '壓35分鐘左右', '用高压锅压约35分钟。', '蒸35分钟', '煎约35分钟。'),
    ('准备大蒜和生姜各时5克切成小粒备用', '时5克', '15克', '大蒜和生姜各15克切成小粒备用',
     '大蒜和生姜各15克，切小粒。', '大蒜和生姜各15克切成片备用', '大蒜和葱各15克。'),
])
def test_contextual_readings_require_action_in_both_sources_and_the_same_food(line, heard, amount, quote,
                                                                             action, bad, other):
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    cues = [{'text': line, 'start': 12.5}]
    inputs = {'recipe': {}, 'source': source, 'transcript': cues}
    record = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0, 'section': 'steps',
              'line': 0, 'heard': heard, 'amount': amount, 'quote': quote}
    item = {'steps': [['示范', action, [0]]], 'ingredients': [['葱', amount, [0]]]}

    def verify(**changes):
        return checked_units([{**record, **changes}], inputs, item, cues, saved=False)

    saved = verify()
    assert checked_units(saved, inputs, item, cues) == saved
    with pytest.raises(ValueError):
        verify(quote=bad)
    with pytest.raises(ValueError):
        verify(section='ingredients')
    if heard == '时5克':
        for name in ('大蒜', '生姜'):
            item['ingredients'][0][0] = name
            verify(section='ingredients')
    item['steps'][0][1] = other
    with pytest.raises(ValueError):
        verify()
    item['steps'][0][1] = action
    cues[0]['text'] = '烘烤时' + heard
    with pytest.raises(ValueError):
        verify()


@pytest.mark.parametrize('sentences,index,heard,name,amount,quote', [
    (['来两颗盐吧'], 0, '两颗', '盐', '两克', '胡椒粉、2克鹽、少量醬油'),
    (['夹上八颗味精'], 0, '八颗', '味精', '八克', '3克糖、8克味精'),
    (['味精三颗左右'], 0, '三颗', '味精', '约三克', '3克味精'),
    (['盐', '两颗'], 1, '两颗', '盐', '两克', '2克鹽'),
    (['就是盐的话', '大概就是两颗'], 1, '两颗', '盐', '约两克', '2克鹽'),
    (['两颗半盐'], 0, '两颗半', '盐', '2.5克', '2.5克鹽、2.5克糖'),
    (['糖我也割两颗半'], 0, '两颗半', '糖', '2.5克', '2.5克鹽、2.5克糖'),
    (['三颗围巾', '盐', '两颗', '胡椒粉就一点'], 0, '三颗', '味精', '三克', '3克味精、2克鹽、0.5克胡椒粉'),
    (['胡椒粉', '加点料酒', '加点料酒', '抓匀', '大约有五颗料酒'], 4, '五颗', '黄酒（料酒）', '约五克',
     '0.5克胡椒粉、5克黃酒'),
    (['糖和醋是一比一', '两颗酵油', '放一点香油'], 1, '两颗', '酱油', '两克',
     '70克糖、5克鹽、70克白醋、2克醬油和1克香油'),
    (['最后加入香醋两颗'], 0, '两颗', '香醋', '两克', '香醋（2克）'),
])
def test_weighed_condiment_requires_the_right_utterance_and_written_entry(sentences, index, heard, name,
                                                                         amount, quote):
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    cues = [{'text': s, 'start': j * 2.5} for j, s in enumerate(sentences)]
    data = {'recipe': {}, 'source': source, 'transcript': cues}
    url = 'https://www.youtube.com/watch?v=abcdefghijk'
    if name == '香醋':
        url = 'https://www.bilibili.com/video/BV13p411d7oQ/#reply12345678'
    record = {**source, 'url': url, 'row': 0, 'section': 'seasonings', 'line': index, 'heard': heard,
              'amount': amount, 'quote': quote}
    row = [name, amount, list(range(len(cues)))]
    recipe = {'seasonings': [row]}

    def verify(**changes):
        return checked_units([{**record, **changes}], data, recipe, cues, saved=False)

    saved = verify()
    assert checked_units(saved, data, recipe, cues) == saved
    for wrong in ('大蒜（2克）', '12克盐', '2克盐水', '1-2克盐', '0.2克盐', '8克味精水', '12.5克糖'):
        with pytest.raises(ValueError):
            verify(quote=wrong)
    for tail in ('BV13p411d7oP/#reply1234', 'BV13p411d7oQ/#reply1?url=x', 'BV13p411d7oQ/'):
        with pytest.raises(ValueError):
            verify(url='https://www.bilibili.com/video/' + tail)
    if len(sentences) > 1:
        row[2] = [index]
        with pytest.raises(ValueError):
            verify()
        row[2] = list(range(len(cues)))
    if amount.startswith('约'):
        row[1] = amount[1:]
        with pytest.raises(ValueError):
            verify(amount=row[1])
        row[1] = amount
    cues[index]['text'] = '大蒜' + heard + '盐适量'
    with pytest.raises(ValueError):
        verify()


def test_powder_measure_keeps_the_number_bound_to_the_named_powder():
    from bili_recipe_notes.reading_units import checked_units

    cue = {'text': '还有就是这儿有两颗的泡打粉', 'start': 4.3}
    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    data = {'recipe': {}, 'source': source, 'transcript': [cue]}
    recipe = {'seasonings': [['泡打粉', '两克', [0]]], 'steps': [['混合', '泡打粉两克与面粉混合。', [0]]]}
    record = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0, 'line': 0,
              'section': 'seasonings', 'heard': '两颗', 'amount': '两克', 'quote': '250g低筋粉，2g泡打粉'}

    def verify(**change):
        return checked_units([{**record, **change}], data, recipe, [cue], saved=False)

    saved = verify()
    assert checked_units(saved, data, recipe, [cue]) == saved
    assert verify(section='steps', quote='2克泡打粉')
    for quote in ('2个泡打粉', '12克泡打粉', '2克糖，3克泡打粉', '2克泡打粉混合物', '0.2g泡打粉'):
        with pytest.raises(ValueError):
            verify(quote=quote)
    for text in ('鸡蛋两颗的泡打粉', '两颗的泡打粉另加了', '还有就是这儿有两颗的鸡蛋'):
        cue['text'] = text
        with pytest.raises(ValueError):
            verify()


@pytest.mark.parametrize('line,heard,amount,quote,action,wrong', [
    ('有六颗味精', '六颗', '六克', '加6克味精', '虾皮先拌味精六克', '大蒜六颗味精适量'),
    ('加入一颗白糖提鲜', '一颗', '一克', '白糖（1克）', '放白糖一克', '加一颗冰糖'),
    ('加一颗盐', '一颗', '一克', '加1g鹽', '放盐一克', '加一颗盐焗蛋'),
    ('差不多有割了25个蜂蜜', '25个', '25克', '25g蜂蜜', '拌入蜂蜜25克', '加了25个蜂蜜蛋糕'),
    ('切记必须保持中和', '保持中和', '中火', '保持中火防止炒糊', '中火干炒辣椒', '用糖中和咸味'),
    ('黄骨鱼下锅转中途煎两分钟', '转中途', '中火', '黄骨鱼下锅转中火煎2分钟',
     '黄骨鱼下锅，转中火煎两分钟。', '黄骨鱼下锅转中途煎三分钟'),
])
def test_heat_and_inverted_condiment_corrections_bind_context(line, heard, amount, quote, action, wrong):
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    cues = [{'text': '干炒辣椒'}, {'text': line, 'start': 7.2}, {'text': '防止炒糊'}]
    inputs = {'recipe': {}, 'source': source, 'transcript': cues}
    record = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0, 'section': 'steps',
              'line': 1, 'heard': heard, 'amount': amount, 'quote': quote}
    item = {'steps': [['示范', action, [0, 1, 2]]], 'seasonings': [['味精', amount, [1]]]}

    def verify(**changes):
        return checked_units([{**record, **changes}], inputs, item, cues, saved=False)

    assert checked_units(verify(), inputs, item, cues)[0]['amount'] == amount
    if heard == '六颗':
        verify(section='seasonings')
        with pytest.raises(ValueError):
            verify(quote='加16克味精')
    else:
        with pytest.raises(ValueError):
            verify(section='seasonings')
    with pytest.raises(ValueError):
        verify(quote=amount)
    cues[1]['text'] = wrong
    with pytest.raises(ValueError):
        verify()
    if heard == '保持中和':
        cues[1]['text'] = line
        for indexes in ([0, 1], [1, 2]):
            item['steps'][0][2] = indexes
            with pytest.raises(ValueError):
                verify()


@pytest.mark.parametrize('heard,amount,action,quote', [
    ('2克', '2颗', '切成小粒', '准备大蒜（2颗）切成小粒备用'),
    ('几克', '几颗', '剁碎', '准备大蒜几颗剁碎备用'),
    ('几克', '几颗', '切成小粒', '大蒜（幾顆）'),
])
def test_garlic_count_binds_the_single_prep_line_and_preserves_indefinite_counts(heard, amount, action, quote):
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    text = f'准备大蒜{heard}{action}备用'
    cues = [{'text': text, 'start': 5.2}, {'text': '准备生姜10克切成小粒备用', 'start': 8.4}]
    inputs = {'recipe': {}, 'source': source, 'transcript': cues}
    content = suggestion()
    content['ingredients'] = [['大蒜', amount, [0]]]
    content['steps'] = [['切配', '大蒜切好备用。', [0]]]
    content['seasonings'] = [['大蒜', amount, [0]]]
    record = {**source, 'url': 'https://m.xiachufang.com/recipe/123456789/', 'section': 'ingredients',
              'row': 0, 'line': 0, 'heard': heard, 'amount': amount, 'quote': quote}

    def verify(**changes):
        return checked_units([{**record, **changes}], inputs, content, cues, saved=False)

    saved = verify()
    assert checked_units(saved, inputs, content, cues) == saved
    assert verify(url='https://www.youtube.com/watch?v=abcdefghijk')
    assert reading_review._validate(content, cues, units=saved)['ingredients'][0][1] == amount
    assert reading_review._validate(content, cues)['ingredients'][0][1] == ''
    for bad in ('大蒜2颗', '大蒜（2颗）', '准备大蒜（12颗）切成小粒备用', '准备大蒜2颗剁碎备用',
                '准备大蒜（2克）切成小粒备用', '准备蒜苗2颗切成小粒备用', '准备大蒜（2颗半）切成小粒备用',
                '大蒜（几克）', '准备大蒜（几颗）切片备用', '准备大蒜2颗切成小粒备用，或用蒜末'):
        with pytest.raises(ValueError):
            verify(quote=bad)
    for change in ({'url': 'https://example.com/'}, {'section': 'seasonings'}, {'section': 'steps'},
                   {'line': 1}, {'amount': '3颗'}, {'uploader': '别的厨房'}, {'bvid': 'BV13p411d7oP'}):
        with pytest.raises(ValueError):
            verify(**change)
    for bad in (text.replace('大蒜', '大蒜粉'), text.replace('大蒜', '大蒜和生姜各'),
                text.replace(heard, '1' + heard), text.replace(heard, '0.' + heard), text + '另加蒜'):
        cues[0]['text'] = bad
        with pytest.raises(ValueError):
            verify()
    cues[0]['text'] = text
    cues[0]['start'] += 1
    with pytest.raises(ValueError):
        checked_units(saved, inputs, content, cues)
    for row in (['蒜苗', amount, [0]], ['大蒜', '3颗', [0]], ['大蒜', amount, [0, 1]]):
        content['ingredients'][0] = row
        with pytest.raises(ValueError):
            verify()


def test_peppercorn_count_requires_the_same_spice_and_full_action():
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    cue = {'text': '准备几克青花椒放入碗中备用', 'start': 4.6}
    inputs = {'recipe': {}, 'source': source, 'transcript': [cue]}
    item = {'seasonings': [['青花椒', '几颗', [0]]]}
    record = {**source, 'url': 'https://m.xiachufang.com/recipe/123456789/', 'section': 'seasonings',
              'row': 0, 'line': 0, 'heard': '几克', 'amount': '几颗', 'quote': '准备几颗青花椒放入碗中备用'}

    def verify(**changes):
        return checked_units([{**record, **changes}], inputs, item, [cue], saved=False)

    assert checked_units(verify(), inputs, item, [cue])[0]['amount'] == '几颗'
    for bad in ('青花椒几颗', '准备几颗红花椒放入碗中备用', '准备几颗青花椒放入锅中备用', '准备2颗青花椒放入碗中备用'):
        with pytest.raises(ValueError):
            verify(quote=bad)
    item['seasonings'][0][0] = '花椒油'
    with pytest.raises(ValueError):
        verify()


def test_weighed_ingredients_require_ordered_run_and_separate_reference_for_each_row():
    from bili_recipe_notes.reading_units import checked_units

    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    names = ['豆芽', '葱', '韭黄', '洋葱']
    read_as = ['刀牙', '葱', '煮黄', '洋葱']
    digits = ['100', '50', '50', '50']
    cues = [{'text': d + ' 颗的' + name, 'start': i} for i, (d, name) in enumerate(zip(digits, read_as))]
    inputs = {'recipe': {}, 'source': source, 'transcript': cues}
    item = {'ingredients': [[name, d + '克', [i]] for i, (d, name) in enumerate(zip(digits, names))]}
    quote = '100克豆芽，50克蔥，50克韭黃，50克洋蔥'
    records = [{**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': i, 'section': 'ingredients',
                'line': i, 'heard': d + ' 颗', 'amount': d + '克', 'quote': quote} for i, d in enumerate(digits)]
    saved = checked_units(records, inputs, item, cues, saved=False)
    assert checked_units(saved, inputs, item, cues) == saved
    for bad in ('50克蔥', quote.replace('100克', '1100克'), quote.replace('50克', '50颗'),
                quote.replace('蔥，50克韭黃', '韭黃，50克蔥'), quote.replace('洋蔥', '大蒜')):
        with pytest.raises(ValueError):
            checked_units([{**records[1], 'quote': bad}], inputs, item, cues, saved=False)
    with pytest.raises(ValueError):
        checked_units([{**records[1], 'line': 3}], inputs, item, cues, saved=False)
    item['ingredients'][1][0] = '洋葱'
    with pytest.raises(ValueError):
        checked_units(records, inputs, item, cues, saved=False)
    item['ingredients'][1][0] = '葱'
    cues[0]['text'] = '100 颗的大蒜'
    with pytest.raises(ValueError):
        checked_units([saved[1]], inputs, item, cues)


def _uncertain_reading(monkeypatch, tmp_path):
    folder = write_recipe(tmp_path)
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **options: json.dumps(suggestion()))
    reading_review.suggest_reading(folder, provider='local')
    return folder


@pytest.mark.parametrize('kind', ['recipe', 'technique'])
def test_rechecked_reading_survives_prepared_classification(monkeypatch, tmp_path, launch_without_worker, kind):
    folder = _uncertain_reading(monkeypatch, tmp_path)
    set_ai_review_visibility(folder, 'visible')
    before = load_ai_review(folder)
    reading = reading_review.load_reading(folder)
    prepared = ai_review.prepare_review(folder, answer(kind, 'hidden' if kind == 'technique' else 'visible'),
                                        checked_reading=reading)
    batch = ai_review_runner.start_ai_review_batch(tmp_path, prepared_reviews={folder: prepared}, only_pending=False)
    done = ai_review_runner.run_ai_review_batch(tmp_path, batch['batch_id'], batch['run_token'])
    assert done['completed'] == 1 and done['status'] == 'completed'
    result = load_ai_review(folder)
    assert result['classification'] == kind and result['visibility_override'] == 'visible'
    assert not get_review_state(folder)['hidden']
    assert result['reading_suggestion'] == {**before['reading_suggestion'], 'classification': kind}
    assert reading_review.load_reading(folder) == reading
    assert ai_review.review_recipe(folder, prepared=prepared, only_pending=False) == result
    assert list_review_history(folder)[0]['review'] == before


def test_reading_cannot_be_carried_over_implicitly_or_with_a_different_source(monkeypatch, tmp_path):
    folder = _uncertain_reading(monkeypatch, tmp_path)
    reading = reading_review.load_reading(folder)
    for key in ['title', 'lines', 'questions']:
        with pytest.raises(ValueError, match='整理稿'):
            ai_review.prepare_review(folder, answer(), checked_reading={**reading, key: '其他'})
    with pytest.raises(ValueError, match='缺口'):
        ai_review.prepare_review(folder, answer(), keep_reading_gap=True, checked_reading=reading)
    prepared = ai_review.prepare_review(folder, answer(), checked_reading=reading)
    with pytest.raises(ValueError, match='整理稿'):
        ai_review.review_recipe(folder, prepared={**prepared, 'checked_reading_sha256': None}, only_pending=False)
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer()), only_pending=False)
    assert reading_review.load_reading(folder) is None


def test_changed_caption_invalidates_queued_reclassification(monkeypatch, tmp_path):
    folder = _uncertain_reading(monkeypatch, tmp_path)
    recipe = json.loads((folder / 'recipe.json').read_text())
    recipe['steps'][0]['screenshot_path'] = 'step.jpg'
    (folder / 'recipe.json').write_text(json.dumps(recipe))
    (folder / 'step.jpg').write_bytes(b'frame')
    first = load_ai_review(folder)['reading_suggestion']
    reading_review.revise_reading(folder, suggestion(), generated_at=first['generated_at'],
                                  captions=[{'step': 0, 'line': 0, 'text': '两个鸡蛋，加少许盐，中火炒熟。'}])
    prepared = ai_review.prepare_review(folder, answer(), checked_reading=reading_review.load_reading(folder))
    prior = (folder / 'recipe.ai-review.json').read_bytes()
    history = list_review_history(folder)
    (folder / 'step.jpg').write_bytes(b'other')
    with pytest.raises(ValueError, match='整理稿'):
        ai_review.review_recipe(folder, only_pending=False, prepared=prepared)
    assert (folder / 'recipe.ai-review.json').read_bytes() == prior
    assert list_review_history(folder) == history


def test_reading_batch_resumes_without_replacing_reviews(monkeypatch, tmp_path, launch_without_worker):
    mock_answer(monkeypatch, answer())
    folders = [write_recipe(tmp_path, str(index)) for index in range(4)]
    originals = {path: path.read_bytes() for folder in folders for path in folder.iterdir()}
    for folder in folders:
        ai_review.review_recipe(folder)
    set_ai_review_visibility(folders[0], 'visible')
    previous = load_ai_review(folders[0])
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **options: json.dumps(suggestion()))
    batch = ai_review_runner.start_ai_review_batch(tmp_path, folders=folders, reading=True, workers=3, run_limit=2)
    paused = ai_review_runner.run_ai_review_batch(tmp_path, batch['batch_id'], batch['run_token'])
    assert paused['completed'] == 2 and paused['status'] == 'paused'
    resumed = ai_review_runner.resume_ai_review_batch(tmp_path, batch['batch_id'])
    done = ai_review_runner.run_ai_review_batch(tmp_path, batch['batch_id'], resumed['run_token'])
    assert done['completed'] == 4 and done['status'] == 'completed'
    assert ai_review_runner.start_ai_review_batch(tmp_path, folders=folders, reading=True)['total'] == 0
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert list_review_history(folders[0])[0]['review'] == previous
    current = load_ai_review(folders[0])
    assert current.pop('reading_suggestion')['content'] == suggestion()
    assert current == previous


def test_reading_requires_matching_archive_and_current_transcript(monkeypatch, tmp_path):
    folder = write_recipe(tmp_path)
    alternate = write_recipe(tmp_path, 'archive')
    (folder / 'transcript.json').unlink()
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    for path in (folder, alternate):
        (path / 'sync-meta.json').write_text(json.dumps({'recipe_id': 'same', 'source_identity': path.name}))
    with pytest.raises(ValueError, match='同源'):
        reading_review.suggest_reading(folder, provider='local')
    (alternate / 'sync-meta.json').write_bytes((folder / 'sync-meta.json').read_bytes())
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **options: json.dumps(suggestion()))
    reading_review.suggest_reading(folder, provider='local')
    assert reading_review.load_reading(folder)['title'] == '炒鸡蛋'
    (alternate / 'transcript.json').write_text('[]')
    assert reading_review.load_reading(folder) is None
    assert load_ai_review(folder)['classification'] == 'uncertain'


def test_local_playback_with_archive_transcript_checks_both_sources(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from PIL import Image

    from bili_recipe_notes import playback_stills
    from bili_recipe_notes.file_cache import file_sha256

    folder = write_recipe(tmp_path)
    other = write_recipe(tmp_path, 'archive')
    url = 'https://www.bilibili.com/video/BV13p411d7oQ'
    for path in (folder, other):
        recipe = json.loads((path / 'recipe.json').read_text())
        (path / 'recipe.json').write_text(json.dumps(dict(recipe, source_url=url)))
        (path / 'sync-meta.json').write_text(json.dumps({'recipe_id': 'same', 'source_identity': 'same-source'}))
    (folder / 'transcript.json').unlink()
    (other / 'source.json').write_text(json.dumps({'duration': 22, 'source_url': url}))
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **kw: json.dumps(suggestion()))
    reading_review.suggest_reading(folder, provider='local')
    review = folder / 'recipe.ai-review.json'
    original = file_sha256(review)

    def stream(ctx, path, inputs, positions):
        for t in positions:
            yield Image.new('RGB', (32, 24)), {'time': t, 'pts': int(1000 * t)}

    monkeypatch.setattr(playback_stills, '_playback', stream)

    def capture(path, t):
        return playback_stills.capture(SimpleNamespace(root=tmp_path), path, [{'time': t, 'text': '盐3克'}])

    content = dict(suggestion(), seasonings=[['盐', '3克', [3]]])

    def prepare(evidence):
        return reading_review.prepare_revision(folder, content, review_sha256=original, evidence=evidence)

    local = capture(folder, 2)
    with pytest.raises(ValueError, match='超出'):
        prepare(capture(folder, 22))
    with pytest.raises(ValueError, match='回看'):
        prepare(dict(local, frames=capture(other, 2)['frames']))
    with pytest.raises(ValueError, match='不重复'):
        prepare(dict(local, frames=local['frames'] * 2))
    with pytest.raises(ValueError, match='原片'):
        playback_stills.checked_line(reading_review._inputs(folder), local['frames'][0],
                                     transcript_archive={'recipe': {'source_url': url[:-1] + 'R'}, 'source': {}})
    assert file_sha256(review) == original
    reading_review.save_revision(folder, prepare(local), provider='codex')
    assert reading_review.load_reading(folder)['lines'][3]['text'] == '盐3克'
    assert load_ai_review(folder)['visibility_override'] == 'visible'
    assert not (folder / 'transcript.json').exists()
    (other / 'transcript.json').write_text('[{"text":"changed"}]')
    assert reading_review.load_reading(folder) is None


def test_archive_frame_requires_the_bound_archive_and_matching_timed_image(tmp_path, monkeypatch, launch_without_worker):
    from bili_recipe_notes.file_cache import file_sha256

    folder = write_recipe(tmp_path)
    other = write_recipe(tmp_path, 'archive')
    (folder / 'transcript.json').unlink()
    (other / 'images').mkdir()
    (other / 'source.json').write_text('{"duration":30}')
    image = other / 'images/step_01.jpg'
    image.write_bytes(b'archive')
    for path in (folder, other):
        (path / 'sync-meta.json').write_text(json.dumps({'recipe_id': 'same', 'source_identity': 'same-source'}))
    recipe = json.loads((other / 'recipe.json').read_text())
    step = recipe['steps'][0]
    step.update(screenshot_path='images/step_01.jpg', screenshot_time=2)
    (other / 'recipe.json').write_text(json.dumps(recipe))
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    digest = file_sha256(image)

    def caption(index=0):
        return reading_review.archive_caption(folder, index, sha256=digest, text='加盐3克')

    with pytest.raises(ValueError, match='同源'):
        caption()
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **kw: json.dumps(suggestion()))
    first = reading_review.suggest_reading(folder, provider='local')
    for index in (False, -1, 1):
        with pytest.raises(ValueError):
            caption(index)
    for fields in ({'screenshot_time': None}, {'screenshot_time': -1}, {'screenshot_time': 31},
                   {'screenshot_time': float('inf')}, {'screenshot_path': '../other.jpg'},
                   {'screenshot_path': 'images/../step.jpg'}, {'screenshot_path': 'note.md'}):
        (other / 'recipe.json').write_text(json.dumps({**recipe, 'steps': [{**step, **fields}]}))
        with pytest.raises(ValueError):
            caption()
    (other / 'recipe.json').write_text(json.dumps(recipe))
    frame = caption()
    assert frame == {'archive_step': 0, 'time': 2, 'sha256': digest, 'text': '加盐3克'}
    visual = reading_review.archive_caption(folder, 0, sha256=digest, text='锅中有鸡蛋', observation=True)
    path = folder / 'recipe.ai-review.json'
    previous = path.read_bytes()
    content = {**suggestion(), 'seasonings': [['盐', '3克', [3]]], 'steps': [['加盐', '加盐3克。', [0, 3, 4]]]}

    def prepare(*frames):
        evidence = {'fingerprint': get_review_state(folder)['content_fingerprint'], 'frames': list(frames)}
        return reading_review.prepare_revision(folder, content, review_sha256=file_sha256(path), evidence=evidence)

    for bad in (frame, {**visual, 'time': 4}, {**visual, 'archive_step': False}, {**visual, 'other': 'archive'}):
        with pytest.raises(ValueError):
            prepare(frame, bad)
    with pytest.raises(ValueError, match='画面观察'):
        prepare(visual, frame)
    revision = prepare(frame, visual)
    archive_transcript = other / 'transcript.json'
    original_transcript = archive_transcript.read_bytes()
    archive_transcript.write_text('[{"start":0,"text":"换了字幕"}]')
    for operation in (caption, lambda: prepare(frame, visual),
                      lambda: reading_review.save_revision(folder, revision, provider='codex')):
        with pytest.raises(ValueError, match='同源存档字幕'):
            operation()
    archive_transcript.write_bytes(original_transcript)
    with pytest.raises(ValueError, match='同源'):
        reading_review.save_revision(folder, {**revision, 'sibling': ''}, provider='codex')
    image.write_bytes(b'changed')
    with pytest.raises(ValueError, match='失效'):
        reading_review.save_revision(folder, revision, provider='codex')
    image.unlink()
    image.symlink_to(folder / 'note.md')
    with pytest.raises(ValueError, match='符号链接'):
        caption()
    image.unlink()
    image.write_bytes(b'archive')
    assert path.read_bytes() == previous
    batch = ai_review_runner.start_ai_review_batch(tmp_path, only_pending=False, reading=True,
                                                   reading_revisions={folder: revision})
    done = ai_review_runner.run_ai_review_batch(tmp_path, batch['batch_id'], batch['run_token'])
    assert done['completed'] == 1 and done['status'] == 'completed'
    assert list_review_history(folder)[0]['review'] == first
    assert load_ai_review(folder)['visibility_override'] == 'visible'
    assert reading_review.load_reading(folder)['lines'][-1]['observation']
    assert get_review_state(folder)['needs_confirmation'] and not (folder / 'transcript.json').exists()
    for field, bad in [('screenshot_time', 3), ('action', '另一个做法')]:
        (other / 'recipe.json').write_text(json.dumps({**recipe, 'steps': [{**step, field: bad}]}))
        assert reading_review.load_reading(folder) is None
    (other / 'recipe.json').write_text(json.dumps(recipe))
    (other / 'sync-meta.json').write_text(json.dumps({'recipe_id': 'same', 'source_identity': 'different'}))
    assert reading_review.load_reading(folder) is None


def test_archive_frame_never_moves_illustration_on_a_step_without_asr():
    images = [{'screenshot_time': time, 'screenshot_path': f'{time}.jpg'} for time in (2, 8)]
    reading = {**suggestion(), 'ingredients': [], 'seasonings': [], 'steps': [['下锅', '加盐', [0, 1]]],
               'lines': [{'text': '加盐', 'start': 8, 'end': 8, 'original_step': 1},
                         {'text': '准备好盐', 'start': 2, 'end': 2, 'archive_step': 0}]}
    step = reading_review._reading_document({'steps': images}, reading, [])['steps'][0]
    assert step['start_time'] == step['end_time'] == 8
    assert step['original_step_index'] == 1 and '同源存档画面字幕' in step['evidence']


def test_retained_timing_does_not_move_another_steps_original_caption():
    reading = {**suggestion(), 'ingredients': [], 'seasonings': [],
               'steps': [['下锅', '加盐', [0, 1]], ['翻炒', '翻炒', [1, 2]]],
               'lines': [{'text': '加盐', 'start': 1, 'end': 1.5},
                         {'text': '搅动', 'start': 2, 'end': 2, 'image': 'a' * 64,
                          'observation': True, 'timing_step': 0},
                         {'text': '翻炒', 'start': 8, 'end': 8, 'original_step': 0}]}
    recipe = {'steps': [{'screenshot_time': 8, 'screenshot_path': 'photo.jpg'}]}
    first, second = reading_review._reading_document(recipe, reading, [])['steps']
    assert (first['start_time'], first['end_time']) == (1, 2)
    assert (second['start_time'], second['end_time']) == (8, 8)
    assert second['original_step_index'] == 0 and 'caption_frames' not in second
    assert '画面观察：搅动' in second['evidence']


def test_reject_unsupported_parameters_and_bad_source_rows():
    data = suggestion()
    data['steps'][0][1] = '大火炒10分钟'
    with pytest.raises(ValueError, match='参数'):
        reading_review._validate(data, [{'text': '中火炒熟'}])
    with pytest.raises(ValueError, match='参数'):
        reading_review._validate(data, [{'text': '大火炒10秒'}])
    assert reading_review._validate(data, [{'text': '大火炒10分鐘'}])['steps'] == data['steps']
    data['steps'][0][2] = [-1]
    with pytest.raises(ValueError, match='字幕引用'):
        reading_review._validate(data, [{'text': '中火炒熟'}])


def test_separate_temperature_and_duration_in_evidence():
    data = suggestion()
    data['steps'] = [['烤制', '上火180、下火160，烤12分钟。', [0, 1]]]
    lines = [{'text': '上火180 下火160'}, {'text': '12 分钟'}]
    assert reading_review._validate(data, lines)['steps'] == data['steps']
    data['steps'][0][1] = '烤16012分钟'
    with pytest.raises(ValueError, match='参数'):
        reading_review._validate(data, lines)
    data['steps'] = [['分剂', '每份约24至25克。', [0]]]
    assert reading_review._validate(data, [{'text': '24 25克左右'}])['steps'] == data['steps']


def test_ratio_and_weight_in_adjacent_cues_do_not_create_a_larger_quantity():
    lines = [{'text': '十勺，百分之一'}, {'text': '三十克吗'}, {'text': '对'}]
    data = {**suggestion(), 'ingredients': [], 'seasonings': [['盐', '三十克', [0, 1, 2]]],
            'steps': [['称盐', '十勺约三十克。', [0, 1, 2]]]}
    assert reading_review._validate(data, lines) == data
    for wrong in ('一三十克', '十克'):
        data['seasonings'][0][1] = wrong
        assert reading_review._validate(data, lines)['seasonings'][0][1] == ''
        with pytest.raises(ValueError, match='参数'):
            reading_review._validate({**data, 'steps': [['称盐', wrong, [0, 1, 2]]]}, lines)
    assert reading_review.parameters_supported('二十三克', '二十 三 克')
    assert not reading_review.parameters_supported('三克', '二十 三 克')


@pytest.mark.parametrize('amount,text,expected', [
    ('5克', '加15克', ''), ('5克', '加0.5克', ''), ('2勺', '加1/2勺', ''),
    ('一克', '十一克', ''), ('5克', '盐5 克，糖15克', '5克'),
    ('少许', '食用鹽少許', '少许'), ('适量', '加適量清水', '适量'),
    ('两个', '兩個', '两个'), ('两勺', '兩個', ''),
])
def test_quantity_matches_complete_values_without_converting_units(amount, text, expected):
    data = {**suggestion(), 'ingredients': [], 'seasonings': [['盐', amount, [0]]]}
    checked = reading_review._validate(data, [{'text': text + '，中火炒熟'}])
    assert checked['seasonings'][0][1] == expected
    assert bool(checked['questions']) == (not expected)


def test_observation_can_only_clarify_written_steps():
    lines = [{'text': '加盐炒熟'}, {'text': '锅中有盐，小火炒15秒', 'observation': True}]
    data = {**suggestion(), 'ingredients': [], 'seasonings': [], 'steps': [['炒制', '加盐炒熟。', [0, 1]]]}
    assert reading_review._validate(data, lines) == data
    with pytest.raises(ValueError, match='画面观察'):
        reading_review._validate({**data, 'steps': [['炒制', '加盐炒熟。', [1]]]}, lines)
    with pytest.raises(ValueError, match='画面观察'):
        reading_review._validate({**data, 'seasonings': [['盐', '', [0, 1]]]}, lines)
    for action in ('小火炒熟', '炒15秒'):
        with pytest.raises(ValueError, match='参数'):
            reading_review._validate({**data, 'steps': [['炒制', action, [0, 1]]]}, lines)


def test_frame_subtitles_refine_suggestion_only(monkeypatch, tmp_path):
    folder = write_recipe(tmp_path)
    recipe = json.loads((folder / 'recipe.json').read_text())
    recipe['steps'][0]['screenshot_path'] = 'step.jpg'
    (folder / 'recipe.json').write_text(json.dumps(recipe))
    (folder / 'step.jpg').write_bytes(b'original-frame')
    mock_answer(monkeypatch, answer())
    ai_review.review_recipe(folder)
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **options: json.dumps(suggestion()))
    first = reading_review.suggest_reading(folder, provider='local')
    caption = {'step': 0, 'line': 0, 'text': '两个鸡蛋，加少许盐，中火炒熟。'}
    reading_review.revise_reading(folder, suggestion(), generated_at=first['reading_suggestion']['generated_at'],
                                  captions=[caption])
    result = reading_review.reading_document(folder, recipe, get_review_state(folder))
    assert result['steps'][0]['original_step_index'] == 0
    assert result['steps'][0]['evidence'] == '画面字幕：' + caption['text']
    assert list_review_history(folder)[0]['review'] == first
    (folder / 'step.jpg').write_bytes(b'changed-frame')
    assert reading_review.load_reading(folder) is None
    assert load_ai_review(folder)['status'] == 'completed'


def test_original_step_captions_bind_time_and_pixels_without_rewriting_the_transcript(
        monkeypatch, tmp_path, launch_without_worker):
    from bili_recipe_notes.file_cache import file_sha256

    folder = _uncertain_reading(monkeypatch, tmp_path)
    recipe_path = folder / 'recipe.json'
    recipe = json.loads(recipe_path.read_text())
    recipe['steps'][0].update(screenshot_path='step.jpg', screenshot_time=4.5)
    recipe_path.write_text(json.dumps(recipe))
    image = folder / 'step.jpg'
    image.write_bytes(b'checked')
    raw = {path: path.read_bytes() for path in folder.iterdir() if path.is_file()
           and path.name != 'recipe.ai-review.json'}
    before = load_ai_review(folder)
    digest = file_sha256(folder / 'recipe.ai-review.json')
    caption = reading_review.original_caption(folder, 0, sha256=file_sha256(image), text='盐少许，炒15秒')
    content = suggestion()
    content['steps'] = [['炒制', '加少许盐，中火炒15秒。', [0, 3]]]

    def prepare(*frames):
        evidence = {'frames': list(frames), 'fingerprint': get_review_state(folder)['content_fingerprint']}
        return reading_review.prepare_revision(folder, content, review_sha256=digest, evidence=evidence)

    for bad in (dict(caption, original_step=True), dict(caption, time=None),
                dict(caption, sha256='a' * 64), dict(caption, time=3), dict(caption, pts=1)):
        with pytest.raises(ValueError, match='截图'):
            prepare(bad)
    with pytest.raises(ValueError, match='截图'):
        prepare(caption, caption)
    revision = prepare(caption)
    image.write_bytes(b'changed')
    with pytest.raises(ValueError, match='截图'):
        reading_review.save_revision(folder, revision, provider='codex')
    assert load_ai_review(folder) == before
    image.write_bytes(raw[image])
    batch = ai_review_runner.start_ai_review_batch(tmp_path, only_pending=False, reading=True,
                                                 reading_revisions={folder: revision})
    done = ai_review_runner.run_ai_review_batch(tmp_path, batch['batch_id'], batch['run_token'])
    assert done['completed'] == 1
    reading = reading_review.load_reading(folder)
    assert reading['lines'][:3] == json.loads(raw[folder / 'transcript.json'])
    assert reading['lines'][3]['start'] == 4.5 and reading['lines'][3]['original_step'] == 0
    step = reading_review.reading_document(folder, recipe, get_review_state(folder))['steps'][0]
    assert step['start_time'] == 0 and step['end_time'] is None
    assert step['evidence'].endswith('画面字幕：盐少许，炒15秒')
    assert list_review_history(folder)[0]['review'] == before
    assert all(path.read_bytes() == original for path, original in raw.items())
    assert get_review_state(folder)['needs_confirmation']
    recipe['steps'][0]['screenshot_time'] = 3
    recipe_path.write_text(json.dumps(recipe))
    assert not reading_review.load_reading(folder)
    assert get_review_state(folder)['ai_valid']


def test_original_cover_caption_is_rechecked_on_save_and_never_moves_step(
        monkeypatch, tmp_path, launch_without_worker):
    from PIL import Image
    from bili_recipe_notes.file_cache import file_sha256

    folder = _uncertain_reading(monkeypatch, tmp_path)
    set_ai_review_visibility(folder, 'visible')
    path = folder / 'recipe.json'
    recipe = json.loads(path.read_text())
    (folder / 'images').mkdir()
    image = folder / 'images/cover.jpg'
    Image.new('RGB', (40, 40), 'green').save(image)
    recipe.update(cover_image_status='auto_finished_dish', cover_image_path='images/cover.jpg', cover_image_time=15)
    path.write_text(json.dumps(recipe))
    original = image.read_bytes()
    before = load_ai_review(folder)
    raw = {p: p.read_bytes() for p in folder.rglob('*') if p.is_file() and p.name != 'recipe.ai-review.json'}
    digest = file_sha256(folder / 'recipe.ai-review.json')
    frame = reading_review.original_cover_caption(folder, sha256=file_sha256(image), text='中火炒30秒')
    assert frame == {'original_cover': True, 'sha256': file_sha256(image), 'time': 15, 'text': '中火炒30秒'}
    content = {**suggestion(), 'steps': [['下锅', '中火炒30秒。', [0, 3]]]}

    def prepare(*frames):
        evidence = {'frames': list(frames), 'fingerprint': get_review_state(folder)['content_fingerprint']}
        return reading_review.prepare_revision(folder, content, review_sha256=digest, evidence=evidence)

    for bad in (dict(original_cover=1), dict(time=True), dict(time=16), dict(sha256='b' * 64),
                dict(observation=True), dict(pts=1), dict(original_step=0)):
        with pytest.raises(ValueError, match='封面截图'):
            prepare({**frame, **bad})
    with pytest.raises(ValueError, match='封面截图'):
        prepare(frame, frame)
    revision = prepare(frame)
    image.write_bytes(b'changed')
    with pytest.raises(ValueError, match='封面截图'):
        reading_review.save_revision(folder, revision, provider='codex')
    image.write_bytes(original)
    assert load_ai_review(folder) == before
    batch = ai_review_runner.start_ai_review_batch(tmp_path, only_pending=False, reading=True,
                                                   reading_revisions={folder: revision})
    done = ai_review_runner.run_ai_review_batch(tmp_path, batch['batch_id'], batch['run_token'])
    assert done['completed'] == 1
    assert list_review_history(folder)[0]['review'] == before
    assert all(p.read_bytes() == b for p, b in raw.items())
    state = get_review_state(folder)
    assert state['needs_confirmation'] and not state['manual_completed']
    assert state['ai_review']['visibility_override'] == 'visible'
    step = reading_review.reading_document(folder, recipe, state)['steps'][0]
    assert step['evidence'].endswith('原视频封面字幕：中火炒30秒')
    assert step['start_time'] == 0 and step['end_time'] is None
    path.write_text(json.dumps({**recipe, 'cover_image_time': 12}))
    assert not reading_review.load_reading(folder)
    assert get_review_state(folder)['ai_valid']
    path.write_bytes(raw[path])
    assert reading_review.load_reading(folder)['steps'] == content['steps']


def test_cover_caption_requires_original_in_scope_video_still(tmp_path):
    from bili_recipe_notes.file_cache import file_sha256

    folder = write_recipe(tmp_path)
    path = folder / 'recipe.json'
    recipe = json.loads(path.read_text())
    recipe.update(cover_image_status='auto_finished_dish', cover_image_path='images/cover.jpg', cover_image_time=4)
    (folder / 'source.json').write_text('{"duration":15}')
    image = folder / 'images/cover.jpg'
    image.parent.mkdir()
    image.write_bytes(b'frame')
    digest = file_sha256(image)

    def caption(**fields):
        path.write_text(json.dumps({**recipe, **fields}))
        return reading_review.original_cover_caption(folder, sha256=digest, text='加盐')

    for bad in (None, -1, 15, float('nan'), True, '1'):
        with pytest.raises(ValueError):
            caption(cover_image_time=bad)
    for bad in (dict(cover_image_status='uploaded'), dict(cover_source_kind='ai_generated'),
                dict(source_url='pdf:book'), dict(cover_image_path='images/step.jpg'),
                dict(dish_id='dish'), dict(source_time_ranges=[{'start': 2, 'end': 4}])):
        with pytest.raises(ValueError):
            caption(**bad)
    assert caption(source_time_ranges=[{'start': 4, 'end': 6}])['time'] == 4
    other = folder / 'other.jpg'
    image.rename(other)
    image.symlink_to(other)
    with pytest.raises(ValueError):
        caption()
    image.unlink()
    image.parent.rmdir()
    image.parent.symlink_to(tmp_path)
    (tmp_path / 'cover.jpg').write_bytes(other.read_bytes())
    with pytest.raises(ValueError):
        caption()


def test_original_caption_never_guesses_times_for_dish_segments(tmp_path):
    from bili_recipe_notes.file_cache import file_sha256

    folder = write_recipe(tmp_path)
    recipe_path = folder / 'recipe.json'
    recipe = json.loads(recipe_path.read_text())
    recipe.update(dish_id='dish-a', source_time_ranges=[{'start': 3, 'end': 8}])
    image = folder / 'step.jpg'
    image.write_bytes(b'image')
    for when in (None, 2.5, 8, True, '3', -1, 3):
        recipe['steps'][0].update(screenshot_path=image.name, screenshot_time=when)
        recipe_path.write_text(json.dumps(recipe))
        if when == 3:
            assert reading_review.original_caption(folder, 0, sha256=file_sha256(image), text='用盐')['time'] == 3
        else:
            with pytest.raises(ValueError, match='范围'):
                reading_review.original_caption(folder, 0, sha256=file_sha256(image), text='用盐')


def test_checked_screenshot_swap_is_atomic_and_never_drops_an_existing_image(tmp_path, monkeypatch):
    from bili_recipe_notes.file_cache import file_sha256

    folder = write_recipe(tmp_path)
    recipe_path = folder / 'recipe.json'
    recipe = json.loads(recipe_path.read_text())
    recipe['steps'].append({'title': '加盐', 'action': '加少许盐'})
    for i, when in enumerate([1.5, 2.5]):
        path = folder / f'{i}.jpg'
        path.write_bytes(bytes([i]))
        recipe['steps'][i].update(screenshot_path=path.name, screenshot_time=when)
    recipe_path.write_text(json.dumps(recipe))
    (folder / 'transcript.json').write_text(json.dumps([
        {'text': '准备鸡蛋', 'start': 0, 'end': 1},
        {'text': '下锅炒鸡蛋', 'start': 1, 'end': 2},
        {'text': '准备时加少许盐', 'start': 2, 'end': 3},
        {'text': '炒熟出锅', 'start': 3, 'end': 4},
    ]))
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    rows = {**suggestion(), 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [['盐', '少许', [2]]],
            'steps': [['准备', '鸡蛋加盐', [0, 2]], ['炒制', '下锅炒熟', [1, 3]]]}
    sha = file_sha256(folder / 'recipe.ai-review.json')
    first, second = [file_sha256(folder / f'{i}.jpg') for i in range(2)]
    with pytest.raises(ValueError, match='覆盖'):
        reading_review.prepare_revision(folder, rows, review_sha256=sha, checked_placements={1: (0, first)})
    revision = reading_review.prepare_revision(folder, rows, review_sha256=sha,
                                                checked_placements={1: (0, first), 0: (1, second)})
    reading_review.save_revision(folder, revision, provider='codex')

    def placement():
        view = reading_review.reading_document(folder, recipe, get_review_state(folder))
        return [(s['original_step_index'], s['screenshot_path']) for s in view['steps']]

    assert placement() == [(1, '1.jpg'), (0, '0.jpg')]
    (folder / '1.jpg').write_bytes(b'changed')
    assert placement() == [(0, '0.jpg'), (1, '1.jpg')]
