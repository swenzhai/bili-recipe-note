import shutil

import pytest

from bili_recipe_notes import admin_settings, screenshot, source_recovery, step_media
from bili_recipe_notes.history import is_complete_output, is_raw_output
from bili_recipe_notes.storage import atomic_write_json, read_json
from test_step_media import kitchen  # noqa: F401


URL = 'https://www.bilibili.com/video/BV13p411d7oZ'
LINES = [dict(start=0, end=1, text='炒鸡蛋'), dict(start=1, end=2, text='鸡蛋下锅炒'),
         dict(start=2, end=3, text='炒青菜'), dict(start=3, end=4, text='青菜下锅炒')]


def dish(name, start):
    return dict(title='炒' + name, ingredients=[[name, '', [start + 1]]], seasonings=[],
                steps=[['炒制', name + '下锅炒', [start + 1]]], questions=[], confidence=.96,
                ranges=[[start, start+1]], identity=[start], cooking=[start+1])


@pytest.fixture
def raw(kitchen, monkeypatch):
    ctx, old, _ = kitchen
    folder = ctx.root / 'author/failed'
    atomic_write_json(folder / 'source.json', {'source_url': URL, 'creator_name': 'author', 'duration': 4})
    atomic_write_json(folder / 'transcript.json', LINES)
    atomic_write_json(folder / 'job.json', {'status': 'failed', 'source_url': URL})
    monkeypatch.setattr(step_media, 'download_cover_video',
                        lambda url, stage, **kw: shutil.copyfile(old / 'media/video.mkv', stage / 'source.mkv'))
    monkeypatch.setattr(screenshot, 'MIN_AUTOMATIC_SCREENSHOT_SCORE', -100)
    batch = 'f' * 32
    step_media.prepare_source_media(ctx, batch, URL, interval=.5)
    return ctx, folder, batch


def run(ctx, prepared):
    task = source_recovery.start_recovery_batch(ctx, [prepared])
    path = ctx.store.database_path.parent / 'admin-operations' / (task['id'] + '.json')
    admin_settings._RUNNING[str(path)].join(30)
    state = admin_settings.get_settings_operation(ctx, task['id'])
    assert state['status'] == 'completed', state['items'][0].get('error')
    return ctx.root / state['items'][0]['result']['folder']


@pytest.mark.parametrize('multi', [False, True])
def test_queue_publishes_only_new_dishes_and_retry_is_idempotent(raw, multi):
    ctx, folder, batch = raw
    before = {p: p.read_bytes() for p in folder.iterdir()}
    dishes = [dish('鸡蛋', 0), dish('青菜', 2)] if multi else [dish('鸡蛋', 0)]
    entry = source_recovery.prepare_recovery(ctx, folder, dishes, media_batch=batch)
    target = run(ctx, entry)
    assert target != folder and is_complete_output(target)
    assert {p: p.read_bytes() for p in folder.iterdir()} == before
    for file in target.rglob('recipe.json'):
        recipe = read_json(file)
        assert (file.parent / recipe['steps'][0]['screenshot_path']).is_file()
        assert recipe['steps'][0]['evidence'] == recipe['ingredients'][0]['name'] + '下锅炒'
        assert read_json(file.parent / 'job.json')['recipe_path'] == str(file)
    assert ctx.store.index_recipes()['indexed'] == 1 + len(dishes)
    assert run(ctx, entry) == target
    entry['dishes'][0]['title'] = '新菜名'
    with pytest.raises(ValueError, match='变化'):
        source_recovery.recover(ctx, 'c' * 32, entry)


def test_captions_preserve_evidence_after_staging_cleanup(raw):
    ctx, folder, batch = raw
    (folder / 'transcript.json').unlink()
    captions = [[0, '炒鸡蛋'], [2, '鸡蛋下锅炒']]
    entry = source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch, captions=captions)
    result = run(ctx, entry)
    step_media.discard_candidates(ctx, batch, URL)
    assert not (folder / 'transcript.json').exists()
    assert [i['text'] for i in read_json(result / 'transcript.json')] == [line[1] for line in captions]
    for frame in read_json(result / 'source.json')['caption_frames']:
        assert step_media.image_path(result, frame['sha256']).is_file()


