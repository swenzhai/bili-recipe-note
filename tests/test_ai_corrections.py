"""A corrected reading never certifies a wrong original or a manual decision."""
import hashlib
import json
from copy import deepcopy

import pytest

from bili_recipe_notes import ai_cooking_review, ai_corrections as corrections, ai_review
from bili_recipe_notes import ai_review_runner as runner, reading_review, review_policy as policy
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.storage import atomic_write_json
from test_ai_review import answer, write_recipe
from test_ai_review_runner import launch_without_worker
from test_reading_review import suggestion


def _sha(folder):
    return file_sha256(folder / policy.AI_REVIEW_FILE_NAME)


def _example(root, name='one', *, confidence=.98, frame=False, evidence=None):
    folder = write_recipe(root, name)
    original = json.loads((folder / 'recipe.json').read_text())
    original['ingredients'][0]['amount'] = '12个'
    original['steps'][0]['action'] = '大火炒十分钟'
    if frame:
        original['steps'][0].update(screenshot_path='step.jpg', screenshot_time=3.0)
        (folder / 'step.jpg').write_bytes(b'original-frame')
    atomic_write_json(folder / 'recipe.json', original, backup=False)
    result = answer(confidence=confidence)
    result['item_checks'][0].update(verdict='needs_review', reason='原文只说两个鸡蛋，数量错误')
    result['item_checks'][2].update(verdict='needs_review', reason='字幕只说中火炒熟')
    if evidence is not None:
        result['evidence'] = evidence
    checked = ai_review.prepare_review(folder, result)
    ai_review.review_recipe(folder, prepared=checked)
    content = suggestion()
    content['questions'] = ['同版的用料表也写两个鸡蛋。https://www.youtube.com/watch?v=abcdefghijk']
    extras = None
    if frame:
        caption = reading_review.original_caption(folder, 0, sha256=file_sha256(folder / 'step.jpg'), text='鸡蛋两个')
        extras = {'frames': [caption], 'fingerprint': policy.review_content_fingerprint(folder)}
        content['ingredients'][0][2] = [0, 3]
    ready = reading_review.prepare_revision(folder, content, evidence=extras, review_sha256=_sha(folder))
    reading_review.save_revision(folder, ready, provider='codex')
    return folder


FIRST = {'ingredients:0': {'targets': ['ingredients:0'], 'reason': '数量以开头明确的两个为准。', 'notes': [0]}}
SECOND = {'steps:0': {'targets': ['steps:0'], 'reason': '恢复原句的中火，去掉未提及的时长。'}}


def _prepare(folder, items=None):
    return corrections.prepare_corrections(folder, review_sha256=_sha(folder),
                                           items=items if items is not None else {**FIRST, **SECOND})


def _save(folder, items=None):
    return corrections.save_corrections(folder, _prepare(folder, items), provider='codex')


def _observed_step(root, monkeypatch, *, original=None, reading=None, time=4.0):
    from types import SimpleNamespace
    from PIL import Image
    from bili_recipe_notes import playback_stills

    folder = write_recipe(root)
    recipe = json.loads((folder / 'recipe.json').read_text())
    recipe['source_url'] = 'https://www.bilibili.com/video/BV13p411d7oQ'
    step = {'title': '装盘', 'action': '把鸡蛋盛入盘中。', 'evidence': '炒鸡蛋完成了', **(original or {})}
    recipe['steps'] = [step]
    atomic_write_json(folder / 'recipe.json', recipe, backup=False)
    lines = json.loads((folder / 'transcript.json').read_text()) + [{'start': 6, 'text': '炒鸡蛋完成了'}]
    atomic_write_json(folder / 'transcript.json', lines, backup=False)
    decision = answer()
    decision['item_checks'][2].update(verdict='needs_review', reason='需核对装盘画面')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision))
    monkeypatch.setattr(playback_stills, '_playback', lambda *args: iter([
        (Image.new('RGB', (32, 24)), {'time': time, 'pts': int(time * 10)})]))
    evidence = playback_stills.capture(SimpleNamespace(root=root), folder,
        [{'time': time, 'text': '锅铲把鸡蛋盛到盘中。', 'observation': True}])
    content = {**suggestion(), 'steps': [['装盘', reading or step['action'], [3, 4]]]}
    ready = reading_review.prepare_revision(folder, content, evidence=evidence, review_sha256=_sha(folder))
    reading_review.save_revision(folder, ready, provider='codex')
    return folder, {'targets': ['steps:0'], 'verify': True, 'reason': '装盘画面和完成时的口播对应原步骤。',
                    'observed_action': {'frame': 4, 'cue': 3, 'subject': '鸡蛋'}}


