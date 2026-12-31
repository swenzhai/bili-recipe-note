"""Only reviewer-read, timestamped player captions can justify a revised phrase."""
import json
from copy import deepcopy

import pytest

from bili_recipe_notes import ai_corrections, ai_review, reading_review, reading_units, review_policy
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.storage import atomic_write_json
from test_ai_review import answer, write_recipe
from test_reading_review import suggestion


SOURCE = {'bvid': 'BV1abcdefghJ', 'uploader': '示范厨房'}
URL = 'https://www.bilibili.com/video/' + SOURCE['bvid']
RAW = '锅中加入15年一颗'
SALT = {'line': 3, 'heard': RAW, 'quote': '锅中加入食用盐1克', 'phrase': '食用盐1克',
        'section': 'seasonings', 'row': 1, 'offset': 0, **SOURCE, 'url': URL + '?t=201'}


def test_recipe_stage_and_original_cue_survive_recheck(tmp_path):
    folder = write_recipe(tmp_path)
    recipe = json.loads((folder / 'recipe.json').read_text())
    recipe.update(source_url=URL, steps=[{'action': RAW}])
    transcript = json.loads((folder / 'transcript.json').read_text())
    transcript.append({'start': 200, 'end': 202, 'text': RAW})
    atomic_write_json(folder / 'source.json', {**SOURCE, 'source_url': URL, 'duration': 250}, backup=False)
    atomic_write_json(folder / 'recipe.json', recipe, backup=False)
    atomic_write_json(folder / 'transcript.json', transcript, backup=False)
    before = {f: f.read_bytes() for f in folder.iterdir() if f.is_file()}
    report = answer()
    report['item_checks'][2].update(verdict='needs_review', reason='调汁用量不明')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, report))
    dish = {**suggestion(), 'seasonings': [['盐（腌制）', '少许', [0]], ['食用盐（烧汁）', '1克', [3]]],
            'steps': [['腌制', '加少许盐。', [0]], ['烧汁', '锅中加入食用盐1克。', [3]]]}
    step = {**SALT, 'section': 'steps', 'phrase': SALT['quote']}

    def sha():
        return file_sha256(folder / review_policy.AI_REVIEW_FILE_NAME)

    def prepare(content=dish, entries=None):
        return reading_review.prepare_revision(folder, content, review_sha256=sha(),
                                               checked_units=entries or [SALT, step])

    for change in ({'line': 0}, {'row': 0}, {'offset': 1}, {'offset': False}, {'heard': '15年一颗'},
                   {'quote': '锅中加入食用盐1克半'}, {'quote': '加入食用盐11克'}, {'phrase': '1克'},
                   {'url': URL + '?t=202'}, {'url': URL + '?p=2&t=201'}, {'url': URL + '?t=200#x'},
                   {'uploader': '别人'}, {'url': 'https://www.youtube.com/watch?v=abcdefghijk'}):
        with pytest.raises(ValueError):
            prepare(entries=[{**SALT, **change}, step])
    for section, field, value in [('seasonings', 0, '白糖'), ('steps', 1, '加食用盐2克。'),
                                  ('steps', 1, '锅中加入食用盐1克，煮15年。')]:
        invalid = deepcopy(dish)
        invalid[section][1][field] = value
        with pytest.raises(ValueError):
            prepare(invalid)
    revision = prepare()
    changed = deepcopy(revision)
    changed['checked_units'][0]['url'] = URL + '?t=200'
    with pytest.raises(ValueError):
        reading_review.save_revision(folder, changed, provider='codex')
    reading_review.save_revision(folder, revision, provider='codex')
    item = {'targets': ['steps:1', 'seasonings:1'], 'reason': '烧汁阶段见原片的盐量，腌制另计。'}
    fix = ai_corrections.prepare_corrections(folder, review_sha256=sha(), items={'steps:0': item})
    ai_corrections.save_corrections(folder, fix, provider='codex')
    state = review_policy.get_review_state(folder)
    assert not state['needs_confirmation'] and not state['manual_completed']
    assert state['ai_review']['item_checks'][2]['verdict'] == 'needs_review'
    entry = state['ai_corrections']['steps:0']
    assert entry['sources'] == [SALT['url']]
    assert entry['evidence'] == [{'kind': 'transcript', 'text': RAW, 'start': 200, 'line': 3},
                                 {'kind': 'playback', 'text': SALT['quote'], 'start': 201, 'line': 3}]
    doc = reading_review.reading_document(folder, recipe, state)
    assert '回看字幕' not in doc['seasonings'][0]['evidence']
    assert '原片回看字幕（201秒）' in doc['seasonings'][1]['evidence']
    assert all(f.read_bytes() == data for f, data in before.items())
    assert review_policy.list_review_history(folder)[0]['review']['reading_suggestion']['checked_units']