def test_recovery_rechecks_even_when_using_screen_captions(raw, monkeypatch):
    ctx, folder, batch = raw
    captions = [[0, '炒鸡蛋'], [2, '鸡蛋下锅炒']]
    entry = source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch, captions=captions)
    captions[0][1] = '其他'
    assert entry['captions'][0][1] == '炒鸡蛋'
    with pytest.raises(ValueError, match='重复'):
        source_recovery.start_recovery_batch(ctx, [entry, entry])
    generate = source_recovery._generate

    def concurrent_edit(*args):
        result = generate(*args)
        atomic_write_json(folder / 'transcript.json', LINES[:-1])
        return result

    monkeypatch.setattr(source_recovery, '_generate', concurrent_edit)
    with pytest.raises(ValueError, match='生成期间来源'):
        source_recovery.recover(ctx, 'b' * 32, entry)
    assert list(ctx.root.glob('*/*/recipe.json')) == [ctx.root / 'author/dish/recipe.json']
    assert not list((source_recovery._workspace(ctx) / ('b' * 32)).iterdir())


def test_recovery_never_republishes_a_partial_or_completed_source(raw):
    ctx, folder, batch = raw
    source = read_json(folder / 'source.json')
    atomic_write_json(folder / 'source.json', {**source, 'source_time_ranges': [{'start': 1, 'end': 2}]})
    with pytest.raises(ValueError, match='完整视频'):
        source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch)
    atomic_write_json(folder / 'source.json', source)
    entry = source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch)
    existing = ctx.root / 'author/another'
    atomic_write_json(existing / 'recipe.json', {'source_url': URL, 'title': '保留此版本'})
    with pytest.raises(ValueError, match='已有菜谱'):
        source_recovery.recover(ctx, 'a' * 32, entry)
    assert read_json(existing / 'recipe.json')['title'] == '保留此版本'


def test_raw_only_publication_and_invalid_inputs(raw):
    ctx, folder, batch = raw
    with pytest.raises(ValueError, match='仅新补采'):
        source_recovery.prepare_recovery(ctx, folder, [])
    temp = source_recovery._workspace(ctx) / 'collect/author/attempt'
    shutil.copytree(folder, temp)
    target = run(ctx, source_recovery.prepare_recovery(ctx, temp, []))
    assert is_raw_output(target) and not is_complete_output(target)
    for change, reason in [({'ingredients': [['鸡蛋', '2个', [1]]]}, '用量'),
                           ({'ranges': [[2, 3]]}, '其他菜品'),
                           ({'steps': [['炒制', '小火炒', [1]]]}, '参数')]:
        with pytest.raises(ValueError, match=reason):
            source_recovery.prepare_recovery(ctx, folder, [{**dish('鸡蛋', 0), **change}], media_batch=batch)
    (ctx.root / 'shortcut').symlink_to(folder)
    with pytest.raises(ValueError, match='目录'):
        source_recovery.prepare_recovery(ctx, ctx.root / 'shortcut', [dish('鸡蛋', 0)], media_batch=batch)
    crossing = dict(dish('鸡蛋', 0), ranges=[[0, 0], [2, 2]], cooking=[2],
                    ingredients=[['鸡蛋', '', [0]]], steps=[['炒制', '下锅炒', [0, 2]]])
    with pytest.raises(ValueError, match='跨越'):
        source_recovery.prepare_recovery(ctx, folder, [crossing], media_batch=batch)
    entry = source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch)
    atomic_write_json(folder / 'transcript.json', [{**row, 'text': row['text'] + '。'} for row in LINES])
    with pytest.raises(ValueError, match='变化'):
        source_recovery.recover(ctx, 'b' * 32, entry)
    atomic_write_json(folder / 'recipe.ai-review.json', {'visibility_override': 'hidden'})
    with pytest.raises(ValueError, match='决定'):
        source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch)