def test_observed_action_requires_named_step_and_bound_frame(tmp_path, monkeypatch):
    folder, plan = _observed_step(tmp_path, monkeypatch)
    originals = {f: f.read_bytes() for f in folder.iterdir() if f.is_file() and f.name != policy.AI_REVIEW_FILE_NAME}
    for change in ({'verify': False}, {'omit': True}, {'lines': [0]}, {'targets': ['steps:0', 'ingredients:0']},
                   {'observed_action': None}, *({'observed_action': {**plan['observed_action'], **delta}}
                       for delta in ({'frame': 3}, {'cue': True}, {'cue': 0}, {'subject': '肉片'}, {'subject': '盘'}))):
        with pytest.raises(ValueError):
            _prepare(folder, {'steps:0': {**plan, **change}})
    with pytest.raises(ValueError, match='原稿原样核实'):
        _prepare(folder, {'steps:0': {k: v for k, v in plan.items() if k != 'observed_action'}})
    _save(folder, {'steps:0': plan})
    current = policy.get_review_state(folder)
    assert not current['manual_completed'] and not current['ai_corrections']
    assert not policy.pending_item_ids(current)
    item = current['ai_verifications']['steps:0']
    assert item['observed_action'] == plan['observed_action']
    assert [q['kind'] for q in item['evidence']] == ['transcript', 'observation']
    assert item['evidence'][1]['start'] == 4 and item['evidence'][1]['sha256']
    assert all(f.read_bytes() == data for f, data in originals.items())
    assert len(policy.list_review_history(folder)) == 2
    altered = deepcopy(current['ai_review'])
    altered['reading_suggestion']['source_captions'][0]['time'] = 5.0
    atomic_write_json(folder / policy.AI_REVIEW_FILE_NAME, altered, backup=False)
    assert policy.pending_item_ids(policy.get_review_state(folder)) == ['steps:0']


@pytest.mark.parametrize('changes', [
    {'time': 12.0}, {'reading': '鸡蛋堆在盘上。'}, {'original': {'heat': '小火'}},
    {'original': {'duration': '三分钟'}}, {'original': {'tips': '加盐'}},
    {'original': {'action': '把少许鸡蛋盛入盘中。'}},
    {'original': {'action': '把两个鸡蛋盛入盘中。'}}, {'original': {'evidence': '另一段口播'}},
])
def test_observation_cannot_verify_parameters_rewrites_or_unrelated_cues(tmp_path, monkeypatch, changes):
    folder, plan = _observed_step(tmp_path, monkeypatch, **changes)
    with pytest.raises(ValueError, match='画面'):
        _prepare(folder, {'steps:0': plan})
    assert policy.pending_item_ids(policy.get_review_state(folder)) == ['steps:0']