def test_time_shift_requires_consecutive_distinct_caption_evidence():
    raw = ['锅中加入生姜1颗', '加入香醋1颗', '加入味精1颗']
    printed = ['锅中加入生抽酱油3克从锅边淋入', '加入香醋1克', '加入味精1克']
    cues = [{'start': 105 + i * 3, 'end': 107 + i * 3, 'text': text} for i, text in enumerate(raw)]
    inputs = {'source': {**SOURCE, 'source_url': URL, 'duration': 160},
              'transcript': cues, 'recipe': {'source_url': URL}}
    dish = {'steps': [['调味', '，'.join(printed), [0, 1, 2]]]}
    entries = [{**SOURCE, 'line': i, 'row': 0, 'section': 'steps', 'offset': 4, 'heard': raw[i],
                'quote': quote, 'phrase': quote, 'url': URL + f'?t={109 + 3 * i}'} for i, quote in enumerate(printed)]

    def check(rows, *, saved=False):
        return reading_units.checked_units(rows, inputs, dish, cues, saved=saved)

    saved = check(entries)
    assert check(saved, saved=True) == saved
    for invalid in ([entries[0]], entries[::2], [entries[0], entries[0]], [{**entries[0], 'offset': 5}, *entries[1:]],
                    [{**entries[0], 'url': URL + '?t=112'}, *entries[1:]], [{**entries[0], 'offset': 0}, *entries[1:]]):
        with pytest.raises(ValueError):
            check(invalid)
    inputs['recipe']['source_time_ranges'] = [{'start': 90, 'end': 114}]
    with pytest.raises(ValueError):
        check(entries)
    del inputs['recipe']['source_time_ranges']
    cues[0]['text'] = '锅中加入生抽酱油4克'
    with pytest.raises(ValueError):
        check([{**entries[0], 'heard': cues[0]['text']}, *entries[1:]])
    cues[0]['text'] = '油温5成热后加花椒'
    dish['steps'][0][1] = '油温6成热后加花椒'
    with pytest.raises(ValueError):
        check([{**entries[0], 'heard': cues[0]['text'], 'phrase': dish['steps'][0][1],
                'quote': dish['steps'][0][1], 'offset': 0, 'url': URL + '?t=106'}])


def test_caption_keeps_measure_and_named_ingredient_together():
    raw = '翻炒均勻之後再加入少許的牛油'
    cues = [{'start': 198, 'end': 202, 'text': raw}]
    inputs = {'source': {**SOURCE, 'source_url': URL, 'duration': 240},
              'transcript': cues, 'recipe': {'source_url': URL}}
    entry = {**SALT, 'heard': raw, 'line': 0, 'row': 0, 'quote': '翻炒均匀之后再加入少许的明油',
             'phrase': '少许的明油'}

    def prepare(name, value):
        content = {'seasonings': [[name, value, [0]]]}
        return reading_units.checked_units([entry], inputs, content, cues, saved=False)

    assert prepare('明油（出锅）', '少许')[0]['phrase'] == '少许的明油'
    for name, value in [('牛油', '少许'), ('明油', '1勺'), ('明油', ''), ('明油', '少')]:
        with pytest.raises(ValueError):
            prepare(name, value)