@pytest.fixture()
def douyin_footage(kitchen):
    import av
    from PIL import Image
    from bili_recipe_notes.file_cache import file_sha256

    ctx, folder, _ = kitchen
    vid = '7123456789012345678'
    url = 'https://www.douyin.com/video/' + vid
    original = ctx.store.project_root / 'data/tmp/playback' / (vid + '.mp4')
    original.parent.mkdir(parents=True)
    with av.open(str(original), 'w') as output:
        stream = output.add_stream('mpeg4', rate=10)
        stream.width, stream.height = 80, 64
        for i in range(40):
            frame = av.VideoFrame.from_image(Image.new('RGB', (80, 64), (20, 30, i * 6)))
            frame.pts = i
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    digest = file_sha256(original)
    record = dict(source_url=url, platform='douyin', video_id=vid, duration=4, creator_uid='author',
                  video_sha256=digest)
    atomic_write_json(folder / 'source.json', record)
    atomic_write_json(folder / 'job.json', record)
    atomic_write_json(folder / 'recipe.json', dict(read_json(folder / 'recipe.json'), source_url=url))
    return ctx, folder, original, record


def test_verified_temporary_footage_preserves_ranges_and_caption_instants(douyin_footage):
    from bili_recipe_notes import playback_stills
    from bili_recipe_notes.file_cache import file_sha256

    ctx, folder, original, record = douyin_footage
    digest, url = record['video_sha256'], record['source_url']
    before = {p: file_sha256(p) for p in folder.rglob('*') if p.is_file()}
    with pytest.raises(ValueError, match='校验值'):
        step_media.stage_checked_source(ctx, folder, original, sha256='0' * 64)
    alias = original.parent / 'different.mp4'
    alias.symlink_to(original)
    with pytest.raises(ValueError, match='路径'):
        step_media.stage_checked_source(ctx, folder, alias, sha256=digest)
    for positions in ([1, 1], [1, 0], [True], [4], [], [float('nan')]):
        with pytest.raises(ValueError, match='采样时间'):
            step_media.stage_checked_source(ctx, folder, original, sha256=digest, positions=positions)
    atomic_write_json(folder / 'job.json', dict(record, video_id='4'), backup=False)
    with pytest.raises(ValueError, match='采集任务'):
        step_media.stage_checked_source(ctx, folder, original, sha256=digest)
    atomic_write_json(folder / 'job.json', record, backup=False)
    batch = step_media.stage_checked_source(ctx, folder, original, sha256=digest, positions=[.1, 2.2])['id']
    assert step_media.source_video(ctx, batch, url).samefile(original)
    stage, manifest = step_media.candidates(ctx, batch, url)
    lines, _ = source_recovery._captions(stage, manifest, [[0, '鸡蛋下锅炒']])
    assert lines[0]['end'] == pytest.approx(.6)
    # The last sample can stand alone as the final dish name after another dish.
    last, _ = source_recovery._captions(stage, manifest, [[1, '炒鸡蛋']])
    assert last[0]['end'] == pytest.approx(2.3)
    assert screenshot._validated_time_ranges(last) == [{'start': 2.2, 'end': 2.3}]
    legacy = {**manifest, 'frames': [dict(row) for row in manifest['frames']]}
    legacy['frames'][-1].pop('frame_end')
    prior, _ = source_recovery._captions(stage, legacy, [[1, '炒鸡蛋']])
    assert prior[0]['end'] == prior[0]['start']
    with pytest.raises(ValueError, match='超出'):
        playback_stills.sample(ctx, folder, [.4], media_batch=batch)
    sample = playback_stills.sample(ctx, folder, [1.6], media_batch=batch)
    cited = playback_stills.cite(folder, sample, [dict(index=0, text='鸡蛋下锅炒')])
    assert cited['frames'][0]['time'] == pytest.approx(1.6)
    assert before == {p: file_sha256(p) for p in folder.rglob('*') if p.is_file()}
    original.write_bytes(b'changed')
    with pytest.raises(ValueError, match='改变'):
        playback_stills.sample(ctx, folder, [1.6], media_batch=batch)
    step_media.discard_candidates(ctx, batch, url)
    assert original.exists() and not stage.exists()