def test_player_caption_keeps_transcript_time_and_separate_seek_link(tmp_path):
    folder = write_recipe(tmp_path)
    source = {'bvid': 'BV1abcdefghJ', 'uploader': '示范厨房', 'duration': 70}
    url = 'https://www.bilibili.com/video/' + source['bvid']
    source['source_url'] = url
    atomic_write_json(folder / 'source.json', source, backup=False)
    original = json.loads((folder / 'recipe.json').read_text())
    original['source_url'] = url
    raw = '油温煮沉热之后加入拍散的大蒜爆香'
    original['steps'][0]['action'] = raw
    atomic_write_json(folder / 'recipe.json', original, backup=False)
    cues = json.loads((folder / 'transcript.json').read_text())
    cues.append({'start': 32.24, 'end': 35.08, 'text': raw})
    atomic_write_json(folder / 'transcript.json', cues, backup=False)
    report = answer()
    report['item_checks'][2].update(verdict='needs_review', reason='“煮沉热”无法定量')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, report))
    text = '油温5成热之后加入拍散的大蒜爆香'
    dish = {**suggestion(), 'steps': [['爆香', text + '。', [3]]]}
    entry = {'section': 'steps', 'row': 0, 'line': 3, 'bvid': source['bvid'], 'uploader': source['uploader'],
             'url': url + '?t=34', 'heard': '煮沉热', 'amount': '5成热', 'quote': text}
    before = {f: f.read_bytes() for f in folder.iterdir() if f.name != policy.AI_REVIEW_FILE_NAME and f.is_file()}

    def prepare(content=dish, **changes):
        return reading_review.prepare_revision(folder, content, review_sha256=_sha(folder),
                                               checked_units=[{**entry, **changes}])

    for change in ({'url': url + '?t=32'}, {'url': url + '?t=36'}, {'url': url + '?t=34&p=2'},
                   {'url': url[:-1] + 'B?t=34'}, {'uploader': '别的厨房'}, {'amount': '6成热'},
                   {'quote': text.replace('大蒜', '生姜')}, {'heard': '煮沉'}, {'line': 1},
                   {'content': {**dish, 'steps': [['爆香', text.replace('大蒜', '生姜'), [3]]]}},
                   {'content': {**dish, 'steps': [['爆香', text + '，炒3分钟。', [3]]]}}):
        with pytest.raises(ValueError):
            prepare(**change)
    reading_review.save_revision(folder, prepare(), provider='codex')
    _save(folder, {'steps:0': {'targets': ['steps:0'], 'reason': '按原片回看字幕纠正油温。'}})
    state = policy.get_review_state(folder)
    assert not state['needs_confirmation'] and not state['manual_completed']
    assert state['ai_review']['item_checks'][2]['verdict'] == 'needs_review'
    correction = state['ai_corrections']['steps:0']
    assert correction['evidence'] == [
        {'kind': 'transcript', 'text': raw, 'start': 32.24, 'line': 3},
        {'kind': 'playback', 'text': text, 'start': 34, 'line': 3}]
    assert correction['sources'] == [entry['url']]
    shown = reading_review.reading_document(folder, original, state)['steps'][0]['evidence']
    assert raw in shown and '原片回看字幕（34秒）' in shown and '同版说明' not in shown
    assert all(f.read_bytes() == data for f, data in before.items())
    altered = deepcopy(state['ai_review'])
    altered['reading_suggestion']['checked_units'][0]['url'] = url + '?t=33'
    assert reading_review.load_reading(folder, {**state, 'ai_review': altered}) is None


