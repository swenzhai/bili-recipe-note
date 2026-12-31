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