def test_preceding_gap_requires_named_continuation_and_intact_split(douyin_footage, monkeypatch):
    from bili_recipe_notes import playback_stills, reading_review
    from bili_recipe_notes.review_policy import read_review_inputs

    ctx, old, original, record = douyin_footage
    folder = ctx.root / 'author/split'
    atomic_write_json(old / 'recipe.json', dict(read_json(old / 'recipe.json'), source_url=URL))
    atomic_write_json(old / 'source.json', {'source_url': URL})
    atomic_write_json(old / 'job.json', {'source_url': URL})
    atomic_write_json(folder / 'source.json', record)
    atomic_write_json(folder / 'job.json', dict(record, status='failed'))
    atomic_write_json(folder / 'transcript.json', LINES)
    monkeypatch.setattr(screenshot, 'MIN_AUTOMATIC_SCREENSHOT_SCORE', -100)
    batch = step_media.stage_checked_source(ctx, folder, original, sha256=record['video_sha256'],
                                            positions=[.1, .7, 1.4, 2.3, 3.2])['id']
    data = source_recovery.prepare_recovery(
        ctx, folder, [dish('鸡蛋', 0), dish('青菜', 3)], media_batch=batch,
        captions=[[0, '炒鸡蛋'], [1, '鸡蛋下锅炒'], [2, '干锅翻炒'], [3, '炒青菜'], [4, '青菜下锅炒']])
    parent = run(ctx, data)
    child, = [d for d in (parent / 'dishes').iterdir() if read_json(d / 'recipe.json')['title'] == '炒青菜']
    selection = dict(start_index=2, next_index=3, ingredient='青菜')
    before = {p: p.read_bytes() for p in parent.rglob('*') if p.is_file()}

    def sample(**changes):
        return playback_stills.sample(ctx, child, [1.4], media_batch=batch, preceding={**selection, **changes})

    with pytest.raises(ValueError, match='超出本菜'):
        playback_stills.sample(ctx, child, [1.4], media_batch=batch)
    with pytest.raises(ValueError, match='已归入'):
        sample(start_index=1)
    with pytest.raises(ValueError, match='关联'):
        sample(ingredient='鸡蛋')
    with pytest.raises(ValueError, match='本菜片段开头'):
        sample(next_index=4)
    with pytest.raises(ValueError, match='未分配片段'):
        playback_stills.sample(ctx, child, [2.3], media_batch=batch, preceding=selection)
    frames = sample()
    with pytest.raises(ValueError, match='未分配片段'):
        playback_stills.cite(child, frames, [dict(index=0, text='放两勺盐')])
    refs = playback_stills.cite(child, frames, [dict(index=0, text='干锅翻炒')])
    inputs = read_review_inputs(child)
    lines = reading_review._source_lines(child, inputs, refs['frames'])
    assert lines[-1]['preceding'] and lines[-1]['text'] == '干锅翻炒'
    assert {p: p.read_bytes() for p in before} == before
    state = {'ai_review': {'reading_suggestion': {'source_captions': refs['frames']}}}
    assert parent / 'transcript.json' in reading_review.reading_dependencies(child, state)
    atomic_write_json(parent / 'transcript.json', LINES)
    with pytest.raises(ValueError):
        reading_review._source_lines(child, inputs, refs['frames'])