def test_explicit_written_spoon_is_scoped_to_one_stage_and_never_verifies_original(
        tmp_path, launch_without_worker):
    folder = write_recipe(tmp_path)
    source = {'bvid': 'BV1abcdefghJ', 'uploader': '示范厨房'}
    url = 'https://www.bilibili.com/video/' + source['bvid']
    atomic_write_json(folder / 'source.json', {**source, 'source_url': url}, backup=False)
    original = json.loads((folder / 'recipe.json').read_text())
    original.update(source_url=url, seasonings=[{'name': '盐（调汁）', 'amount': '一大勺', 'source_time': 30}])
    atomic_write_json(folder / 'recipe.json', original, backup=False)
    cues = json.loads((folder / 'transcript.json').read_text())
    cues.extend([{'start': 30, 'text': '一大勺盐。'}, {'start': 40, 'text': '一大勺盐。'}])
    atomic_write_json(folder / 'transcript.json', cues, backup=False)
    before = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    decision = answer()
    decision['item_checks'][1].update(verdict='needs_review', reason='调汁用盐口播与作者配方不同。')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision))
    policy.set_ai_review_visibility(folder, 'visible')
    target = 'seasonings:0'
    content = {**suggestion(), 'seasonings': [['盐（调汁）', '1茶勺', [3]], ['盐（炒制）', '少许', [0]]]}
    choice = {**source, 'section': 'seasonings', 'row': 0, 'line': 3, 'heard': '一大勺', 'amount': '1茶勺',
              'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'quote': '盐1茶勺', 'written_spoon_for': target}

    def revision(data=content, **fields):
        return reading_review.prepare_revision(folder, data, review_sha256=_sha(folder),
                                               checked_units=[{**choice, **fields}])

    # Neither a matching author link nor a similar line in a different stage is a choice.
    automatic = reading_review.prepare_revision(folder, content, review_sha256=_sha(folder))
    assert automatic['content']['seasonings'][0][1] == ''
    with pytest.raises(ValueError):
        reading_review.prepare_revision(folder, content, review_sha256=_sha(folder),
                                        checked_units=[{k: v for k, v in choice.items() if k != 'written_spoon_for'}])
    for changes in ({'quote': '盐1/4茶勺'}, {'quote': '糖1茶勺'}, {'quote': '盐11茶勺'},
                    {'quote': '盐1茶勺半'}, {'heard': '一勺'}, {'uploader': '其他人'}, {'bvid': 'BV1abcdefghK'},
                    {'quote': '盐2茶勺', 'amount': '2茶勺', 'data': {**content, 'seasonings': [['盐（调汁）', '2茶勺', [3]]]}},
                    {'line': 4, 'data': {**content, 'seasonings': [['盐（调汁）', '1茶勺', [4]]]}},
                    {'data': {**content, 'seasonings': [['盐（炒制）', '1茶勺', [3]]]}},
                    {'written_spoon_for': 'ingredients:0'}, {'written_spoon_for': 'seasonings:1'},
                    {'url': url + '?t=30'}, {'section': 'steps'}, {'row': 1}):
        with pytest.raises(ValueError):
            revision(**changes)
    prepared = revision()
    job = runner.start_ai_review_batch(tmp_path, only_pending=False, reading=True, reading_revisions={folder: prepared})
    assert runner.run_ai_review_batch(tmp_path, job['batch_id'], job['run_token'])['completed'] == 1
    state = policy.get_review_state(folder)
    assert policy.pending_item_ids(state) == [target]
    rows = reading_review.reading_document(folder, original, state)['seasonings']
    assert [item['amount'] for item in rows] == ['1茶勺', '少许']
    assert all(t in rows[0]['evidence'] for t in ('用量取舍', '30秒', '一大勺盐。', '盐1茶勺', choice['url']))
    assert 'AI 校读' not in rows[0]['evidence'] and '用量取舍' not in rows[1]['evidence']
    plan = {'targets': [target], 'reason': '按用户选择采用同版调汁用量，口播原句另存。'}
    for changes in ({'verify': True}, {'omit': True}):
        with pytest.raises(ValueError, match='用量取舍'):
            _prepare(folder, {target: {**plan, **changes}})
    _save(folder, {target: plan})
    state = policy.get_review_state(folder)
    assert not state['needs_confirmation'] and not state['manual_completed']
    assert state['record']['visibility_override'] == 'visible' and not state['ai_verifications']
    assert state['ai_corrections'][target]['sources'] == [choice['url']]
    assert state['ai_review']['item_checks'][1]['verdict'] == 'needs_review'
    assert all(p.read_bytes() == raw for p, raw in before.items())
    damaged = deepcopy(state['ai_review'])
    damaged['reading_suggestion']['checked_units'][0]['url'] = 'https://www.youtube.com/watch?v=zyxwvutsrqp'
    atomic_write_json(folder / policy.AI_REVIEW_FILE_NAME, damaged, backup=False)
    assert not reading_review.load_reading(folder)
    assert policy.pending_item_ids(policy.get_review_state(folder)) == [target]


def test_partial_then_all_corrections_keep_raw_checks_history_and_cooking_independent(tmp_path):
    folder = _example(tmp_path, frame=True)
    policy.set_ai_review_visibility(folder, 'visible')
    policy.set_ai_review_classification(folder, 'recipe', comment='保留菜谱')
    prepared = ai_cooking_review.prepare_cooking_review(folder, review_sha256=_sha(folder),
                                                         edition='reading', verdict='reference', reason='欠缺另一段做法')
    ai_cooking_review.save_cooking_review(folder, prepared, provider='codex')
    originals = {p: p.read_bytes() for p in folder.iterdir() if p.is_file() and p.name != policy.AI_REVIEW_FILE_NAME}
    before = policy.load_ai_review(folder)
    partial = _save(folder, FIRST)
    state = policy.get_review_state(folder)
    assert state['needs_confirmation'] and policy.pending_item_ids(state) == ['steps:0']
    row = state['ai_corrections']['ingredients:0']
    assert state['ai_corrected_count'] == 1 and row['correction'].startswith('鸡蛋 两个')
    assert row['sources'] == ['https://www.youtube.com/watch?v=abcdefghijk']
    assert row['evidence'][0] == {'line': 0, 'text': '准备两个鸡蛋，加少许盐，中火炒熟。', 'start': 0, 'kind': 'transcript'}
    assert row['evidence'][1] == {'line': 3, 'text': '鸡蛋两个', 'kind': 'caption', 'start': 3.0,
                                 'sha256': file_sha256(folder / 'step.jpg')}
    done = _prepare(folder, SECOND)
    after = corrections.save_corrections(folder, done, provider='codex')
    state = policy.get_review_state(folder)
    assert not state['needs_confirmation'] and not policy.pending_item_ids(state)
    assert state['ai_corrected_count'] == 2 and not state['manual_completed'] and not state['item_decisions']
    assert not state['hidden'] and after['status'] == 'needs_review'
    assert after['item_checks'][0]['verdict'] == 'needs_review'
    assert {k: v for k, v in after.items() if k != 'ai_corrections'} == before
    assert ai_cooking_review.load_cooking_review(folder)['verdict'] == 'reference'
    with pytest.raises(ValueError):
        policy.complete_manual_ai_review(folder)
    assert corrections.save_corrections(folder, done, provider='codex') == after
    events = [h for h in policy.list_review_history(folder) if h['event'] == 'ai_corrections']
    assert [h['review'] for h in events] == [partial, before]
    assert all(p.read_bytes() == data for p, data in originals.items())
    (folder / 'step.jpg').write_bytes(b'modified')
    assert policy.get_review_state(folder)['needs_confirmation']
    assert not policy.get_review_state(folder)['ai_corrections']


def test_human_decisions_and_updated_inputs_take_precedence(tmp_path):
    folder = _example(tmp_path)
    _save(folder)
    policy.set_ai_review_item_decision(folder, 'ingredients:0', 'needs_review', comment='仍需查证')
    state = policy.get_review_state(folder)
    assert state['needs_confirmation'] and policy.pending_item_ids(state) == ['ingredients:0']
    assert set(state['ai_corrections']) == {'steps:0'}
    with pytest.raises(ValueError):
        _prepare(folder, FIRST)
    policy.set_ai_review_item_decision(folder, 'ingredients:0', 'supported', comment='已另行确认')
    state = policy.get_review_state(folder)
    assert not state['needs_confirmation'] and not state['manual_completed']
    assert set(state['ai_corrections']) == {'steps:0'}
    policy.set_ai_review_classification(folder, 'uncertain')
    assert policy.get_review_state(folder)['needs_confirmation'] and not policy.get_review_state(folder)['ai_corrections']
    policy.set_ai_review_classification(folder, 'recipe')
    policy.set_ai_review_visibility(folder, 'hidden')
    with pytest.raises(ValueError):
        _prepare(folder, SECOND)
    policy.set_ai_review_visibility(folder, 'visible')
    assert policy.get_review_state(folder)['ai_corrected_count'] == 1
    (folder / 'transcript.json').write_text('[]')
    stale = policy.get_review_state(folder)
    assert not stale['ai_valid'] and not stale['ai_corrections'] and stale['needs_confirmation']
    assert stale['reason_code'] == 'manual_visible'


def test_confidence_and_bad_evidence_are_separate_blockers(tmp_path):
    for folder in (_example(tmp_path, 'weak', confidence=.89), _example(tmp_path, 'missing', evidence=[]),
                   _example(tmp_path, 'wrong', evidence=[{'text': '原文中不存在的内容'}])):
        _save(folder)
        state = policy.get_review_state(folder)
        assert state['needs_confirmation'] and not state['manual_completed']
        assert state['ai_corrected_count'] == 2
    frame = _example(tmp_path, 'burned', evidence=[], frame=True)
    _save(frame)
    assert not policy.get_review_state(frame)['needs_confirmation']


def test_original_confirmed_by_frame_is_not_counted_as_a_correction(tmp_path):
    plain = _example(tmp_path, 'plain')
    verify = {'ingredients:0': {'targets': ['ingredients:0'], 'verify': True, 'reason': '原用量与配料表吻合'}}
    with pytest.raises(ValueError):
        _prepare(plain, verify)
    folder = write_recipe(tmp_path, 'with-frame')
    source = json.loads((folder / 'recipe.json').read_text())
    source['steps'][0].update(screenshot_path='step.jpg', screenshot_time=1.5)
    source['seasonings'].append({'name': '酱油', 'amount': '1勺'})
    atomic_write_json(folder / 'recipe.json', source, backup=False)
    (folder / 'step.jpg').write_bytes(b'caption')
    audit = answer()
    audit['item_checks'][0].update(verdict='needs_review', reason='用量待核对')
    audit['item_checks'].append({'id': 'seasonings:1', 'verdict': 'needs_review', 'reason': '没有提到酱油'})
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, audit))
    caption = reading_review.original_caption(folder, 0, sha256=file_sha256(folder / 'step.jpg'), text='鸡蛋两个')
    content = suggestion()
    content['ingredients'][0][2] = [0, 3]
    revision = reading_review.prepare_revision(folder, content, review_sha256=_sha(folder),
        evidence={'frames': [caption], 'fingerprint': policy.review_content_fingerprint(folder)})
    reading_review.save_revision(folder, revision, provider='codex')
    omit = {'seasonings:1': {'targets': ['steps:0'], 'reason': '调味时只加少许盐，不另列酱油。', 'omit': True}}
    _save(folder, verify)
    state = policy.get_review_state(folder)
    assert state['ai_corrected_count'] == 0 and set(state['ai_verifications']) == {'ingredients:0'}
    assert policy.pending_item_ids(state) == ['seasonings:1'] and not state['manual_completed']
    _save(folder, omit)
    state = policy.get_review_state(folder)
    assert state['ai_corrected_count'] == 1 and not state['needs_confirmation']
    assert state['ai_corrections']['seasonings:1']['omit'] and state['ai_verifications']['ingredients:0']['verify']
    assert not state['manual_completed'] and state['ai_review']['status'] == 'needs_review'
    with pytest.raises(ValueError):
        _prepare(folder, {'ingredients:0': {**verify['ingredients:0'], 'omit': True}})
    revised = ai_review.prepare_review(folder, audit)
    ai_review.review_recipe(folder, only_pending=False, prepared=revised)
    assert not policy.get_review_state(folder)['needs_confirmation']
    audit['item_checks'][0]['reason'] = '需要核实另一处原始资料'
    ai_review.review_recipe(folder, only_pending=False, prepared=ai_review.prepare_review(folder, audit))
    assert policy.pending_item_ids(policy.get_review_state(folder)) == ['ingredients:0']


