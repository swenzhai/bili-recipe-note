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
    entry = source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch)
    atomic_write_json(folder / 'transcript.json', [{**row, 'text': row['text'] + '。'} for row in LINES])
    with pytest.raises(ValueError, match='变化'):
        source_recovery.recover(ctx, 'b' * 32, entry)
    atomic_write_json(folder / 'recipe.ai-review.json', {'visibility_override': 'hidden'})
    with pytest.raises(ValueError, match='决定'):
        source_recovery.prepare_recovery(ctx, folder, [dish('鸡蛋', 0)], media_batch=batch)