def test_spoken_addition_needs_both_the_original_ingredient_and_entire_caption():
    raw = '糖在加时刻'
    cues = [{'start': 15.6, 'end': 16.6, 'text': raw}]
    inputs = {'source': {**SOURCE, 'source_url': URL, 'duration': 200}, 'transcript': cues,
              'recipe': {'source_url': URL, 'seasonings': [{'name': '糖'}]}}
    entry = {**SOURCE, 'section': 'steps', 'row': 0, 'line': 0, 'offset': 0, 'heard': raw,
             'phrase': '糖再加十克', 'quote': '糖再加十克', 'url': URL + '?t=16'}

    def check(**change):
        unit = {**entry, **change}
        content = {'steps': [['调味', '师傅建议' + unit['phrase'], [0]]]}
        return reading_units.checked_units([unit], inputs, content, cues, saved=False)

    assert check()
    for wrong in ('糖再加二十克', '盐再加十克', '糖再加十勺', '再加十克'):
        with pytest.raises(ValueError):
            check(quote=wrong, phrase=wrong)
    for change in ({'url': URL + '?t=17'}, {'quote': '糖再加十克左右'}, {'phrase': '再加十克'}):
        with pytest.raises(ValueError):
            check(**change)
    inputs['recipe']['seasonings'][0]['name'] = '糖浆'
    with pytest.raises(ValueError):
        check()


def test_combined_caption_after_speech_requires_both_lines_and_a_gap():
    cues = [{'start': 20, 'end': 23, 'text': '一盛若二两酒'},
            {'start': 23, 'end': 26, 'text': '越好的酒颜出的味道越是好'},
            {'start': 30, 'end': 32, 'text': '接下来'}]
    inputs = {'source': {**SOURCE, 'source_url': URL, 'duration': 200},
              'transcript': cues, 'recipe': {'source_url': URL, 'ingredients': [{'name': '猪肉'}]}}
    entry = {**SOURCE, 'section': 'steps', 'row': 0, 'line': 0, 'offset': 0, 'heard': cues[0]['text'],
             'following': [cues[1]['text']], 'phrase': '十斤肉二两酒', 'url': URL + '?t=28',
             'quote': '十斤肉二两酒越是好的酒腌出来的味道越好'}
    dish = {'steps': [['腌制', '片中说十斤肉二两酒。', [0, 1]]]}

    def check(**change):
        return reading_units.checked_units([{**entry, **change}], inputs, dish, cues, saved=False)

    result = check()
    assert reading_units.checked_units(result, inputs, dish, cues, saved=True) == result
    for bad in ({'url': URL + '?t=29'}, {'quote': '十斤肉二两酒'}, {'offset': 2},
                {'quote': '味道越好十斤肉二两酒'}, {'phrase': '十斤肉'}):
        with pytest.raises(ValueError):
            check(**bad)
    for other in ('一盛若三两酒', '二十斤肉二两酒', '一盛若二两糖', '二两'):
        cues[0]['text'] = other
        with pytest.raises(ValueError):
            check(heard=other)
    cues[0]['text'] = entry['heard']
    inputs['recipe']['ingredients'][0]['name'] = '鱼片'
    with pytest.raises(ValueError):
        check()
    inputs['recipe']['ingredients'][0]['name'] = '猪肉'
    cues[2]['start'] = 28
    with pytest.raises(ValueError):
        check()
    cues.pop()
    with pytest.raises(ValueError):
        check()