def test_author_quote_needs_the_same_video_note_and_timestamp_and_keeps_only_excerpt(tmp_path):
    folder = write_recipe(tmp_path, 'same-edition')
    url = 'https://www.youtube.com/watch?v=abcdefghijk'
    source = {'bvid': 'BV1abcdefghJ', 'uploader': '示范厨房'}
    atomic_write_json(folder / 'source.json', source, backup=False)
    audit = answer()
    audit['item_checks'][0].update(verdict='needs_review', reason='字幕中用量归属不清。')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, audit))
    content = suggestion()
    content['questions'] = ['作者同版说明列两个鸡蛋。' + url, '没有可核查的出处。']
    revision = reading_review.prepare_revision(folder, content, review_sha256=_sha(folder))
    reading_review.save_revision(folder, revision, provider='codex')
    description = '完整说明开头。食材用两个鸡蛋。说明其余内容。'
    author = {'url': url, 'quote': '食材用两个鸡蛋', 'description': description}
    match = {'verify': True, 'targets': ['ingredients:0'], 'reason': '原料表与原稿的名称、个数一致。',
             'author': author, 'notes': [0]}
    key = 'ingredients:0'
    before = _sha(folder)
    for change in ({'verify': False}, {'omit': True}, {'notes': [1]}, {'notes': []},
                   {'author': {**author, 'quote': '食材用十二个鸡蛋', 'description': '食材用十二个鸡蛋。'}},
                   {'author': {**author, 'quote': '食材用12个鸡蛋', 'description': '食材用12个鸡蛋。'}},
                   {'author': {**author, 'url': url + 'x'}}, {'author': {**author, 'quote': '原文中不存在'}},
                   {'author': {**author, 'description': description * 2}},
                   {'author': {**author, 'url': 'https://www.youtube.com.example.org/watch?v=abcdefghijk'}},
                   {'author': {**author, 'quote': '食材'}}):
        with pytest.raises(ValueError):
            _prepare(folder, {key: {**match, **change}})
    assert _sha(folder) == before
    plan = _prepare(folder, {key: match})
    assert '完整说明开头' not in json.dumps(plan, ensure_ascii=False)
    signed = plan['items'][key]['author']
    assert signed == {**source, 'quote': author['quote'], 'url': url,
                      'description_sha256': hashlib.sha256(description.encode()).hexdigest()}
    with pytest.raises(ValueError):
        _prepare(folder, plan['items'])
    for name in ('bvid', 'uploader', 'quote', 'description_sha256'):
        stale = deepcopy(plan)
        stale['items'][key]['author'][name] += 'x'
        with pytest.raises(ValueError):
            corrections.save_corrections(folder, stale, provider='codex')
    saved = corrections.save_corrections(folder, plan, provider='codex')
    state = policy.get_review_state(folder)
    assert not state['needs_confirmation'] and not state['ai_corrections'] and not state['manual_completed']
    assert state['ai_verifications'][key]['author'] == signed
    assert state['ai_verifications'][key]['evidence'][0]['start'] == 0
    assert saved['item_checks'] == audit['item_checks'] and '说明其余内容' not in str(saved)
    invalid = deepcopy(saved)
    invalid['ai_verifications'][key]['author']['quote'] = '三个鸡蛋。'
    atomic_write_json(folder / policy.AI_REVIEW_FILE_NAME, invalid, backup=False)
    assert policy.pending_item_ids(policy.get_review_state(folder)) == [key]
    atomic_write_json(folder / policy.AI_REVIEW_FILE_NAME, saved, backup=False)
    policy.set_ai_review_item_decision(folder, key, 'needs_review', comment='视频版本存疑')
    assert not policy.get_review_state(folder)['ai_verifications']
    with pytest.raises(ValueError, match='人工'):
        _prepare(folder, {key: match})
    atomic_write_json(folder / policy.AI_REVIEW_FILE_NAME, saved, backup=False)
    content['questions'][0] = '来源已改变。'
    reading_review.save_revision(folder, reading_review.prepare_revision(
        folder, content, review_sha256=_sha(folder)), provider='codex')
    assert policy.pending_item_ids(policy.get_review_state(folder)) == [key]