def test_intercut_verified_against_other_reading(douyin_footage, monkeypatch):
    from bili_recipe_notes import ai_review, playback_stills, reading_review
    from bili_recipe_notes.file_cache import file_sha256
    from bili_recipe_notes.review_policy import get_review_state, read_review_inputs

    ctx, old, original, record = douyin_footage
    folder = ctx.root / 'author/split'
    atomic_write_json(old / 'recipe.json', dict(read_json(old / 'recipe.json'), source_url=URL))
    atomic_write_json(old / 'source.json', {'source_url': URL})
    atomic_write_json(old / 'job.json', {'source_url': URL})
    atomic_write_json(folder / 'source.json', record)
    atomic_write_json(folder / 'job.json', dict(record, status='failed'))
    atomic_write_json(folder / 'transcript.json', LINES)
    monkeypatch.setattr(screenshot, 'MIN_AUTOMATIC_SCREENSHOT_SCORE', -100)
    batch = step_media.stage_checked_source(ctx, folder, original, sha256=record['video_sha256'],
                                            positions=[0, .4, .9, 1.4, 1.7, 2.1, 2.6, 3.2, 3.6])['id']
    captions = ['再买点葱花', '炒鸡蛋', '鸡蛋下锅炒', '炒青菜', '青菜下锅炒', '调小火', '慢慢煮', '再看鸡蛋', '鸡蛋出锅']
    data = source_recovery.prepare_recovery(ctx, folder, [
        dict(dish('鸡蛋', 1), ranges=[[1, 2], [7, 8]], identity=[1, 7], cooking=[2, 8]),
        dict(dish('青菜', 3), ranges=[[3, 6]])], media_batch=batch, captions=list(enumerate(captions)))
    parent = run(ctx, data)
    recipes = {read_json(d / 'recipe.json')['title']: d for d in (parent / 'dishes').iterdir()}
    target, other = recipes['炒鸡蛋'], recipes['炒青菜']
    before = {p: p.read_bytes() for p in parent.rglob('*') if p.is_file()}
    intro = dict(kind='intro', start_index=0, end_index=1, name='炒鸡蛋')
    cut = dict(kind='cutback', start_index=5, end_index=6, name='鸡蛋')

    def sample(times, selection):
        return playback_stills.sample(ctx, target, times, media_batch=batch, continuity=selection)

    def revise(path, content, evidence=None):
        checksum = file_sha256(path / 'recipe.ai-review.json')
        revision = reading_review.prepare_revision(path, content, review_sha256=checksum, evidence=evidence)
        reading_review.save_revision(path, revision, provider='codex')

    for path in (target, other):
        text = read_review_inputs(path)['transcript'][1]['text']
        decision = dict(status='completed', classification='recipe', visibility='visible', tags=[],
                        confidence=.99, reason='原片有独立菜名和连续操作', evidence=[dict(text=text)],
                        item_checks=[dict(id=k + ':0', reason=f'字幕“{text}”可核对。', verdict='supported')
                                     for k in ('ingredients', 'steps')])
        ai_review.review_recipe(path, prepared=ai_review.prepare_review(path, decision))

    with pytest.raises(ValueError, match='超出本菜'):
        playback_stills.sample(ctx, target, [2.1], media_batch=batch)
    with pytest.raises(ValueError, match='先独立整理'):
        sample([2.1], cut)
    with pytest.raises(ValueError, match='唯一'):
        sample([0], dict(intro, name='青菜'))
    with pytest.raises(ValueError, match='未分配'):
        sample([0], dict(intro, end_index=7))
    with pytest.raises(ValueError, match='两次点名'):
        sample([1.4], dict(cut, start_index=3))
    with pytest.raises(ValueError, match='画面位置'):
        playback_stills.cite(target, sample([0], intro), [dict(index=0, text='香菜')])
    base = dict(title='炒青菜', ingredients=[['青菜', '', [1]]], steps=[['炒制', '青菜下锅炒。', [1]]],
                seasonings=[], questions=[])
    revise(other, dict(base, steps=[['炒制', '青菜下锅炒，调小火。', [1, 2]]]))
    with pytest.raises(ValueError, match='仍引用'):
        sample([2.1], cut)
    revise(other, base)
    candidates = sample([0], intro)
    candidates['candidates'].extend(sample([2.1, 2.3], cut)['candidates'])
    evidence = playback_stills.cite(target, candidates, [dict(index=0, text='葱花'), dict(index=1, text='调小火'),
                                                        dict(index=2, text='切回装鸡蛋的锅', observation=True)])
    content = dict(title='炒鸡蛋', ingredients=[['鸡蛋', '', [1]], ['葱花', '', [4]]],
                   steps=[['炒制', '鸡蛋下锅炒，调小火。', [1, 2, 5, 6]]], seasonings=[], questions=[])
    with pytest.raises(ValueError, match='切回镜头'):
        revise(target, dict(content, steps=[['炒制', '鸡蛋下锅炒，调小火。', [1, 5]]]), evidence)
    with pytest.raises(ValueError, match='仅用于'):
        revise(target, dict(content, steps=[['炒制', '加入葱花。', [4]]]), evidence)
    with pytest.raises(ValueError, match='明确名称'):
        revise(target, dict(content, ingredients=[['香菜', '', [4]]]), evidence)
    revise(target, content, evidence)
    reading = reading_review.load_reading(target)
    assert reading['steps'] == content['steps']
    document = reading_review.reading_document(target, read_json(target / 'recipe.json'), get_review_state(target))
    assert '切回本菜' in document['steps'][0]['evidence']
    assert '同片食材介绍' in document['ingredients'][1]['evidence']
    assert other / 'recipe.ai-review.json' in reading_review.reading_dependencies(target, get_review_state(target))
    assert {p: p.read_bytes() for p in before} == before
    donor = read_json(other / 'source.json')
    atomic_write_json(other / 'source.json', dict(donor, creator_uid='elsewhere'))
    assert reading_review.load_reading(target) is None
    atomic_write_json(other / 'source.json', donor)
    assert reading_review.load_reading(target) is not None
    revise(other, dict(base, title='青菜小炒'))
    assert reading_review.load_reading(target) is None