def test_adjacent_measurement_can_verify_only_the_matching_original_item(tmp_path):
    folder = write_recipe(tmp_path)
    recipe = json.loads((folder / 'recipe.json').read_text())
    recipe.update(source_url=URL, seasonings=[{'name': '白糖', 'amount': '50克'}])
    cues = json.loads((folder / 'transcript.json').read_text())
    cues.extend([{'start': 138, 'end': 140, 'text': '白糖'},
                 {'start': 140, 'end': 141, 'text': '5克'},
                 {'start': 141, 'end': 143, 'text': '玉米淀粉50克'}])
    atomic_write_json(folder / 'source.json', {**SOURCE, 'source_url': URL, 'duration': 150}, backup=False)
    atomic_write_json(folder / 'recipe.json', recipe, backup=False)
    atomic_write_json(folder / 'transcript.json', cues, backup=False)
    before = {f: f.read_bytes() for f in folder.iterdir() if f.is_file()}
    report = answer()
    for row in report['item_checks']:
        row.update(verdict='needs_review', reason='需核对画面')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, report))

    def sha():
        return file_sha256(folder / review_policy.AI_REVIEW_FILE_NAME)

    entry = {**SOURCE, 'line': 3, 'section': 'seasonings', 'row': 0, 'offset': 1,
             'heard': '白糖', 'quote': '白糖', 'following': ['5克'], 'phrase': '白糖50克',
             'url': URL + '?t=139', 'next_frame': {'url': URL + '?t=141', 'quote': '50克'}}
    dish = {**suggestion(), 'seasonings': [['白糖（调馅）', '50克', [3, 4]]],
            'steps': [['调馅', '加白糖50克。', [3, 4]]]}

    def prepare(record=entry, content=dish):
        return reading_review.prepare_revision(folder, content, review_sha256=sha(),
                                               checked_units=[record, {**record, 'section': 'steps'}])

    for diff in ({'following': ['50克']}, {'following': []}, {'following': ['5克', '玉米淀粉50克']},
                 {'quote': '玉米淀粉'}, {'url': URL + '?t=141'}, {'offset': 0},
                 {'next_frame': {'url': URL + '?t=142', 'quote': '50克'}},
                 {'next_frame': {'url': URL + '?t=141', 'quote': '50克糖粉'}},
                 {'next_frame': {'url': URL + '?t=141', 'quote': '150克'}},
                 {'next_frame': {'url': URL.replace('abc', 'xyz') + '?t=141', 'quote': '50克'}}):
        with pytest.raises(ValueError):
            prepare({**entry, **diff})
    for row in (['调馅', '先加白糖50克，再加5克。', [3, 4]], ['调馅', '加白糖50克。', [3]]):
        with pytest.raises(ValueError):
            prepare(content={**dish, 'steps': [row]})
    revision = prepare()
    reading_review.save_revision(folder, revision, provider='codex')
    plan = {'targets': ['seasonings:0', 'steps:0'], 'reason': '白糖和用量连续两张字卡，对应同一批馅。', 'verify': True}
    for key in ('ingredients:0', 'steps:0'):
        with pytest.raises(ValueError, match='原稿原样核实'):
            ai_corrections.prepare_corrections(folder, review_sha256=sha(), items={key: plan})
    check = ai_corrections.prepare_corrections(folder, review_sha256=sha(), items={'seasonings:0': plan})
    ai_corrections.save_corrections(folder, check, provider='codex')
    state = review_policy.get_review_state(folder)
    assert state['needs_confirmation'] and not state['manual_completed'] and not state['ai_corrections']
    result = state['ai_verifications']['seasonings:0']
    assert [(x['text'], x['start']) for x in result['evidence']] == [
        ('白糖', 138), ('5克', 140), ('白糖', 139), ('50克', 141)]
    assert result['sources'] == [entry['url'], entry['next_frame']['url']]
    doc = reading_review.reading_document(folder, recipe, state)
    assert all(url in doc['seasonings'][0]['evidence'] for url in result['sources'])
    assert all(f.read_bytes() == data for f, data in before.items())
    damaged = deepcopy(state)
    damaged['ai_review']['reading_suggestion']['checked_units'][0]['next_frame']['url'] = URL + '?t=142'
    assert ai_corrections.active_corrections(folder, damaged) == ({}, {})


def test_second_cut_ingredient_needs_both_captions_and_its_cited_preparation():
    cues = [{'start': 2, 'end': 4, 'text': '这个姜片是用来焯水的'},
            {'start': 30, 'end': 32, 'text': '大葱'},
            {'start': 32, 'end': 34, 'text': '蒜片'}]
    recipe = {'source_url': URL, 'ingredients': [{'name': '大葱'}, {'name': '姜'}]}
    inputs = {'source': {**SOURCE, 'source_url': URL, 'duration': 100},
              'transcript': cues, 'recipe': recipe}
    row = ['姜片（煮鱼）', '', [0, 1, 2]]
    card = {'url': URL + '?t=33', 'quote': '姜片'}
    entry = {**SOURCE, 'line': 1, 'row': 0, 'section': 'ingredients', 'offset': 0, 'heard': '大葱',
             'quote': '然后是这个大葱', 'url': URL + '?t=31', 'following': ['蒜片'],
             'phrase': '姜片', 'next_frame': card}

    def check(item=row, saved=None, **changes):
        dish = {changes.get('section', 'ingredients'): [item]}
        return reading_units.checked_units(saved or [{**entry, **changes}], inputs, dish, cues,
                                           saved=saved is not None)

    result = check()
    assert check(saved=result) == result
    for change in ({'offset': 1}, {'quote': '大葱不要放'}, {'quote': '先放小葱'}, {'quote': '大葱姜片'},
                   {'item': ['姜片', '', [1, 2]]}, {'item': ['姜片', '1片', [0, 1, 2]]},
                   {'item': ['蒜片', '', [0, 1, 2]]}, {'section': 'seasonings'}, {'section': 'steps'},
                   {'next_frame': {**card, 'url': URL + '?t=34'}},
                   {'next_frame': {**card, 'quote': '姜片1克'}}):
        with pytest.raises(ValueError):
            check(**change)
    for wrong in ('蒜末', '两片', '两片蒜片', '不要蒜片', '姜片'):
        cues[2]['text'] = wrong
        with pytest.raises(ValueError):
            check(following=[wrong])
    cues[2]['text'] = '蒜片'
    recipe['source_time_ranges'] = [{'start': 10, 'end': 40}]
    with pytest.raises(ValueError):
        check()
    del recipe['source_time_ranges']
    cues[0]['text'] = '这个姜片是用来炒菜的'
    with pytest.raises(ValueError):
        check(saved=result)
    cues[0]['text'] = '这个姜片不是用来焯水的'
    with pytest.raises(ValueError):
        check()
    cues[0]['text'] = '这个姜片是用来焯水的'
    recipe['ingredients'].pop()
    with pytest.raises(ValueError):
        check()