def test_no_author_verification_when_recipe_has_no_video_identity(tmp_path):
    folder = _example(tmp_path)
    author = {'url': 'https://www.youtube.com/watch?v=abcdefghijk',
              'quote': '这里有两个鸡蛋', 'description': '这里有两个鸡蛋。'}
    with pytest.raises(ValueError, match='同版核实'):
        _prepare(folder, {'ingredients:0': {**FIRST['ingredients:0'], 'author': author, 'verify': True}})


def test_corrections_require_current_evidence_and_expire_individually(tmp_path):
    folder = _example(tmp_path)
    for item in [{'targets': []}, {'targets': ['ingredients:1']}, {'targets': ['steps:0']},
                 {'targets': ['ingredients:0'] * 2}, {'lines': [False]}, {'lines': [1, 0]}, {'lines': [-1]},
                 {'notes': [1]}, {'omit': 1}, {'reason': ''}, {'correction': '改成三个鸡蛋'}]:
        with pytest.raises(ValueError):
            _prepare(folder, {'ingredients:0': {**FIRST['ingredients:0'], **item}})
    for invalid in [{}, {'unknown:0': FIRST['ingredients:0']}, {'seasonings:0': FIRST['ingredients:0']}]:
        with pytest.raises(ValueError):
            _prepare(folder, invalid)
    draft = _prepare(folder)
    draft['items']['steps:0']['reason'] = '更改已核实的步骤'
    with pytest.raises(ValueError):
        corrections.save_corrections(folder, draft, provider='codex')
    saved = _save(folder)
    path = folder / policy.AI_REVIEW_FILE_NAME
    for field in ('binding', 'correction', 'reason', 'evidence', 'provider', 'targets'):
        altered = deepcopy(saved)
        altered['ai_corrections']['ingredients:0'][field] = ''
        atomic_write_json(path, altered, backup=False)
        state = policy.get_review_state(folder)
        assert set(state['ai_corrections']) == {'steps:0'} and policy.pending_item_ids(state) == ['ingredients:0']
    atomic_write_json(path, saved, backup=False)
    rechecked = suggestion()
    rechecked['questions'] = saved['reading_suggestion']['content']['questions']
    rechecked['steps'][0][1] = '中火翻炒至熟。'
    revision = reading_review.prepare_revision(folder, rechecked, review_sha256=_sha(folder))
    reading_review.save_revision(folder, revision, provider='codex')
    state = policy.get_review_state(folder)
    assert policy.pending_item_ids(state) == ['steps:0'] and set(state['ai_corrections']) == {'ingredients:0'}