def test_supplement_is_disjoint_and_preserves_existing_dishes(raw):
    ctx, folder, batch = raw
    # Two short sections leave an unassigned second between them.
    original = source_recovery.prepare_recovery(
        ctx, folder, [dish('鸡蛋', 0), dish('青菜', 2)], media_batch=batch,
        captions=[[0, '炒鸡蛋'], [1, '鸡蛋下锅炒'], [4, '炒青菜'], [5, '青菜下锅炒']])
    anchor = run(ctx, original)
    before = {p: p.read_bytes() for p in anchor.rglob('*') if p.is_file()}
    captions = [[2, '炒花螺'], [3, '花螺下锅炒']]
    with pytest.raises(ValueError, match='重复'):
        source_recovery.prepare_recovery(ctx, anchor, [dish('花螺', 0)], captions=captions, media_batch=batch)
    with pytest.raises(ValueError, match='画面字幕'):
        source_recovery.prepare_recovery(ctx, anchor, [dish('花螺', 0)], media_batch=batch, supplement=True)
    with pytest.raises(ValueError, match='重复'):
        source_recovery.prepare_recovery(ctx, anchor, [dish('鸡蛋', 0)], media_batch=batch, supplement=True,
                                         captions=captions)
    with pytest.raises(ValueError, match='重叠'):
        source_recovery.prepare_recovery(ctx, anchor, [dish('花螺', 0)], media_batch=batch, supplement=True,
                                         captions=[[1, '炒花螺'], [2, '花螺下锅炒']])
    supplemental = source_recovery.prepare_recovery(
        ctx, anchor, [dish('花螺', 0)], media_batch=batch, captions=captions, supplement=True)
    new = run(ctx, supplemental)
    assert new != anchor and new.parent == anchor.parent
    assert read_json(new / 'recipe.json')['title'] == '炒花螺'
    assert run(ctx, supplemental) == new
    assert before == {p: p.read_bytes() for p in anchor.rglob('*') if p.is_file()}
    assert ctx.store.index_recipes()['indexed'] == 4
    atomic_write_json(next(anchor.glob('dishes/*/recipe.json')).parent / 'recipe.review.json', {'status': 'edited'})
    with pytest.raises(ValueError, match='变化'):
        source_recovery.recover(ctx, 'a' * 32, supplemental)