def test_adjacent_ingredient_corrects_only_second_name_and_preserves_the_raw_step(tmp_path):
    folder = write_recipe(tmp_path)
    recipe = json.loads((folder / 'recipe.json').read_text())
    recipe.update(source_url=URL, ingredients=[{'name': '大葱'}, {'name': '姜'}],
                  steps=[{'action': '放入大葱、蒜片。'}])
    transcript = json.loads((folder / 'transcript.json').read_text())
    transcript.extend([{'start': 22, 'end': 24, 'text': '这个姜片是用来焯水的'},
                       {'start': 40, 'end': 42, 'text': '大葱'},
                       {'start': 42, 'end': 44, 'text': '蒜片'}])
    atomic_write_json(folder / 'source.json', {**SOURCE, 'source_url': URL, 'duration': 100}, backup=False)
    atomic_write_json(folder / 'recipe.json', recipe, backup=False)
    atomic_write_json(folder / 'transcript.json', transcript, backup=False)
    before = {f: f.read_bytes() for f in folder.iterdir() if f.is_file()}
    report = answer()
    report['item_checks'][0]['reason'] = '原文“大葱”'
    report['item_checks'].append({'id': 'ingredients:1', 'verdict': 'supported', 'reason': '原文“这个姜片是用来焯水的”'})
    report['item_checks'][2].update(verdict='needs_review', reason='转写为蒜片，需核实。')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, report))

    def sha():
        return file_sha256(folder / review_policy.AI_REVIEW_FILE_NAME)

    entry = {**SOURCE, 'line': 4, 'section': 'ingredients', 'row': 1, 'offset': 0, 'heard': '大葱',
             'quote': '然后是这个大葱', 'url': URL + '?t=41', 'following': ['蒜片'], 'phrase': '姜片',
             'next_frame': {'url': URL + '?t=43', 'quote': '姜片'}}
    dish = {**suggestion(), 'ingredients': [['大葱', '', [4]], ['姜片', '', [3, 4, 5]]],
            'steps': [['焯水', '放入大葱、姜片。', [3, 4, 5]]]}
    revision = reading_review.prepare_revision(folder, dish, review_sha256=sha(), checked_units=[entry])
    reading_review.save_revision(folder, revision, provider='codex')
    plan = {'targets': ['steps:0', 'ingredients:1'], 'reason': '备料和第二帧写明姜片，与大葱一同下锅。'}
    with pytest.raises(ValueError, match='原稿原样核实'):
        ai_corrections.prepare_corrections(folder, review_sha256=sha(), items={'steps:0': {**plan, 'verify': True}})
    check = ai_corrections.prepare_corrections(folder, review_sha256=sha(), items={'steps:0': plan})
    ai_corrections.save_corrections(folder, check, provider='codex')
    state = review_policy.get_review_state(folder)
    assert not state['needs_confirmation'] and not state['manual_completed']
    assert state['ai_review']['item_checks'][2]['verdict'] == 'needs_review'
    fixed = state['ai_corrections']['steps:0']
    assert [(x['text'], x['start']) for x in fixed['evidence'] if x['kind'] == 'playback'] == [
        ('然后是这个大葱', 41), ('姜片', 43)]
    doc = reading_review.reading_document(folder, recipe, state)
    assert 'AI 校读（42秒）“蒜片”为“姜片”' in doc['ingredients'][1]['evidence']
    assert 'AI 校读' not in doc['ingredients'][0]['evidence']
    assert all(f.read_bytes() == data for f, data in before.items())