def test_batch_scopes_failures_resume_and_default_skip(tmp_path, launch_without_worker):
    a, b, c = [_example(tmp_path, name) for name in 'abc']
    plans = {f: _prepare(f, FIRST) for f in (a, b, c)}
    for mix in [dict(reading=True), dict(folders=[c]), dict(cover_reviews=plans), dict(prepared_reviews=plans),
                dict(reading_revisions=plans), dict(cooking_reviews=plans), dict(retry_failed=True)]:
        with pytest.raises(ValueError):
            runner.start_ai_review_batch(tmp_path, correction_reviews=plans, **mix)
    task = runner.start_ai_review_batch(tmp_path, correction_reviews=plans, run_limit=1)
    policy.set_ai_review_visibility(a, 'visible')
    result = runner.run_ai_review_batch(tmp_path, task['batch_id'], task['run_token'])
    assert result['failed'] == 1 and result['status'] == 'paused'
    assert not policy.get_review_state(a)['ai_corrections']
    resumed = runner.resume_ai_review_batch(tmp_path, task['batch_id'], run_limit=0)
    result = runner.run_ai_review_batch(tmp_path, task['batch_id'], resumed['run_token'])
    assert result['completed'] == 2 and result['failed'] == 1
    assert result['items'][1]['corrected_items'] == ['ingredients:0']
    assert runner.start_ai_review_batch(tmp_path, correction_reviews={b: plans[b], c: plans[c]})['total'] == 0
    assert runner.start_ai_review_batch(tmp_path, retry_failed=True)['total'] == 0
    task = runner.start_ai_review_batch(tmp_path, correction_reviews={b: _prepare(b, SECOND)})
    runner.run_ai_review_batch(tmp_path, task['batch_id'], task['run_token'])
    assert not policy.get_review_state(b)['needs_confirmation']
    assert policy.pending_item_ids(policy.get_review_state(c)) == ['steps:0']