def test_ingredient_card_covers_consecutive_short_cues_in_this_recipe_only():
    text = ['干辣椒', '熬果', '甘迷', '豆蔻']
    cues = [{'start': i + 10, 'end': i + 11, 'text': t} for i, t in enumerate(text)]
    inputs = {'source': {**SOURCE, 'source_url': URL, 'duration': 160},
              'transcript': cues, 'recipe': {'source_url': URL}}
    dish = {'seasonings': [['草果', '', [0, 1, 2, 3]]]}
    entry = {**SOURCE, 'line': 0, 'section': 'seasonings', 'row': 0, 'offset': 0, 'heard': text[0],
             'following': text[1:], 'phrase': '草果', 'quote': '干辣椒 草果 陈皮 豆蔻', 'url': URL + '?t=12'}

    def check(**change):
        return reading_units.checked_units([{**entry, **change}], inputs, dish, cues, saved=False)

    assert check()
    for bad in ({'following': text[2:]}, {'offset': 1}, {'quote': '其他用料 草果'}, {'url': URL + '?t=14'}):
        with pytest.raises(ValueError):
            check(**bad)
    inputs['recipe']['source_time_ranges'] = [{'start': 12, 'end': 15}]
    with pytest.raises(ValueError):
        check()
    del inputs['recipe']['source_time_ranges']
    cues[-1].update(start=18, end=19)
    with pytest.raises(ValueError):
        check()


def test_ratio_requires_the_same_material_ending_and_entire_fraction(tmp_path):
    folder = write_recipe(tmp_path)
    recipe = json.loads((folder / 'recipe.json').read_text())
    recipe.update(source_url=URL, seasonings=[{'name': '猪油', 'note': '片中称荤油', 'amount': '三分之一'}])
    cues = json.loads((folder / 'transcript.json').read_text())
    cues.extend([{'start': 236, 'end': 237.2, 'text': '昏油'}, {'start': 237.2, 'end': 238.4, 'text': '三分之一'}])
    atomic_write_json(folder / 'source.json', {**SOURCE, 'source_url': URL, 'duration': 300}, backup=False)
    atomic_write_json(folder / 'recipe.json', recipe, backup=False)
    atomic_write_json(folder / 'transcript.json', cues, backup=False)
    report = answer()
    report['item_checks'][1].update(verdict='needs_review', reason='需要原片确认荤素比例')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, report))
    entry = {**SOURCE, 'line': 3, 'section': 'seasonings', 'row': 0, 'offset': 0, 'heard': '昏油',
             'following': ['三分之一'], 'url': URL + '?t=238'}
    plan = {'targets': ['seasonings:0'], 'reason': '口述与影片字卡的荤油比例相符。', 'verify': True}

    def sha():
        return file_sha256(folder / review_policy.AI_REVIEW_FILE_NAME)

    def read(label, name, ratio):
        dish = {**suggestion(), 'seasonings': [[f'{label}（{name}）', ratio, [3, 4]]]}
        unit = {**entry, 'quote': label + ratio, 'phrase': label + ratio}
        return reading_review.prepare_revision(folder, dish, review_sha256=sha(), checked_units=[unit])

    for label, ratio in [('荤油', '2/3'), ('荤油', '1/30'), ('酱汁', '1/3')]:
        with pytest.raises(ValueError):
            read(label, '猪油', ratio)
    for label, name in [('素油', '猪油'), ('荤油', '牛油')]:
        reading_review.save_revision(folder, read(label, name, '1/3'), provider='codex')
        with pytest.raises(ValueError, match='原稿原样核实'):
            ai_corrections.prepare_corrections(folder, review_sha256=sha(), items={'seasonings:0': plan})
    reading_review.save_revision(folder, read('荤油', '猪油', '1/3'), provider='codex')
    check = ai_corrections.prepare_corrections(folder, review_sha256=sha(), items={'seasonings:0': plan})
    ai_corrections.save_corrections(folder, check, provider='codex')
    assert 'seasonings:0' in review_policy.get_review_state(folder)['ai_verifications']
