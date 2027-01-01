import io
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import av
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from bili_recipe_notes import admin_settings, ai_review, ai_review_runner, frame_review, frame_selection_service
from bili_recipe_notes import book_evidence, dish_info, index_checkpoint, reading_review, step_media
from bili_recipe_notes.admin_common import AdminContext
from bili_recipe_notes.cover_policy import automatic_cover
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.frame_notes import book_caption, display_frame_notes
from bili_recipe_notes.mobile_api import create_app
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.review_policy import get_review_state, list_review_history, load_ai_review, set_ai_review_visibility
from bili_recipe_notes.storage import atomic_write_json, read_json
from test_ai_review import answer, mock_answer
from test_ai_review_runner import launch_without_worker


@pytest.fixture
def kitchen(tmp_path, monkeypatch):
    monkeypatch.setenv('BILI_RECIPE_DATA_DIR', str(tmp_path / 'data'))
    store = MobileSyncStore(tmp_path)
    folder = store.out_dir / 'author/dish'
    atomic_write_json(folder / 'recipe.json', {
        'title': '炒鸡蛋', 'source_url': 'https://www.bilibili.com/video/BV13p411d7oQ',
        'ingredients': [{'name': '鸡蛋'}], 'source_time_ranges': [{'start': 1, 'end': 3}],
        'steps': [{'title': '炒制', 'action': '下锅炒', 'start_time': 1, 'end_time': 3}],
    })
    atomic_write_json(folder / 'transcript.json', [{'text': '把鸡蛋下锅炒', 'start': 1, 'end': 3}])
    video = folder / 'media/video.mkv'
    video.parent.mkdir()
    with av.open(str(video), 'w') as container:
        stream = container.add_stream('ffv1', rate=10)
        stream.width, stream.height, stream.pix_fmt = 80, 64, 'bgr0'
        for index in range(40):
            frame = av.VideoFrame.from_image(Image.new('RGB', (80, 64), (index * 6, 20, 30)))
            frame.pts = index
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    assert store.index_recipes()['indexed'] == 1
    return AdminContext(store, None), folder, store.list_recipes()[0]['id']


def stage_frames(ctx, identities, interval=None, **kwargs):
    operation = step_media.start_step_media_batch(ctx, identities, interval=interval, **kwargs)
    path = ctx.store.database_path.parent / 'admin-operations' / (operation['id'] + '.json')
    admin_settings._RUNNING[str(path)].join(20)
    return admin_settings.get_settings_operation(ctx, operation['id'])


def test_playback_preview_streams_only_verified_source_without_writing(kitchen, monkeypatch):
    from bili_recipe_notes import downloader
    ctx, folder, _ = kitchen
    video = folder / 'media/video.mkv'
    before = {p: file_sha256(p) for p in ctx.root.rglob('*') if p.is_file()}
    key = 'BV13p411d7oQ'
    remote = 'https://cdn.bilivideo.com/video.m4s?signed=private'
    info = {'id': key, 'formats': [dict(width=720, height=480, url=remote, ext='mp4', vcodec='avc1.640028')]}
    monkeypatch.setattr(downloader, 'fetch_video_info', lambda *a, **kw: info)
    original = av.open

    def read_stream(path, **kwargs):
        assert path == remote and kwargs['format'] == 'mov'
        assert kwargs['options']['tls_verify'] == '1'
        assert 'cookie' not in str(kwargs).lower()
        return original(str(video))

    monkeypatch.setattr(av, 'open', read_stream)
    with step_media.preview_source_frames(ctx, key, [2, 1, 1], width=160, columns=2) as preview:
        assert preview.size == (320, 180)
        assert preview.getpixel((80, 80))[0] < preview.getpixel((240, 80))[0]
    with pytest.raises(ValueError, match='定位'):
        step_media.preview_source_frames(ctx, key, [1, 6])
    assert before == {p: file_sha256(p) for p in ctx.root.rglob('*') if p.is_file()}
    for timestamps in ([], [float('nan')], [-1], [True], list(range(49))):
        with pytest.raises(ValueError, match='时间'):
            step_media.preview_source_frames(ctx, key, timestamps)
    info['id'] = 'BV13p411d7oZ'
    with pytest.raises(ValueError, match='不一致'):
        step_media.preview_source_frames(ctx, key, [1])
    info['id'] = key
    info['formats'][0]['url'] = 'https://bilivideo.com.invalid/a.mp4'
    with pytest.raises(ValueError, match='播放格式'):
        step_media.preview_source_frames(ctx, key, [1])


def test_unit_checks_bind_exact_transcript_row_and_version(kitchen, monkeypatch, launch_without_worker, authorize_client):
    ctx, folder, identity = kitchen
    original = folder / 'transcript.json'
    source = {'bvid': 'BV13p411d7oQ', 'uploader': '示范厨房'}
    atomic_write_json(folder / 'source.json', source)
    lines = [{'text': '桂皮大约五色', 'start': 1, 'end': 1.5},
             {'text': '至少腌三小一上', 'start': 1.5, 'end': 2},
             {'text': '拌匀', 'start': 2, 'end': 3}]
    atomic_write_json(original, lines)
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    review = folder / 'recipe.ai-review.json'
    before = load_ai_review(folder)
    originals = {p: p.read_bytes() for p in folder.glob('*.json') if p != review}
    content = {'title': '腌料', 'ingredients': [], 'seasonings': [['桂皮', '五克', [0]]],
               'steps': [['腌制', '至少腌三小时', [1]], ['搅拌', '拌匀', [2]]], 'questions': []}
    basis = {**source, 'url': 'https://www.youtube.com/watch?v=abcdefghijk', 'row': 0}
    spice = {**basis, 'section': 'seasonings', 'line': 0, 'heard': '五色', 'amount': '五克', 'quote': '5克桂皮'}
    duration = {**basis, 'section': 'steps', 'line': 1, 'heard': '三小一上', 'amount': '三小时', 'quote': '醃制3小時'}

    def prepare(units, dish=content):
        return reading_review.prepare_revision(folder, dish, review_sha256=file_sha256(review), checked_units=units)

    with pytest.raises(ValueError, match='参数'):
        prepare(None)
    with pytest.raises(ValueError, match='参数'):
        reading_review._validate({**content, 'checked_units': [duration]}, lines)
    for bad in [{'uploader': '另一位'}, {'bvid': 'BV13p411d7oR'}, {'url': 'https://example.org/'},
                {'line': 1}, {'row': True}, {'line': False}, {'section': 'other'}, {'row': -1},
                {'amount': '5克'}, {'heard': '五'}, {'quote': '15克桂皮'}, {'quote': '0.5克桂皮'},
                {'quote': '1/5克'}, {'quote': '十五克'}, {'quote': '5斤桂皮'}, {'quote': ''}, {'extra': 1}]:
        with pytest.raises(ValueError, match='校读|单位'):
            prepare([{**spice, **bad}, duration])
    with pytest.raises(ValueError, match='重复'):
        prepare([spice, spice, duration])
    unrelated = deepcopy(content)
    unrelated['steps'][1] = ['另一步', '拌匀三小时', [1, 2]]
    with pytest.raises(ValueError, match='参数'):
        prepare([spice, duration], unrelated)
    # The corroborating quote cannot supply another quantity or an unrelated temperature.
    other = deepcopy(content)
    other['steps'][0][1] += '，再加热到80度'
    with pytest.raises(ValueError, match='参数'):
        prepare([spice, {**duration, 'quote': '腌3小时，80度'}], other)
    revision = prepare([spice, duration])
    for field in ('quote', 'sha256'):
        changed = deepcopy(revision)
        changed['checked_units'][0][field] += 'x'
        with pytest.raises(ValueError, match='引用'):
            reading_review.save_revision(folder, changed, provider='codex')
    assert load_ai_review(folder) == before
    task = ai_review_runner.start_ai_review_batch(ctx.root, only_pending=False, reading=True,
                                                 reading_revisions={folder: revision})
    result = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert result['completed'] == 1, result
    saved = load_ai_review(folder)
    assert all(saved[key] == value for key, value in before.items())
    assert list_review_history(folder)[0]['review'] == before
    assert all(p.read_bytes() == data for p, data in originals.items())
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1
    mobile = ctx.store.recipe_details([identity])[0]
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        detail = client.get(f'/api/admin/v1/recipes/{identity}').json()
        for doc in (mobile, detail['reading_recipe']):
            assert doc['seasonings'][0]['amount'] == '五克'
            assert '桂皮大约五色' in doc['seasonings'][0]['evidence']
            step = doc['steps'][0]
            assert step['start_time'] == 1.5 and '三小时' in step['action']
            assert all(s in step['evidence'] for s in ['至少腌三小一上', 'AI 校读', '1.5秒', duration['url']])
            assert 'AI 校读' not in doc['steps'][1]['evidence']
    damaged = deepcopy(saved)
    damaged['reading_suggestion']['content']['seasonings'][0][0] = '另一种香料'
    atomic_write_json(review, damaged)
    assert not reading_review.load_reading(folder)
    ctx.store.index_recipes(pending_only=True)
    assert ctx.store.recipe_details([identity])[0]['steps'][0]['action'] == '下锅炒'
    atomic_write_json(review, saved)
    ctx.store.index_recipes(pending_only=True)
    assert ctx.store.recipe_details([identity])[0]['steps'] == mobile['steps']
    atomic_write_json(original, [{**lines[0], 'text': '桂皮十五色'}, *lines[1:]])
    assert not reading_review.load_reading(folder)


def test_context_from_recap_keeps_step_times_original_and_supplement(
        kitchen, monkeypatch, launch_without_worker):
    ctx, folder, identity = kitchen
    recipe = read_json(folder / 'recipe.json')
    photo = folder / 'pan.jpg'
    Image.new('RGB', (32, 32), 'red').save(photo)
    recipe['steps'][0].update(screenshot_path=photo.name, screenshot_time=2.1)
    atomic_write_json(folder / 'recipe.json', recipe)
    cues = [{'text': '把鸡蛋搅匀', 'start': 1, 'end': 1.8},
            {'text': '鸡蛋下锅炒', 'start': 1.8, 'end': 2.5},
            {'text': '打蛋时加少许盐', 'start': 2.5, 'end': 3}]
    atomic_write_json(folder / 'transcript.json', cues)
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    review = folder / 'recipe.ai-review.json'
    content = {'title': '炒鸡蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['打蛋', '把鸡蛋搅匀', [0]], ['炒蛋', '鸡蛋下锅炒', [1]]]}
    before = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review))
    previous = reading_review.save_revision(folder, before, provider='codex')
    info = dish_info.generate_dish_info(folder, prepared=dish_info.prepare_dish_info(
        folder, summary='鸡蛋炒制。', method='把鸡蛋下锅炒。'))
    ctx.store.index_recipes()
    operation = stage_frames(ctx, [identity], interval=0.5)
    frame, = step_media.publish_steps(ctx, operation['id'], identity, {0: 1})
    images = {0: frame['sha256']}
    originals = {p: p.read_bytes() for p in [folder / 'recipe.json', folder / 'transcript.json', photo,
                 folder / '.step-media/steps.json', step_media.image_path(folder, frame['sha256'])]}
    revised = deepcopy(content)
    revised['steps'][0] = ['打蛋', '加少许盐把鸡蛋搅匀', [0, 2]]

    def prepare(keep, dish=revised, **options):
        return reading_review.prepare_revision(folder, dish, review_sha256=file_sha256(review),
                                               keep_step_times=keep, **options)

    with pytest.raises(ValueError, match='原有配图'):
        prepare(None, checked_images=images)
    for bad in [[], [False], [-1], [2], [1], [0, 0], '0']:
        with pytest.raises(ValueError, match='步骤'):
            prepare(bad)
    with pytest.raises(ValueError, match='步骤'):
        prepare([0], {**revised, 'steps': [['打蛋', '加盐', [2]]]})
    with pytest.raises(ValueError, match='参数'):
        prepare([0], {**revised, 'steps': [['打蛋', '打蛋10分钟', [0, 2]]]})
    for invalid in [None, [], [{'step': False, 'refs': [0]}], [{'step': 0, 'refs': [True]}], [None]]:
        with pytest.raises(ValueError):
            reading_review.save_revision(folder, {**prepare([0]), 'checked_timing': invalid}, provider='codex')
    forged = prepare([0])
    forged['checked_timing'] = [reading_review._timing_row({**revised, 'lines': cues}, 0, [2])]
    with pytest.raises(ValueError, match='原整理稿'):
        reading_review.save_revision(folder, forged, provider='codex')
    assert load_ai_review(folder) == previous
    revision = prepare([0], checked_images=images, checked_info=info)
    task = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, reading_revisions={folder: revision},
                                                 only_pending=False)
    done = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert done['completed'] == 1, done
    saved = load_ai_review(folder)
    assert saved['visibility_override'] == 'visible'
    assert dish_info.load_dish_info(folder) == info
    assert reading_review.save_revision(folder, revision, provider='codex') == saved
    assert list_review_history(folder)[0]['review'] == previous
    assert all(p.read_bytes() == old for p, old in originals.items())
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1
    first, second = ctx.store.recipe_details([identity])[0]['steps']
    assert first['image_sha256'] == images[0] and second['image_sha256'] == file_sha256(photo)
    assert (first['start_time'], first['end_time']) == (1, 1.8)
    assert cues[2]['text'] in first['evidence']
    assert prepare([0])['checked_timing'] == revision['checked_timing']
    cues[2]['text'] = '片尾内容变了'
    atomic_write_json(folder / 'transcript.json', cues)
    assert reading_review.load_reading(folder) is None
    ctx.store.index_recipes(pending_only=True)
    assert len(ctx.store.recipe_details([identity])[0]['steps']) == 1


def test_inspected_screenshot_follows_its_cue_in_menu_without_replacing_other_images(
        kitchen, monkeypatch, launch_without_worker):
    ctx, folder, identity = kitchen
    recipe = read_json(folder / 'recipe.json')
    image = folder / 'step.jpg'
    Image.new('RGB', (32, 32), 'yellow').save(image)
    recipe['steps'][0].update(screenshot_path=image.name, screenshot_time=1.8)
    atomic_write_json(folder / 'recipe.json', recipe)
    atomic_write_json(folder / 'transcript.json', [
        {'text': '打鸡蛋，加少许盐', 'start': 1, 'end': 1.5},
        {'text': '鸡蛋下锅炒', 'start': 1.5, 'end': 2},
        {'text': '炒熟出锅', 'start': 2, 'end': 2.5},
        {'text': '打蛋时要搅匀', 'start': 2.5, 'end': 3},
    ])
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    review = folder / 'recipe.ai-review.json'
    content = {'title': '炒蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['打蛋', '打蛋搅匀', [0, 3]], ['炒蛋', '鸡蛋下锅炒', [1]], ['出锅', '炒熟出锅', [2]]]}
    before = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review))
    initial = reading_review.save_revision(folder, before, provider='codex')
    ctx.store.index_recipes()
    original = {p: p.read_bytes() for p in [image, folder / 'recipe.json', folder / 'transcript.json']}
    digest = file_sha256(image)

    def menu():
        return [s.get('image_sha256') for s in ctx.store.recipe_details([identity])[0]['steps']]

    def prepare(choices):
        return reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review),
                                               checked_placements=choices)

    assert menu() == [digest, None, None]
    for bad in [{2: (0, digest)}, {1: (0, 'a' * 64)}, {1: (True, digest)}, {True: (0, digest)}, {},
                {1: (0, digest), 2: (0, digest)}, {0: (0, digest)}]:
        with pytest.raises(ValueError):
            prepare(bad)
    placement = prepare({1: (0, digest)})
    manifest = folder / '.step-media/steps.json'
    atomic_write_json(manifest, {'images': [{'step': 1}]})
    with pytest.raises(ValueError, match='冲突'):
        reading_review.save_revision(folder, placement, provider='codex')
    manifest.unlink()
    changed = deepcopy(placement)
    changed['content']['steps'][1][1] = '炒鸡蛋'
    with pytest.raises(ValueError, match='已改变'):
        reading_review.save_revision(folder, changed, provider='codex')
    image.write_bytes(b'changed')
    with pytest.raises(ValueError, match='截图'):
        reading_review.save_revision(folder, placement, provider='codex')
    image.write_bytes(original[image])
    assert load_ai_review(folder) == initial
    task = ai_review_runner.start_ai_review_batch(ctx.root, only_pending=False, reading=True,
                                                 reading_revisions={folder: placement})
    result = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert result['completed'] == 1
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1
    assert menu() == [None, digest, None]
    assert load_ai_review(folder)['visibility_override'] == 'visible'
    assert list_review_history(folder)[0]['review'] == initial
    assert reading_review.save_revision(folder, placement, provider='codex') == load_ai_review(folder)
    assert all(p.read_bytes() == v for p, v in original.items())
    image.write_bytes(b'new')
    ctx.store.index_recipes()
    assert menu() == [file_sha256(image), None, None]
    image.write_bytes(original[image])
    ctx.store.index_recipes()
    assert menu() == [None, digest, None]


@pytest.mark.parametrize('timestamp', [None, 2.9])
def test_checked_original_outside_timed_cues_requires_its_own_citation(
        kitchen, monkeypatch, launch_without_worker, authorize_client, timestamp):
    ctx, folder, identity = kitchen
    path = folder / 'recipe.json'
    recipe = read_json(path)
    if timestamp is None:
        recipe.pop('source_time_ranges')
    image = folder / 'egg.jpg'
    Image.new('RGB', (44, 32), 'yellow').save(image)
    recipe['steps'][0].update(screenshot_path=image.name, screenshot_time=timestamp)
    atomic_write_json(path, recipe)
    transcript = folder / 'transcript.json'
    atomic_write_json(transcript, [{'text': '准备鸡蛋', 'start': 1, 'end': 1.5},
                                   {'text': '把鸡蛋下锅炒', 'start': 1.5, 'end': 2}])
    original = {p: p.read_bytes() for p in (path, image, transcript)}
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    before = load_ai_review(folder)
    digest = file_sha256(image)
    frame = reading_review.original_observation(folder, 0, sha256=digest, text='锅中可见炒蛋')
    content = {'title': '炒鸡蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['备料', '准备鸡蛋', [0]], ['炒制', '把鸡蛋下锅炒', [1, 2]]]}
    evidence = {'fingerprint': get_review_state(folder)['content_fingerprint'], 'frames': [frame]}

    def prepare(choices, rows=content):
        return reading_review.prepare_revision(
            folder, rows, review_sha256=file_sha256(folder / 'recipe.ai-review.json'),
            checked_placements=choices, evidence=evidence)

    with pytest.raises(ValueError, match='直接引用'):
        prepare({0: (0, digest)})
    repeated = deepcopy(content)
    repeated['steps'][0][2].append(2)
    with pytest.raises(ValueError, match='重复'):
        prepare({0: (0, digest), 1: (0, digest)}, repeated)
    placement = prepare({1: (0, digest)})
    manifest = folder / '.step-media/steps.json'
    atomic_write_json(manifest, {'images': [{'step': 1}]})
    with pytest.raises(ValueError, match='冲突'):
        reading_review.save_revision(folder, placement, provider='codex')
    manifest.unlink()
    assert load_ai_review(folder) == before
    task = ai_review_runner.start_ai_review_batch(ctx.root, only_pending=False, reading=True,
                                                 reading_revisions={folder: placement})
    result = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert result['completed'] == 1
    assert all(p.read_bytes() == value for p, value in original.items())
    assert list_review_history(folder)[0]['review'] == before
    assert load_ai_review(folder)['visibility_override'] == 'visible'
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1

    def menu():
        return [s.get('image_sha256') for s in ctx.store.recipe_details([identity])[0]['steps']]

    assert menu() == [None, digest]
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        data = client.get(f'/api/admin/v1/recipes/{identity}').json()
        first, second = data['reading_recipe']['steps']
        assert 'screenshot_path' not in first
        assert second['original_step_index'] == 0 and second['screenshot_time'] == timestamp
        assert (second['start_time'], second['end_time']) == (1.5, 2)
        assert client.get(data['reading_sources'][0]['url']).content == original[image]
    for valid in (False, True):
        image.write_bytes(original[image] if valid else b'changed')
        assert not ctx.store.scheduled_index(datetime.now().astimezone())['errors']
        assert bool(reading_review.load_reading(folder)) is valid
        assert menu() == ([None, digest] if valid else [file_sha256(image)])
        assert get_review_state(folder)['needs_confirmation']


def test_reviewed_supplements_pin_one_frame_to_its_cited_step_in_menu_and_admin(
        kitchen, monkeypatch, launch_without_worker, authorize_client):
    ctx, folder, identity = kitchen
    atomic_write_json(folder / 'transcript.json', [
        {'text': '把鸡蛋搅匀', 'start': 1, 'end': 1.5},
        {'text': '下锅炒', 'start': 1.5, 'end': 2.5},
        {'text': '搅匀再出锅', 'start': 2.5, 'end': 3},
    ])
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    review = folder / 'recipe.ai-review.json'
    content = {'title': '炒蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['搅匀', '把鸡蛋搅匀', [0, 2]], ['炒蛋', '下锅炒', [1]],
                         ['出锅', '搅匀再出锅', [0, 2]], ['提示', '鸡蛋要搅匀', [0, 2]]]}
    initial = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review))
    before = reading_review.save_revision(folder, initial, provider='codex')
    ctx.store.index_recipes()
    operation = stage_frames(ctx, [identity], interval=0.5)
    frames = step_media.publish_steps(ctx, operation['id'], identity, {0: 2, 2: 2, 3: 0})
    checked = {v['step']: v['sha256'] for v in frames}
    assert checked[0] == checked[2] != checked[3]
    manifest = folder / '.step-media/steps.json'
    original = {p: p.read_bytes() for p in [manifest, folder / 'recipe.json', folder / 'transcript.json',
                                           *(step_media.image_path(folder, h) for h in checked.values())]}

    def prepare(moves, images=checked):
        return reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review),
                                               checked_images=images, checked_supplements=moves)

    for moves in [{}, {False: 1}, {0: True}, {0: 0}, {0: 4}, {5: 0}, {0: 2}, {3: 2}]:
        with pytest.raises(ValueError):
            prepare(moves)
    with pytest.raises(ValueError, match='完整步骤图'):
        prepare({0: 1}, None)
    candidate = prepare({0: 1, 2: 1})
    changed = deepcopy(candidate)
    changed['checked_supplements']['moves'].pop()
    with pytest.raises(ValueError, match='对应关系'):
        reading_review.save_revision(folder, changed, provider='codex')
    changed = deepcopy(candidate)
    changed['content']['steps'][0][2].insert(1, 1)
    with pytest.raises(ValueError, match='对应关系'):
        reading_review.save_revision(folder, changed, provider='codex')
    assert load_ai_review(folder) == before
    task = ai_review_runner.start_ai_review_batch(ctx.root, only_pending=False, reading=True,
                                                 reading_revisions={folder: candidate})
    batch = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert batch['completed'] == 1
    assert list_review_history(folder)[0]['review'] == before
    assert load_ai_review(folder)['visibility_override'] == 'visible'
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1

    def menu():
        return [s.get('image_sha256') for s in ctx.store.recipe_details([identity])[0]['steps']]

    assert menu() == [None, checked[0], None, checked[3]]
    assert set(step_media.verified_images(folder, *step_media._document(ctx, folder))) == set(checked)
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        client.headers.update({'X-Admin-Request': '1'})
        root = f'/api/admin/v1/recipes/{identity}'
        data = client.get(root).json()
        urls = {image['index']: image['url'] for image in data['supplemental_images']}
        assert set(urls) == {1, 3}
        assert client.get(urls[1]).content == original[step_media.image_path(folder, checked[0])]
        assert client.get(root + '/media/supplement-0').status_code == 404
    assert all(p.read_bytes() == content for p, content in original.items())
    changed = read_json(manifest)
    changed['images'][0]['pts'] += 1
    atomic_write_json(manifest, changed)
    ctx.store.index_recipes()
    assert menu() == [checked[0], None, checked[2], checked[3]]
    with pytest.raises(ValueError, match='覆盖'):
        prepare({0: 1, 2: 1})
    manifest.write_bytes(original[manifest])
    ctx.store.index_recipes()
    assert menu() == [None, checked[0], None, checked[3]]
    photo = step_media.image_path(folder, checked[0])
    photo.write_bytes(b'broken')
    ctx.store.index_recipes()
    assert menu() == [None, None, None, checked[3]]
    photo.write_bytes(original[photo])
    ctx.store.index_recipes()
    assert menu() == [None, checked[0], None, checked[3]]


@pytest.mark.parametrize('original', [False, True])
def test_explicit_multi_frame_step_keeps_every_image_and_expires_safely(
        kitchen, monkeypatch, authorize_client, launch_without_worker, original):
    from bili_recipe_notes.web_export import build_web_library_payload

    ctx, folder, identity = kitchen
    photo = folder / 'media/original.jpg'
    if original:
        recipe = read_json(folder / 'recipe.json')
        Image.new('RGB', (80, 64), 'green').save(photo)
        recipe['steps'][0].update(screenshot_path='media/original.jpg', screenshot_time=1.3)
        atomic_write_json(folder / 'recipe.json', recipe)
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    review = folder / 'recipe.ai-review.json'
    content = {'title': '炒蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['下锅', '把鸡蛋下锅', [0]], ['炒制', '炒鸡蛋', [0]], ['提示', '鸡蛋下锅炒', [0]]]}
    initial = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review))
    reading_review.save_revision(folder, initial, provider='codex')
    ctx.store.index_recipes()
    operation = stage_frames(ctx, [identity], interval=.5)
    frames = step_media.publish_steps(ctx, operation['id'], identity, {1: 2, 2: 0})
    checked = {v['step']: v['sha256'] for v in frames}
    paths = [folder / '.step-media/steps.json', folder / 'recipe.json', folder / 'transcript.json',
             *(step_media.image_path(folder, h) for h in checked.values())]
    before = {p: p.read_bytes() for p in paths}
    moves = {1: 0, 2: 0} if original else {1: 2}
    dest = 0 if original else 2

    def prepare(grouped):
        return reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review),
                                               checked_images=checked, checked_supplements=moves,
                                               grouped_steps=grouped)

    for invalid in (None, [], [dest, dest], [True], [1], ['2']):
        with pytest.raises(ValueError):
            prepare(invalid)
    prepared = prepare([dest])
    tampered = deepcopy(prepared)
    tampered['checked_supplements']['together'] = []
    with pytest.raises(ValueError):
        reading_review.save_revision(folder, tampered, provider='codex')
    batch = ai_review_runner.start_ai_review_batch(ctx.root, only_pending=False, reading=True,
                                                  reading_revisions={folder: prepared})
    assert ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])['completed'] == 1
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1

    def assets():
        result = ctx.store.recipe_details([identity])[0]
        return [(v['step_index'], v['sha256']) for v in result['assets'] if v['kind'] == 'recipe_image']

    expected = ([(dest, file_sha256(photo))] if original else []) + [(dest, checked[2]), (dest, checked[1])]
    assert assets() == expected
    assert ctx.store.recipe_details([identity])[0]['steps'][dest]['image_sha256'] == expected[0][1]
    for mode, size in [('all', len(expected)), ('first', 1), ('none', 0)]:
        export = build_web_library_payload(ctx.store, image_mode=mode)
        assert len(export['assets']) == size
        assert len(export['recipes'][0]['assets']) == size
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        client.headers.update({'X-Admin-Request': '1'})
        root = f'/api/admin/v1/recipes/{identity}'
        records = client.get(root).json()['supplemental_images']
        assert [(v['index'], v['sha256']) for v in records] == expected[-2:]
        for v in records:
            assert client.get(v['url']).content == before[step_media.image_path(folder, v['sha256'])]
        assert client.get(root + f'/media/supplement-{dest}-2').status_code == 404
    assert all(p.read_bytes() == v for p, v in before.items())
    changed = photo if original else step_media.image_path(folder, checked[2])
    previous = changed.read_bytes()
    Image.new('RGB', (80, 64), 'blue').save(changed)
    ctx.store.index_recipes()
    assert assets() == ([(0, file_sha256(photo)), (1, checked[1]), (2, checked[2])]
                        if original else [(1, checked[1])])
    changed.write_bytes(previous)
    ctx.store.index_recipes()
    assert assets() == expected


def test_staged_raw_video_bound_to_source_and_reusable_by_selector(kitchen, monkeypatch):
    import shutil
    ctx, folder, _ = kitchen
    url = 'https://www.bilibili.com/video/BV13p411d7oQ'
    source = folder / 'media/video.mkv'
    monkeypatch.setattr(step_media, 'download_cover_video',
                        lambda url, stage, **kw: shutil.copyfile(source, stage / 'source.mkv'))
    operation = step_media.start_source_media_batch(ctx, [url, url], interval=.5)
    batch = operation['id']
    admin_settings._RUNNING[str(ctx.store.database_path.parent / 'admin-operations' / (batch + '.json'))].join(20)
    state = admin_settings.get_settings_operation(ctx, batch)
    assert state['status'] == 'completed' and state['total'] == 1, state
    assert step_media.contact_sheet(ctx, batch, url).width
    path = step_media.source_video(ctx, batch, url)
    assert path.read_bytes() == source.read_bytes()
    identity = ctx.store.list_recipes()[0]['id']
    atomic_write_json(folder / 'source.json', {'source_url': url, 'video_sha256': '0' * 64})
    with pytest.raises(ValueError, match='原片'):
        step_media.retain_captions(ctx, batch, identity, [(2, '鸡蛋两个')], source_media=True)
    atomic_write_json(folder / 'source.json', {'source_url': url, 'video_sha256': file_sha256(path)})
    with pytest.raises(ValueError, match='画面字幕无效'):
        step_media.retain_captions(ctx, batch, identity, [(0, '鸡蛋两个')], source_media=True)
    saved = step_media.retain_captions(ctx, batch, identity, [(2, '鸡蛋两个')], source_media=True)
    assert saved['frames'][0]['time'] == 1
    step_media.prepare_source_media(ctx, 'c' * 32, url, media_batch=batch, interval=.25)
    assert step_media.source_video(ctx, 'c' * 32, url).samefile(path)
    assert len(step_media.candidates(ctx, 'c' * 32, url)[1]['frames']) == 16
    step_media.discard_candidates(ctx, 'c' * 32, url)
    review = 'a' * 32
    key = frame_selection_service._locations(ctx.root, folder)[-1]
    stage = frame_review._stage(key, review, ctx.store.project_root)

    def prepare():
        return frame_review.prepare(ctx, review, folder, media_batch=batch, interval=1, top_k=2, fine_limit=4,
                                    fine_fps=5, coarse_limit=8,
                                    requirement=frame_selection_service.frame_selection.DEFAULT_REQUIREMENT)

    # A checkout without the optional private selector must report the missing dependency,
    # never fabricate a successful sample. Installed selectors must complete real sampling.
    module = Path(frame_review.__file__).resolve().parents[1] / 'external/video-frame-choose/video_frame_choose'
    if module.is_dir():
        assert prepare()['count'] > 0
        with frame_review.staged_video(ctx, folder, review) as reused:
            assert reused.samefile(path)
    else:
        with pytest.raises(frame_selection_service.FrameSelectionConfigurationError, match='请安装视频选帧子模块'):
            prepare()
        assert not (stage / 'index.json').exists()
    assert (stage / 'download' / path.name).samefile(path)
    path.write_bytes(b'changed')
    with pytest.raises(ValueError, match='原片'):
        step_media.source_video(ctx, batch, url)
    frame_review.discard(ctx, review, identity)
    assert not stage.exists() and path.exists()
    step_media.discard_candidates(ctx, batch, url)
    assert not path.exists() and source.exists()


def test_queue_captures_verified_frames_in_range_and_continues_after_error(kitchen):
    ctx, folder, identity = kitchen
    before = {path: path.read_bytes() for path in folder.rglob('*') if path.is_file()}
    operation = stage_frames(ctx, ['unknown', identity, identity])
    assert [item['status'] for item in operation['items']] == ['failed', 'done'], operation
    stage, manifest = step_media.candidates(ctx, operation['id'], identity)
    assert 1 <= len(manifest['frames']) <= 5
    assert all(1 <= row['time'] < 3 and row['step'] == 0 for row in manifest['frames'])
    assert not list(stage.glob('*.mkv'))
    images = step_media.publish_steps(ctx, operation['id'], identity, {0: 0})
    assert all(path.read_bytes() == content for path, content in before.items())
    assert len(images) == 1
    step_media.discard_candidates(ctx, operation['id'], identity)
    assert not stage.exists()
    assert step_media.image_path(folder, images[0]['sha256']).exists()


def test_step_start_allows_one_float_rounding_unit_only():
    document = {'steps': [{'start_time': 183.00000000000003, 'end_time': 183.9}]}
    frame = {'pts': 123, 'time': 183.0, 'sha256': 'x'}
    step_media._check_step(document, 0, frame)
    for when in (182.99999999999997, 183.9, 184):
        with pytest.raises(ValueError, match='时间范围'):
            step_media._check_step(document, 0, {**frame, 'time': when})


@pytest.fixture
def book_source(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    monkeypatch.setenv('BILI_RECIPE_DATA_DIR', str(data))
    ctx = AdminContext(MobileSyncStore(tmp_path), None)
    folder = ctx.root / 'author/book'
    book = data / 'sources/book.pdf'
    book.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (120, 80), 'white').save(book, 'PDF')
    source = {'title': '面包', 'source_url': f'pdf://{book}#page=1', 'pdf_pages': {'start': 1, 'end': 1},
              'steps': [{'title': '烘焙', 'action': '烘烤。'}], 'ingredients': [{'name': '面粉'}]}
    atomic_write_json(folder / 'recipe.json', source)
    return ctx, folder, source


def test_local_page_evidence_is_read_only_and_expires_in_admin_and_menu(
        book_source, monkeypatch, launch_without_worker, authorize_client):
    ctx, folder, source = book_source
    book = ctx.store.project_root / 'data/sources/book.pdf'
    monkeypatch.setattr(index_checkpoint, 'fingerprint_is_stable', lambda _: True)
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    prior = load_ai_review(folder)
    assert ctx.store.index_recipes()['indexed'] == 1
    identity = ctx.store.list_recipes()[0]['id']
    original = (folder / 'recipe.json').read_bytes()
    pdf = book.read_bytes()
    frame = book_evidence.excerpt(folder, 1, pdf_sha256=file_sha256(book), crop=[0, 0, .5, .5],
                                  text='面粉100g，预热至191℃')
    review = file_sha256(folder / 'recipe.ai-review.json')
    evidence = {'fingerprint': get_review_state(folder)['content_fingerprint'], 'frames': [frame]}
    content = {'title': '小面包', 'ingredients': [['面粉', '100g', [0]]], 'seasonings': [],
               'steps': [['预热', '预热至191℃。', [0]]], 'questions': []}
    for invalid in (dict(text='面粉100g，预热至191℃后等待'), dict(scope={'start': 1, 'end': 2}),
                    dict(page=True), dict(scope={'start': True, 'end': 1}), dict(page=2),
                    dict(crop=[0, 0, .6, .5]), dict(observation=True),
                    dict(local_page='a' * 64), dict(pdf_sha256='1' * 64), dict(continuation_of='a' * 64)):
        with pytest.raises(ValueError):
            reading_review.prepare_revision(folder, content, review_sha256=review,
                                            evidence={**evidence, 'frames': [dict(frame, **invalid)]})
    revision = reading_review.prepare_revision(folder, content, review_sha256=review, evidence=evidence)
    book.write_bytes(b'changed')
    with pytest.raises(ValueError, match='原书'):
        reading_review.save_revision(folder, revision, provider='codex')
    assert load_ai_review(folder) == prior
    book.write_bytes(pdf)
    batch = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, only_pending=False,
                                                  reading_revisions={folder: revision})
    assert ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])['completed'] == 1
    assert list_review_history(folder)[0]['review'] == prior
    assert get_review_state(folder)['needs_confirmation'] and load_ai_review(folder)['visibility_override'] == 'visible'
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1

    def menu_title():
        assert not ctx.store.scheduled_index(datetime.now().astimezone())['errors']
        return ctx.store.recipe_details([identity])[0]['title']

    assert menu_title() == '小面包'
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        client.headers.update({'X-Admin-Request': '1'})
        root = f'/api/admin/v1/recipes/{identity}'
        row, = client.get(root).json()['reading_sources']
        assert row['kind'] == 'page' and row['page'] == 1 and row['used_by'] == ['面粉', '预热']
        url = row['url']
        response = client.get(url)
        assert response.headers['content-type'] == 'image/jpeg'
        with Image.open(io.BytesIO(response.content)) as image:
            assert image.size == (120, 80)
        assert client.get(root + '/media/page-' + '0' * 64).status_code == 404
        book.unlink()
        assert client.get(url).status_code == 404 and menu_title() == source['title']
        book.write_bytes(pdf)
        assert menu_title() == '小面包' and client.get(url).content == response.content
        book.write_bytes(pdf + b'changed')
        assert menu_title() == source['title'] and client.get(url).status_code == 404
        book.write_bytes(pdf)
        assert menu_title() == '小面包'
        outside = ctx.store.project_root / 'outside.pdf'
        book.rename(outside)
        book.symlink_to(outside)
        assert menu_title() == source['title'] and client.get(url).status_code == 404
        book.unlink()
        outside.rename(book)
        assert menu_title() == '小面包'
        assert not (folder / '.step-media').exists() and not (folder / 'transcript.json').exists()
        assert book.read_bytes() == pdf and (folder / 'recipe.json').read_bytes() == original
        atomic_write_json(folder / 'recipe.json', dict(source, pdf_pages={'start': 1, 'end': 2}))
        assert not reading_review.load_reading(folder) and client.get(url).status_code == 404


def test_read_only_continuation_requires_verified_end_and_tracks_next_entry(
        book_source, monkeypatch, launch_without_worker, authorize_client):
    ctx, folder, source = book_source
    book = ctx.store.project_root / 'data/sources/book.pdf'
    pages = [Image.new('RGB', (120, 80), color) for color in ('white', 'red', 'green')]
    pages[0].save(book, 'PDF', save_all=True, append_images=pages[1:])
    digest = file_sha256(book)
    other = folder.parent / 'next'
    following = dict(source, title='下一条', source_url=f'pdf://{book}#page=2', pdf_pages={'start': 2, 'end': 2})
    target = other / 'recipe.json'
    atomic_write_json(target, following)
    first = book_evidence.excerpt(folder, 1, pdf_sha256=digest, crop=[0, .5, 1, 1], text='刷果胶。')

    def tail(**overrides):
        args = dict(page=2, pdf_sha256=digest, crop=[0, 0, .5, .15], text='放架上冷却。',
                    following=other.name, continuation_of=first['local_page'])
        return book_evidence.excerpt(folder, **{**args, **overrides})

    last = tail()
    for bad in [dict(following='../next'), dict(following=folder.name), dict(following=None),
                dict(continuation_of=None), dict(page=1), dict(page=3)]:
        with pytest.raises(ValueError):
            tail(**bad)
    other_book = book.with_name('other.pdf')
    other_book.write_bytes(book.read_bytes())
    for change in [dict(source_url=f'pdf://{other_book}#page=2'), dict(pdf_pages={'start': 3, 'end': 3}),
                   dict(pdf_pages={'start': 2, 'end': 4})]:
        atomic_write_json(target, dict(following, **change))
        with pytest.raises(ValueError):
            tail()
    atomic_write_json(target, following)
    mock_answer(monkeypatch, answer('uncertain'))
    monkeypatch.setattr(index_checkpoint, 'fingerprint_is_stable', lambda _: True)
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    prior = load_ai_review(folder)
    review = file_sha256(folder / 'recipe.ai-review.json')
    content = dict(title='果胶面包', ingredients=[], seasonings=[], questions=[],
                   steps=[['刷面和冷却', '刷果胶，放架上冷却。', [0, 1]]])

    def prepare(frames):
        evidence = dict(fingerprint=get_review_state(folder)['content_fingerprint'], frames=frames)
        return reading_review.prepare_revision(folder, content, review_sha256=review, evidence=evidence)

    for frames in ([last, first], [first, tail(continuation_of='a' * 64)], [first, dict(last, following_end=3)]):
        with pytest.raises(ValueError, match='末页|原书'):
            prepare(frames)
    revision = prepare([first, last])
    moved = dict(following, pdf_pages={'start': 2, 'end': 3})
    atomic_write_json(target, moved)
    with pytest.raises(ValueError):
        reading_review.save_revision(folder, revision, provider='codex')
    assert load_ai_review(folder) == prior
    atomic_write_json(target, following)
    batch = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, only_pending=False,
                                                  reading_revisions={folder: revision})
    assert ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])['completed'] == 1
    assert list_review_history(folder)[0]['review'] == prior and load_ai_review(folder)['visibility_override'] == 'visible'
    assert not ctx.store.index_recipes()['errors']
    identity = next(row['id'] for row in ctx.store.list_recipes() if row['title'] == content['title'])

    def check_menu(active):
        assert not ctx.store.scheduled_index(datetime.now().astimezone())['errors']
        assert ctx.store.recipe_details([identity])[0]['title'] == (content if active else source)['title']
        assert bool(reading_review.load_reading(folder)) == active

    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        client.headers.update({'X-Admin-Request': '1'})
        root = f'/api/admin/v1/recipes/{identity}'
        row = client.get(root).json()['reading_sources'][-1]
        assert row['page'] == 2 and row['used_by'] == ['刷面和冷却']
        response = client.get(row['url'])
        with Image.open(io.BytesIO(response.content)) as image:
            assert image.size == (120, 24) and image.getpixel((50, 10))[0] > 240
        check_menu(True)
        atomic_write_json(target, moved)
        check_menu(False)
        assert client.get(row['url']).status_code == 404
        atomic_write_json(target, following)
        check_menu(True)
        real = target.with_name('real.json')
        target.rename(real)
        target.symlink_to(real)
        assert not reading_review.load_reading(folder) and client.get(row['url']).status_code == 404
        with pytest.raises(ValueError, match='符号链接'):
            tail()
        target.unlink()
        real.rename(target)
        check_menu(True)
        saved = other.with_name('elsewhere')
        other.rename(saved)
        other.symlink_to(saved, target_is_directory=True)
        assert not reading_review.load_reading(folder)
        with pytest.raises(ValueError):
            tail()
        other.unlink()
        saved.rename(other)
        check_menu(True)
        assert client.get(row['url']).content == response.content
    assert file_sha256(book) == digest and read_json(folder / 'recipe.json') == source
    assert read_json(target) == following and not (folder / '.step-media').exists()


def test_book_reference_requires_numbered_instruction_and_matching_previous_recipe(
        book_source, monkeypatch, launch_without_worker):
    ctx, folder, source = book_source
    book = ctx.store.project_root / 'data/sources/book.pdf'
    pages = [Image.new('RGB', (120, 80), color) for color in ('white', 'red', 'green', 'blue', 'yellow')]
    pages[0].save(book, 'PDF', save_all=True, append_images=pages[1:])
    digest = file_sha256(book)
    target = folder.parent / 'variant'
    prior = dict(source, pdf_pages={'start': 2, 'end': 4})
    variant = dict(source, title='多人份', source_url=f'pdf://{book}#page=4', pdf_pages={'start': 5, 'end': 5})
    atomic_write_json(folder / 'recipe.json', prior)
    atomic_write_json(target / 'recipe.json', variant)
    mock_answer(monkeypatch, answer('uncertain'))
    monkeypatch.setattr(index_checkpoint, 'fingerprint_is_stable', lambda _: True)
    ai_review.review_recipe(target)
    before = load_ai_review(target)
    review = file_sha256(target / 'recipe.ai-review.json')

    def crop(page, text, **kwargs):
        return book_evidence.excerpt(target, page, pdf_sha256=digest, crop=[0, 0, .5, .5], text=text, **kwargs)

    anchor = crop(5, '从第 2 页的步骤 3 继续操作。')
    ref = dict(folder=folder.name, anchor=anchor['local_page'], page=2, step=3)
    first = crop(3, '面团分成6份。', reference=ref)
    second = crop(4, '每份加馅。', reference=ref)
    assert book_evidence.render(target, second).startswith(b'\xff\xd8')
    for change in [dict(folder='../book'), dict(folder=target.name), dict(page=True), dict(step=0),
                   dict(anchor=None), dict(page=4), dict(page=1)]:
        with pytest.raises(ValueError):
            crop(4, '加馅。', reference={**ref, **change})
    for page in [1, 2, 5]:
        with pytest.raises(ValueError):
            crop(page, '加馅。', reference=ref)
    with pytest.raises(ValueError):
        crop(3, '加馅。', reference=ref, following=folder.name)

    def prepare(frames):
        evidence = dict(fingerprint=get_review_state(target)['content_fingerprint'], frames=frames)
        content = dict(title='多人份面包', ingredients=[], seasonings=[], questions=[],
                       steps=[['整形', '面团分成6份，每份加馅。', [0, 1, 2]]])
        return reading_review.prepare_revision(target, content, review_sha256=review, evidence=evidence)

    changed = crop(5, '从第2页的步骤4继续操作。')
    wrong_number = crop(3, '面团分成6份。', reference=dict(ref, anchor=changed['local_page']))
    for frames in [[first, anchor, second], [anchor, second, first], [changed, first, second],
                   [changed, wrong_number, second], [anchor, first, dict(second, reference_page=4)]]:
        with pytest.raises(ValueError):
            prepare(frames)
    revision = prepare([anchor, first, second])
    other = book.with_name('other.pdf')
    other.write_bytes(book.read_bytes())
    prior_file = folder / 'recipe.json'
    for change in [dict(source_url=f'pdf://{other}#page=1'), dict(source_url=f'pdf://{book}#page=2'),
                   dict(source_url=f'pdf://{book}'), dict(pdf_pages={'start': 2, 'end': 3})]:
        atomic_write_json(prior_file, dict(prior, **change))
        with pytest.raises(ValueError):
            reading_review.save_revision(target, revision, provider='codex')
    assert load_ai_review(target) == before
    atomic_write_json(prior_file, prior)
    batch = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, only_pending=False,
                                                  reading_revisions={target: revision})
    assert ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])['completed'] == 1
    assert list_review_history(target)[0]['review'] == before
    assert prior_file in reading_review.reading_dependencies(target, get_review_state(target))
    assert not ctx.store.index_recipes()['errors']
    identity = next(row['id'] for row in ctx.store.list_recipes() if row['title'] == '多人份面包')
    for record, title in [(dict(prior, pdf_pages={'start': 2, 'end': 3}), '多人份'), (prior, '多人份面包')]:
        atomic_write_json(prior_file, record)
        assert not ctx.store.scheduled_index(datetime.now().astimezone())['errors']
        assert ctx.store.recipe_details([identity])[0]['title'] == title
    assert file_sha256(book) == digest and read_json(target / 'recipe.json') == variant
    assert read_json(prior_file) == prior and not (target / '.step-media').exists()


def test_local_page_rejects_bad_crops_scopes_sources_and_corrupt_books(book_source):
    ctx, folder, source = book_source
    book = ctx.store.project_root / 'data/sources/book.pdf'

    def excerpt(crop):
        return book_evidence.excerpt(folder, 1, pdf_sha256=file_sha256(book), crop=crop, text='面粉')

    for crop in ([True, 0, 1, 1], [0, 0, 1, 2], [0, 0, 0.000001, .7], [0, .2, 0, .5], []):
        with pytest.raises(ValueError, match='裁剪范围'):
            excerpt(crop)
    crop = [0, 0, 1, .7]
    for bad in (dict(pdf_pages={'start': 1, 'end': 2}), dict(source_url='https://example.org/book.pdf'),
                dict(source_url=f'file://{book}'), dict(source_url=f'pdf://{ctx.store.project_root}/other.pdf')):
        atomic_write_json(folder / 'recipe.json', dict(source, **bad))
        with pytest.raises(ValueError):
            excerpt(crop)
    atomic_write_json(folder / 'recipe.json', source)
    book.write_bytes(b'broken')
    with pytest.raises(ValueError, match='原书'):
        excerpt(crop)


def test_book_notes_bind_existing_crops_without_approving_items(book_source, launch_without_worker):
    ctx, folder, source = book_source
    decision = answer()
    decision.update(status='needs_review', evidence=[])
    del decision['item_checks'][1]
    for check in decision['item_checks']:
        check.update(verdict='needs_review', reason='无同目录字幕，需核对原书')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision))
    set_ai_review_visibility(folder, 'visible')
    prior = load_ai_review(folder)
    assert ctx.store.index_recipes()['indexed'] == 1
    identity = ctx.store.list_recipes()[0]['id']
    operation = stage_frames(ctx, [identity], interval=1)['id']
    crop = [0, 0.2, 0.9, 0.6]
    saved = step_media.publish_steps(ctx, operation, identity, {0: 0}, crops={0: crop})[0]
    step_media.discard_candidates(ctx, operation, identity)
    manifest = folder / '.step-media/steps.json'
    image = step_media.image_path(folder, saved['sha256'])
    originals = {p: p.read_bytes() for p in (folder / 'recipe.json', manifest, image)}
    caption = book_caption(folder, 0, sha256=saved['sha256'], text='烘烤至金黄色')
    note = {'items': ['steps:0'], 'text': '原书以颜色判断。', 'frames': [caption]}
    for invalid in (dict(page=True), dict(page=2), dict(book_step=False), dict(sha256='0' * 64),
                    dict(crop=[False, *crop[1:]]), dict(crop=[0, 0, 1, 1]), dict(page_sha256='1' * 64)):
        with pytest.raises(ValueError, match='书页'):
            ai_review.prepare_review(folder, decision, frame_notes=[dict(note, frames=[dict(caption, **invalid)])])
    prepared = ai_review.prepare_review(folder, decision, frame_notes=[note])
    image.write_bytes(b'bad')
    with pytest.raises(ValueError, match='书页'):
        ai_review.review_recipe(folder, prepared=prepared, only_pending=False)
    assert load_ai_review(folder) == prior
    image.write_bytes(originals[image])
    batch = ai_review_runner.start_ai_review_batch(ctx.root, only_pending=False, prepared_reviews={folder: prepared})
    assert ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])['completed'] == 1
    state = get_review_state(folder)
    review = state['ai_review']
    assert state['needs_confirmation'] and not state['manual_completed'] and review['visibility_override'] == 'visible'
    assert review['item_checks'] == decision['item_checks'] and not review['evidence']
    assert list_review_history(folder)[0]['review'] == prior
    assert not (folder / 'transcript.json').exists()
    assert all(p.read_bytes() == original for p, original in originals.items())
    public = [dict(note, frames=[{'step': 0, 'page': 1, 'sha256': saved['sha256'], 'caption': caption['text']}])]
    now = datetime.now().astimezone()

    def shown():
        assert not ctx.store.scheduled_index(now)['errors']
        menu = ctx.store.recipe_details([identity])[0]
        assert menu.get('frame_notes', []) == display_frame_notes(folder, get_review_state(folder))
        return menu.get('frame_notes', [])

    assert shown() == public
    image.write_bytes(b'bad')
    assert not shown()
    image.write_bytes(originals[image])
    assert shown() == public
    changed = read_json(manifest)
    changed['images'][0]['crop'] = [0.1, 0.2, 0.9, 0.6]
    atomic_write_json(manifest, changed)
    assert not shown()
    manifest.write_bytes(originals[manifest])
    assert shown() == public
    atomic_write_json(folder / 'recipe.json', dict(source, pdf_pages={'start': 1, 'end': 2}))
    assert not shown()


def test_book_excerpts_support_reading_only_and_expire_with_scope_or_image(book_source, monkeypatch, launch_without_worker):
    ctx, folder, source = book_source
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    assert ctx.store.index_recipes()['indexed'] == 1
    identity = ctx.store.list_recipes()[0]['id']
    original = (folder / 'recipe.json').read_bytes()
    digest = file_sha256(folder / 'recipe.ai-review.json')
    operation = stage_frames(ctx, [identity], interval=1)['id']
    crop = [0.1, 0.2, 0.9, 0.6]
    with pytest.raises(ValueError, match='裁剪范围'):
        step_media.retain_page_excerpts(ctx, operation, identity, [(0, [0, 0, 1, 2], '错误')])
    evidence = step_media.retain_page_excerpts(ctx, operation, identity, [(0, crop, '面粉100g，预热至191℃')])
    frame = evidence['frames'][0]
    assert frame['page'] == 1 and frame['crop'] == crop and frame['sha256'] != frame['page_sha256']
    content = {'title': '小面包', 'ingredients': [['面粉', '100g', [0]]], 'seasonings': [],
               'steps': [['预热', '预热至191℃。', [0]]], 'questions': []}
    with pytest.raises(ValueError, match='书页'):
        reading_review.prepare_revision(folder, content, review_sha256=digest,
                                        evidence={**evidence, 'frames': [dict(frame, page=2)]})
    with pytest.raises(ValueError, match='参数'):
        reading_review.prepare_revision(folder, dict(content, steps=[['预热', '预热至177℃。', [0]]]),
                                        review_sha256=digest, evidence=evidence)
    revision = reading_review.prepare_revision(folder, content, review_sha256=digest, evidence=evidence)
    batch = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, only_pending=False,
                                                 reading_revisions={folder: revision})
    assert ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])['completed'] == 1
    images = step_media.publish_steps(ctx, operation, identity, {0: 0}, crops={0: crop})
    assert images[0]['sha256'] == frame['sha256']
    step_media.discard_candidates(ctx, operation, identity)
    ctx.store.index_recipes(pending_only=True)
    doc = ctx.store.recipe_details([identity])[0]
    assert doc['title'] == '小面包' and doc['steps'][0]['screenshot_page'] == 1
    assert 'PDF 第 1 页' in doc['steps'][0]['evidence'] and '字幕' not in doc['steps'][0]['evidence']
    assert doc['steps'][0]['start_time'] is None
    info = dish_info.generate_dish_info(folder, prepared=dish_info.prepare_dish_info(
        folder, summary='小面包', method='预热烤箱。'))
    manifest = folder / '.step-media/steps.json'
    before = manifest.read_bytes()
    checked = reading_review.prepare_revision(
        folder, {**content, 'steps': [['预热烤箱', '预热至191℃。', [0]]]},
        review_sha256=file_sha256(folder / 'recipe.ai-review.json'), evidence=evidence,
        checked_info=info, checked_images={0: frame['sha256']})
    reading_review.save_revision(folder, checked, provider='codex')
    ctx.store.index_recipes()
    revised = ctx.store.recipe_details([identity])[0]
    assert revised['steps'][0]['title'] == '预热烤箱' and revised['steps'][0]['image_sha256'] == frame['sha256']
    assert revised['dish_info']['method'] == info['method'] and manifest.read_bytes() == before
    assert not (folder / 'transcript.json').exists() and (folder / 'recipe.json').read_bytes() == original
    assert load_ai_review(folder)['visibility_override'] == 'visible'
    atomic_write_json(folder / 'recipe.json', {**source, 'pdf_pages': {'start': 1, 'end': 2}})
    assert reading_review.load_reading(folder) is None
    atomic_write_json(folder / 'recipe.json', source)
    assert reading_review.load_reading(folder)
    step_media.image_path(folder, frame['sha256']).write_bytes(b'bad')
    assert reading_review.load_reading(folder) is None
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['title'] == '面包'


def test_book_continuation_requires_same_book_adjacent_page_and_end_evidence(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    monkeypatch.setenv('BILI_RECIPE_DATA_DIR', str(data))
    ctx = AdminContext(MobileSyncStore(tmp_path), None)
    source = data / 'sources'
    source.mkdir(parents=True, exist_ok=True)
    pages = [Image.new('RGB', (120, 120), color) for color in ('red', 'green', 'blue')]
    for book in ['book.pdf', 'other.pdf']:
        pages[0].save(source / book, 'PDF', save_all=True, append_images=pages[1:])
    folders = {}
    mock_answer(monkeypatch, answer('uncertain'))
    for name, book, page in [('面包', 'book.pdf', 1), ('面饼', 'book.pdf', 2),
                             ('酵头', 'book.pdf', 3), ('蛋糕', 'other.pdf', 2)]:
        folder = folders[name] = ctx.root / 'author' / name
        atomic_write_json(folder / 'recipe.json', {
            'title': name, 'source_url': f'pdf://{source / book}#page={page}',
            'pdf_pages': {'start': page, 'end': page}, 'steps': [{'title': '制作', 'action': '制作。'}],
            'ingredients': [{'name': '面粉'}],
        })
        ai_review.review_recipe(folder)
    ctx.store.index_recipes()
    ids = {row['title']: row['id'] for row in ctx.store.list_recipes()}
    batch = stage_frames(ctx, list(ids.values()), interval=1)['id']
    crops = [(0, [.1, .6, .9, .95], '预热至210℃'), (1, [.1, .1, .4, .3], '烤8分钟')]
    for name in ['蛋糕', '酵头']:
        with pytest.raises(ValueError, match='紧邻'):
            step_media.retain_page_excerpts(ctx, batch, ids['面包'], crops, continuation_id=ids[name])
    with pytest.raises(ValueError, match='末页'):
        step_media.retain_page_excerpts(ctx, batch, ids['面包'], crops[1:], continuation_id=ids['面饼'])
    with pytest.raises(ValueError, match='候选编号'):
        step_media.retain_page_excerpts(ctx, batch, ids['面包'], crops)
    evidence = step_media.retain_page_excerpts(ctx, batch, ids['面包'], crops, continuation_id=ids['面饼'])
    first, last = evidence['frames']
    assert last['page'] == 2 and last['continuation_of'] == first['page_sha256']
    folder = folders['面包']
    content = {'title': '面包', 'steps': [['烘焙', '预热至210℃，烤8分钟。', [0, 1]]],
               'ingredients': [], 'seasonings': [], 'questions': []}
    sha = file_sha256(folder / 'recipe.ai-review.json')
    # An existing saved crop can anchor a read-only ending without saving another image.
    local = book_evidence.excerpt(folder, 2, pdf_sha256=file_sha256(source / 'book.pdf'),
                                  crop=crops[1][1], text=crops[1][2], following='面饼',
                                  continuation_of=first['page_sha256'])
    mixed = reading_review.prepare_revision(folder, content, review_sha256=sha,
                                            evidence={**evidence, 'frames': [first, local]})
    assert mixed['source_captions'] == [first, local]
    assert book_evidence.render(folder, local).startswith(b'\xff\xd8')
    for edit in [dict(page=3), dict(continuation_of='a' * 64)]:
        with pytest.raises(ValueError, match='前页'):
            reading_review.prepare_revision(folder, content, review_sha256=sha,
                                            evidence={**evidence, 'frames': [first, {**last, **edit}]})
    revision = reading_review.prepare_revision(folder, content, review_sha256=sha, evidence=evidence)
    reading_review.save_revision(folder, revision, provider='codex')
    step_media.discard_candidates(ctx, batch, ids['面饼'])
    assert reading_review.load_reading(folder)['lines'][-1]['page'] == 2
    with pytest.raises(ValueError, match='配图'):
        step_media._check_step(read_json(folder / 'recipe.json'), 0, last)
    step_media.image_path(folder, last['sha256']).unlink()
    assert reading_review.load_reading(folder) is None


def test_reject_stale_or_modified_media(kitchen):
    ctx, folder, identity = kitchen
    operation = stage_frames(ctx, [identity], interval=0.5)
    stage, manifest = step_media.candidates(ctx, operation['id'], identity)
    assert len(manifest['frames']) == 4
    (stage / (manifest['frames'][0]['sha256'] + '.jpg')).write_bytes(b'damaged')
    with pytest.raises(ValueError, match='校验失败'):
        step_media.publish_steps(ctx, operation['id'], identity, {0: 0})
    atomic_write_json(folder / 'transcript.json', [])
    with pytest.raises(ValueError, match='已改变'):
        step_media.publish_steps(ctx, operation['id'], identity, {0: 1})
    assert not (folder / '.step-media/steps.json').exists()


def test_illustrations_follow_menu_visibility_and_admin_detail(kitchen, authorize_client):
    ctx, folder, identity = kitchen
    operation = stage_frames(ctx, [identity])
    sheet = step_media.contact_sheet(ctx, operation['id'], identity, columns=2, count=2)
    assert sheet.width == 360
    selected = step_media.publish_steps(ctx, operation['id'], identity, {0: 1})[0]
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1
    payload = ctx.store.recipe_details([identity])[0]
    step = payload['steps'][0]
    assert step['image_sha256'] == selected['sha256'] and step['screenshot_time'] == selected['time']
    path = ctx.store.asset_path(selected['sha256'])[0]
    assert path == step_media.image_path(folder, selected['sha256'])
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        client.headers.update({'X-Admin-Request': '1'})
        root = f'/api/admin/v1/recipes/{identity}'
        detail = client.get(root).json()
        assert not detail['step_images'] and not detail['recipe']['steps'][0].get('screenshot_path')
        url = detail['supplemental_images'][0]['url']
        assert client.get(url).content == path.read_bytes()
        assert client.get(root + '/media/supplement-99').status_code == 404
        ctx.store.set_recipe_publications({identity: False})
        assert not ctx.store.recipe_details([identity])
        with pytest.raises(ValueError, match='下架'):
            step_media.publish_steps(ctx, operation['id'], identity, {0: 0})
        ctx.store.set_recipe_publications({identity: True})
        path.write_bytes(b'bad')
        assert client.get(url).status_code == 404
        assert not client.get(root).json()['supplemental_images']
        ctx.store.index_recipes()
        assert 'image_sha256' not in ctx.store.recipe_details([identity])[0]['steps'][0]


def test_supplemental_observation_is_bound_to_selected_frame_and_text(kitchen, monkeypatch):
    ctx, folder, identity = kitchen
    operation = stage_frames(ctx, [identity], interval=0.5)
    frame = step_media.publish_steps(ctx, operation['id'], identity, {0: 2})[0]
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    photo = {k: frame[k] for k in ('sha256', 'time', 'pts')}
    photo.update(text='锅里可见蛋液', observation=True)
    content = {'title': '炒蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['下锅', '把鸡蛋下锅炒。', [0, 1]]]}
    _, fingerprint = step_media._document(ctx, folder)

    def prepare(item):
        return reading_review.prepare_revision(folder, content, review_sha256=file_sha256(folder / 'recipe.ai-review.json'),
                                               checked_images={0: frame['sha256']},
                                               evidence={'fingerprint': fingerprint, 'frames': [item]})

    for bad in [dict(photo, observation=1), dict(photo, time=1.15), dict(photo, pts=frame['pts'] + 1)]:
        with pytest.raises(ValueError, match='画面观察'):
            prepare(bad)
    reading_review.save_revision(folder, prepare(photo), provider='codex')
    doc, _ = step_media._document(ctx, folder)
    assert doc['steps'][0]['evidence'] == '把鸡蛋下锅炒 / 画面观察：锅里可见蛋液'
    assert doc['steps'][0]['end_time'] == 3
    assert step_media.verified_images(folder, doc, fingerprint) == {0: frame}
    step_media.image_path(folder, frame['sha256']).write_bytes(b'changed')
    assert not reading_review.load_reading(folder)


def test_retained_caption_can_be_corrected_to_observation_without_replacing_images(
        kitchen, monkeypatch, launch_without_worker):
    ctx, folder, identity = kitchen
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    operation = stage_frames(ctx, [identity], interval=0.5)
    evidence = step_media.retain_captions(ctx, operation['id'], identity, [(1, '翻动鸡蛋'), (3, '切葱')])
    source, other = evidence['frames']
    content = {'title': '炒蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['下锅', '把鸡蛋下锅炒。', [0, 1]]]}
    review = folder / 'recipe.ai-review.json'
    files = [folder / name for name in ('recipe.json', 'transcript.json')]
    image = step_media.image_path(folder, source['sha256'])
    unchanged = {path: path.read_bytes() for path in [*files, image]}

    def prepare(photo, dish=content):
        return reading_review.prepare_revision(folder, dish, review_sha256=file_sha256(review),
                                               evidence={**evidence, 'frames': [photo]})

    before = reading_review.save_revision(folder, prepare(source), provider='codex')
    assert not (folder / '.step-media/steps.json').exists()
    for index, digest in [(0, other['sha256']), (1, other['sha256']), (True, source['sha256'])]:
        with pytest.raises(ValueError, match='留存画面'):
            reading_review.retained_observation(folder, index, sha256=digest, text='可见锅铲')
    observation = reading_review.retained_observation(folder, 0, sha256=source['sha256'], text='锅铲翻动鸡蛋')
    for changed in [dict(observation, time=1.1), dict(observation, pts=0), dict(observation, observation=1),
                    dict(observation, sha256=other['sha256']), dict(observation, retained_fingerprint='a' * 64)]:
        with pytest.raises(ValueError, match='画面观察'):
            prepare(changed)
    # Even a valid frame from this sampling run cannot replace a different retained frame.
    unbound = dict(other, observation=True, retained_fingerprint=reading_review._retained_fingerprint(
        other, before['reading_suggestion']['source_fingerprint']))
    with pytest.raises(ValueError, match='未绑定'):
        prepare(unbound)
    for invalid in [dict(ingredients=[['鸡蛋', '', [0, 1]]]), dict(steps=[['炒蛋', '翻面', [1]]]),
                    dict(steps=[['炒蛋', '小火炒10秒', [0, 1]]])]:
        with pytest.raises(ValueError, match='画面观察|参数'):
            prepare(dict(observation, text='小火炒10秒'), {**content, **invalid})
    revision = prepare(observation)
    with pytest.raises(ValueError, match='未绑定'):
        reading_review.save_revision(folder, {**revision, 'source_captions': [unbound]}, provider='codex')
    assert load_ai_review(folder) == before
    batch = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, reading_revisions={folder: revision},
                                                 only_pending=False)
    result = ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])
    assert result['completed'] == 1
    after = load_ai_review(folder)
    assert list_review_history(folder)[0]['review'] == before
    assert {k: v for k, v in after.items() if k != 'reading_suggestion'} == {
        k: v for k, v in before.items() if k != 'reading_suggestion'}
    assert reading_review.save_revision(folder, revision, provider='codex') == after
    assert all(path.read_bytes() == data for path, data in unchanged.items())
    assert not (folder / '.step-media/steps.json').exists()
    ctx.store.index_recipes(pending_only=True)
    menu = ctx.store.recipe_details([identity])[0]
    assert menu['steps'][0]['evidence'] == '把鸡蛋下锅炒 / 画面观察：锅铲翻动鸡蛋'
    assert menu['steps'][0]['end_time'] == 3
    revised = reading_review.retained_observation(folder, 0, sha256=source['sha256'], text='锅里有蛋液')
    reading_review.save_revision(folder, prepare(revised), provider='codex')
    assert reading_review.load_reading(folder)['lines'][-1]['observation']
    image.write_bytes(b'changed')
    assert not reading_review.load_reading(folder)
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['title'] == '炒鸡蛋'


@pytest.mark.parametrize('cue,photo', [(0, 1), (3, 2)])
def test_retained_observation_keeps_only_its_previously_cited_step_time(
        kitchen, monkeypatch, launch_without_worker, cue, photo):
    ctx, folder, identity = kitchen
    atomic_write_json(folder / 'transcript.json', [{'text': '把鸡蛋下锅炒', 'start': 1.6, 'end': 1.9}])
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    review = folder / 'recipe.ai-review.json'
    operation = stage_frames(ctx, [identity], interval=0.5)
    evidence = step_media.retain_captions(ctx, operation['id'], identity, [(cue, '翻动鸡蛋')])
    source, = evidence['frames']
    content = {'title': '炒蛋', 'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': [],
               'steps': [['下锅', '把鸡蛋下锅炒。', [0, 1]], ['提示', '鸡蛋要炒。', [0]]]}
    initial = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review), evidence=evidence)
    previous = reading_review.save_revision(folder, initial, provider='codex')
    frame, = step_media.publish_steps(ctx, operation['id'], identity, {0: photo})
    document, fingerprint = step_media._document(ctx, folder)
    assert not 1.6 <= frame['time'] < 1.9
    unchanged = {path: path.read_bytes() for path in [
        folder / 'recipe.json', folder / 'transcript.json', folder / '.step-media/steps.json',
        step_media.image_path(folder, frame['sha256']), step_media.image_path(folder, source['sha256'])]}

    def observe(step):
        return reading_review.retained_observation(folder, 0, sha256=source['sha256'],
                                                   text='锅铲翻动鸡蛋', timing_step=step)

    def prepare(item, dish=content, checked=True):
        return reading_review.prepare_revision(
            folder, dish, review_sha256=file_sha256(review), evidence={**evidence, 'frames': [item]},
            checked_images={0: frame['sha256']} if checked else None)

    with pytest.raises(ValueError, match='时间范围'):
        prepare(observe(None))
    for step in (-1, False, 1, 2):
        with pytest.raises(ValueError, match='步骤'):
            observe(step)
    marked = observe(0)
    with pytest.raises(ValueError, match='步骤'):
        prepare(dict(source, timing_step=0))
    with pytest.raises(ValueError, match='观察'):
        prepare(dict(marked, timing_step=1))
    with pytest.raises(ValueError, match='直接引用'):
        prepare(marked, {**content, 'steps': [['下锅', '炒鸡蛋', [0]], ['出锅', '翻动鸡蛋', [0, 1]]]})
    with pytest.raises(ValueError, match='参数'):
        prepare(dict(marked, text='炒10秒'), {**content, 'steps': [['下锅', '炒10秒', [0, 1]]]})
    forged = dict(marked, timing_step=1)
    forged['retained_fingerprint'] = reading_review._retained_fingerprint(
        forged, previous['reading_suggestion']['source_fingerprint'])
    with pytest.raises(ValueError, match='未绑定'):
        prepare(forged, checked=False)
    with pytest.raises(ValueError, match='未绑定'):
        reading_review.save_revision(folder, {**prepare(marked, checked=False), 'source_captions': [forged]},
                                     provider='codex')
    assert load_ai_review(folder) == previous
    # Citing the same observation on a second step does not change that step's times.
    revised = deepcopy(content)
    revised['steps'][1][2].append(1)
    revision = prepare(marked, revised)
    task = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, reading_revisions={folder: revision},
                                                 only_pending=False)
    result = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert result['completed'] == 1
    assert list_review_history(folder)[0]['review'] == previous
    assert observe(None) == marked
    updated, _ = step_media._document(ctx, folder)
    assert [(step['start_time'], step['end_time']) for step in updated['steps']] == [
        (step['start_time'], step['end_time']) for step in document['steps']]
    assert step_media.verified_images(folder, updated, fingerprint) == {0: frame}
    assert all(path.read_bytes() == data for path, data in unchanged.items())
    ctx.store.index_recipes(pending_only=True)
    first, second = ctx.store.recipe_details([identity])[0]['steps']
    assert first['image_sha256'] == frame['sha256'] and not second.get('image_sha256')
    assert '画面观察：锅铲翻动鸡蛋' in first['evidence']
    assert (second['start_time'], second['end_time']) == (1.6, 1.9)


def test_sidecar_guards_missing_out_of_range_untrusted_and_changed_images(kitchen, tmp_path):
    ctx, folder, identity = kitchen
    operation = stage_frames(ctx, [identity], interval=0.5)
    stage, manifest = step_media.candidates(ctx, operation['id'], identity)
    frame = manifest['frames'][0]
    manifest['frames'][0]['time'] = 3
    atomic_write_json(stage / 'index.json', manifest)
    with pytest.raises(ValueError, match='时间范围'):
        step_media.publish_steps(ctx, operation['id'], identity, {0: 0})
    selected = step_media.publish_steps(ctx, operation['id'], identity, {0: 2})[0]
    document, fingerprint = step_media._document(ctx, folder)
    assert step_media.verified_images(folder, document, fingerprint) == {0: selected}
    assert not step_media.verified_images(folder, document, 'stale')
    manifest_path = folder / '.step-media/steps.json'
    for invalid in [{**frame, 'step': 0}, {**selected, 'sha256': '../recipe.json'}, None]:
        atomic_write_json(manifest_path, {'signature': manifest['signature'], 'images': [invalid]})
        assert not step_media.verified_images(folder, document, fingerprint)
    media = step_media.image_path(folder, selected['sha256'])
    hidden = tmp_path / 'hidden.jpg'
    media.rename(hidden)
    media.symlink_to(hidden)
    atomic_write_json(manifest_path, {'signature': manifest['signature'], 'images': [selected]})
    assert not step_media.verified_images(folder, document, fingerprint)
    with pytest.raises(ValueError, match='符号链接'):
        step_media.publish_steps(ctx, operation['id'], identity, {0: 2})
    ctx.store.index_recipes()
    assert not ctx.store.recipe_details([identity])[0]['steps'][0].get('image_sha256')
    media.unlink()
    hidden.rename(media)
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['steps'][0]['image_sha256'] == selected['sha256']


@pytest.mark.parametrize('with_original', [False, True])
def test_review_intro_tracks_steps_in_queue_admin_and_offline_menu(
        kitchen, monkeypatch, authorize_client, launch_without_worker, with_original):
    ctx, folder, identity = kitchen
    original = None
    if with_original:
        original = dish_info.generate_dish_info(folder, prepared=dish_info.prepare_dish_info(
            folder, summary='原版介绍', method='煎鸡蛋'))
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    review = folder / 'recipe.ai-review.json'
    content = {'title': '炒蛋', 'steps': [['炒制', '把鸡蛋下锅炒。', [0]]],
               'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': []}
    before = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review))
    previous = reading_review.save_revision(folder, before, provider='codex')
    ctx.store.index_recipes()
    assert not ctx.store.recipe_details([identity])[0].get('dish_info')
    source = {p: p.read_bytes() for p in folder.glob('*.json') if p != review}
    sha = file_sha256(review)
    intro = {'summary': '炒制鸡蛋。', 'method': '鸡蛋下锅炒。', 'steps': [0]}

    def prepare(**values):
        return reading_review.prepare_revision(folder, content, review_sha256=sha, review_intro=values)

    for bad in [{'steps': []}, {'steps': [False]}, {'steps': [1]}, {'steps': [0, 0]},
                {'method': '大火炒。'}, {'summary': '鸡蛋煮10分钟。'}, {'origin': '虚构典故'}]:
        with pytest.raises(ValueError):
            prepare(**{**intro, **bad})
    with pytest.raises(ValueError, match='同时'):
        reading_review.prepare_revision(folder, content, review_sha256=sha, review_intro=intro, checked_info={})
    revision = prepare(**intro)
    for change in [{'review_intro': {**revision['review_intro'], 'summary': '偷换简介'}},
                   {'content': {**content, 'title': '更改菜名'}}, {'checked_info_sha256': 'a' * 64}]:
        with pytest.raises(ValueError, match='简介'):
            reading_review.save_revision(folder, {**revision, **change}, provider='codex')
    assert file_sha256(review) == sha
    task = ai_review_runner.start_ai_review_batch(ctx.root, only_pending=False, reading=True,
                                                 reading_revisions={folder: revision})
    result = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert result['completed'] == 1, result
    saved = load_ai_review(folder)
    assert saved['visibility_override'] == 'visible'
    assert reading_review.save_revision(folder, revision, provider='codex') == saved
    assert list_review_history(folder)[0]['review'] == previous
    assert source == {p: p.read_bytes() for p in folder.glob('*.json') if p != review}
    assert dish_info.load_dish_info(folder, original=True) == original
    bound = dish_info.load_dish_info(folder)
    assert bound['from_ai_review'] and bound['based_on_reading']
    assert not bound['sources'] and not bound['origin']
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1
    mobile = ctx.store.recipe_details([identity])[0]['dish_info']
    # An older service may have drained the queue before the upgrade.
    with monkeypatch.context() as old:
        old.setattr(index_checkpoint, 'FORMAT_VERSION', 11)
        old.setattr('bili_recipe_notes.mobile_sync.load_dish_info', lambda *a, **kw: None)
        legacy = MobileSyncStore(ctx.store.project_root)
        legacy.index_recipes()
        assert not legacy.recipe_details([identity])[0].get('dish_info')
    upgraded = MobileSyncStore(ctx.store.project_root)
    assert upgraded.scheduled_index(datetime.now().astimezone())['mode'] == 'full'
    assert upgraded.recipe_details([identity])[0]['dish_info'] == mobile
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        detail = client.get(f'/api/admin/v1/recipes/{identity}').json()
        assert detail['original_dish_info'] == original
        for info in (mobile, detail['dish_info']):
            assert info['summary'] == intro['summary'] and info['method'] == intro['method']
            assert info['checked_for_reading'] and info['based_on_reading']
    # A damaged optional intro should disappear without suppressing a valid reading.
    for field in ['content', 'review_intro']:
        changed = deepcopy(saved)
        changed['reading_suggestion'][field]['title' if field == 'content' else 'summary'] = '其他文本'
        atomic_write_json(review, changed)
        assert reading_review.load_reading(folder) and not dish_info.load_dish_info(folder)
        ctx.store.index_recipes(pending_only=True)
        assert not ctx.store.recipe_details([identity])[0].get('dish_info')
        atomic_write_json(review, saved)
        ctx.store.index_recipes(pending_only=True)
        assert ctx.store.recipe_details([identity])[0]['dish_info'] == mobile
    transcript = folder / 'transcript.json'
    atomic_write_json(transcript, [{'text': '其他做法', 'start': 1, 'end': 3}])
    assert not reading_review.load_reading(folder) and not dish_info.load_dish_info(folder)
    transcript.write_bytes(source[transcript])
    assert dish_info.load_dish_info(folder) == bound
    fresh = dish_info.generate_dish_info(folder, only_pending=False, prepared=dish_info.prepare_dish_info(
        folder, summary='新独立介绍', method='下锅炒。'))
    assert dish_info.load_dish_info(folder) == fresh


def test_introductions_follow_the_active_version_without_overwriting_the_original(kitchen, monkeypatch):
    ctx, folder, identity = kitchen
    prepared = dish_info.prepare_dish_info(folder, summary='原始介绍', method='下锅炒')
    original = dish_info.generate_dish_info(folder, prepared=prepared)
    path = folder / dish_info.DISH_INFO_FILE_NAME
    before = path.read_bytes()
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    content = {'title': '鸡蛋', 'steps': [['炒制', '把鸡蛋下锅炒。', [0]]],
               'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': []}
    revision = reading_review.prepare_revision(
        folder, content, review_sha256=file_sha256(folder / 'recipe.ai-review.json'), evidence=None)
    reading_review.save_revision(folder, revision, provider='codex')
    assert dish_info.load_dish_info(folder) is None
    ctx.store.index_recipes()
    prepared = dish_info.prepare_dish_info(folder, summary='整理介绍', method='把鸡蛋下锅炒。')
    revised = dish_info.generate_dish_info(folder, prepared=prepared)
    assert revised['based_on_reading'] and dish_info.load_dish_info(folder) == revised
    assert dish_info.load_dish_info(folder, original=True) == original and path.read_bytes() == before
    ctx.store.index_recipes(pending_only=True)
    assert ctx.store.recipe_details([identity])[0]['dish_info']['summary'] == '整理介绍'
    (folder / dish_info.READING_INFO_FILE_NAME).replace(path)
    assert dish_info.load_dish_info(folder) == revised
    assert dish_info.load_dish_info(folder, original=True) is None


@pytest.mark.parametrize('prior_reading', [True, False])
def test_only_explicitly_checked_intro_survives_revision(kitchen, monkeypatch, launch_without_worker, prior_reading):
    ctx, folder, identity = kitchen
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    review_path = folder / 'recipe.ai-review.json'
    suggestion = {'title': '炒鸡蛋', 'steps': [['炒制', '把鸡蛋下锅炒。', [0]]],
                  'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': []}
    if prior_reading:
        initial = reading_review.prepare_revision(folder, suggestion, review_sha256=file_sha256(review_path))
        reading_review.save_revision(folder, initial, provider='codex')
    prepared = dish_info.prepare_dish_info(folder, summary='鸡蛋炒制。', method='把鸡蛋下锅炒。')
    info = dish_info.generate_dish_info(folder, prepared=prepared)
    path = folder / (dish_info.READING_INFO_FILE_NAME if prior_reading else dish_info.DISH_INFO_FILE_NAME)
    set_ai_review_visibility(folder, 'visible')
    previous = load_ai_review(folder)
    content = {**suggestion, 'steps': [['下锅', '鸡蛋下锅炒。', [0]]]}
    original = path.read_bytes()
    sha = file_sha256(review_path)
    with pytest.raises(ValueError, match='介绍'):
        reading_review.prepare_revision(folder, content, review_sha256=sha, checked_info={**info, 'summary': '不符'})
    revision = reading_review.prepare_revision(folder, content, review_sha256=sha, checked_info=info)
    with pytest.raises(ValueError, match='介绍'):
        reading_review.save_revision(folder, {**revision, 'content': suggestion}, provider='codex')
    atomic_write_json(path, {**info, 'method': '已被修改'})
    with pytest.raises(ValueError, match='介绍'):
        reading_review.save_revision(folder, revision, provider='codex')
    assert file_sha256(review_path) == sha
    path.write_bytes(original)
    ctx.store.index_recipes()
    task = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, reading_revisions={folder: revision},
                                                 only_pending=False)
    done = ai_review_runner.run_ai_review_batch(ctx.root, task['batch_id'], task['run_token'])
    assert done['completed'] == 1, done
    assert load_ai_review(folder)['visibility_override'] == 'visible'
    assert list_review_history(folder)[0]['review'] == previous
    assert dish_info.load_dish_info(folder) == info
    assert path.read_bytes() == original
    assert reading_review.save_revision(folder, revision, provider='codex') == load_ai_review(folder)
    assert list_review_history(folder)[0]['review'] == previous
    ctx.store.index_recipes(pending_only=True)
    updated = ctx.store.recipe_details([identity])[0]
    assert updated['steps'][0]['title'] == '下锅'
    assert updated['dish_info']['method'] == info['method']
    assert updated['dish_info']['checked_for_reading'] is True
    assert bool(updated['dish_info'].get('based_on_reading')) == prior_reading
    assert dish_info.load_dish_info(folder, for_display=True) == dict(info, checked_for_reading=True)
    assert 'checked_for_reading' not in info
    atomic_write_json(path, {**info, 'summary': '新内容'})
    assert dish_info.load_dish_info(folder) is None
    with pytest.raises(ValueError, match='介绍'):
        reading_review.save_revision(folder, revision, provider='codex')
    ctx.store.index_recipes()
    assert not ctx.store.recipe_details([identity])[0].get('dish_info')
    path.write_bytes(original)
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['dish_info']['summary'] == info['summary']
    # Even valid source rows do not authorize an unrelated change in the reading.
    changed = deepcopy(load_ai_review(folder))
    changed['reading_suggestion']['content']['questions'].append('另一次核对')
    atomic_write_json(review_path, changed)
    assert reading_review.load_reading(folder) and dish_info.load_dish_info(folder) is None


def test_revision_can_select_verified_original_when_current_intro_is_inaccurate(kitchen, monkeypatch):
    ctx, folder, identity = kitchen
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    review_path = folder / 'recipe.ai-review.json'

    def introduce(summary):
        prepared = dish_info.prepare_dish_info(folder, summary=summary, method='把鸡蛋下锅炒。')
        return dish_info.generate_dish_info(folder, prepared=prepared, only_pending=False)

    original = introduce('原稿介绍')
    content = {'title': '炒鸡蛋', 'steps': [['炒制', '把鸡蛋下锅炒。', [0]]],
               'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': []}
    first = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review_path))
    reading_review.save_revision(folder, first, provider='codex')
    active = introduce('旧整理介绍')
    assert dish_info.load_dish_info(folder) == active
    paths = [folder / name for name in (dish_info.DISH_INFO_FILE_NAME, dish_info.READING_INFO_FILE_NAME)]
    before = [path.read_bytes() for path in paths]
    revised = {**content, 'steps': [['下锅', '鸡蛋下锅炒。', [0]]]}
    sha = file_sha256(review_path)
    with pytest.raises(ValueError, match='完整菜品介绍'):
        reading_review.prepare_revision(folder, revised, review_sha256=sha, checked_info='a' * 64)
    proposal = reading_review.prepare_revision(folder, revised, review_sha256=sha, checked_info=original)
    with pytest.raises(ValueError, match='介绍摘要'):
        reading_review.save_revision(folder, {**proposal, 'checked_info_sha256': original}, provider='codex')
    reading_review.save_revision(folder, proposal, provider='codex')
    assert [path.read_bytes() for path in paths] == before
    assert dish_info.load_dish_info(folder) == dish_info.load_dish_info(folder, original=True) == original
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['dish_info']['summary'] == '原稿介绍'
    fresh = introduce('最新介绍')
    assert fresh == dish_info.load_dish_info(folder) == dish_info.load_dish_info(folder, for_display=True)
    assert dish_info.load_dish_info(folder, original=True) == original


@pytest.mark.parametrize('recover_previous', [False, True])
def test_checked_step_images_follow_only_the_verified_reading(kitchen, monkeypatch, launch_without_worker, recover_previous):
    ctx, folder, identity = kitchen
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    review_path = folder / 'recipe.ai-review.json'
    first = {'title': '炒鸡蛋', 'steps': [['炒制', '把鸡蛋下锅炒。', [0]]],
             'ingredients': [['鸡蛋', '', [0]]], 'seasonings': [], 'questions': []}
    revision = reading_review.prepare_revision(folder, first, review_sha256=file_sha256(review_path))
    reading_review.save_revision(folder, revision, provider='codex')
    operation = stage_frames(ctx, [identity], interval=0.5)
    published = step_media.publish_steps(ctx, operation['id'], identity, {0: 2})[0]
    digest = published['sha256']
    media = step_media.image_path(folder, digest)
    path = folder / '.step-media/steps.json'
    originals = {p: p.read_bytes() for p in [media, path, folder / 'recipe.json', folder / 'transcript.json']}
    corrected = {**first, 'steps': [['下锅', '鸡蛋下锅炒。', [0]]]}
    if recover_previous:
        unbound = reading_review.prepare_revision(folder, corrected, review_sha256=file_sha256(review_path))
        reading_review.save_revision(folder, unbound, provider='codex')
        assert not step_media.verified_images(folder, *step_media._document(ctx, folder))
    ctx.store.index_recipes()
    sha = file_sha256(review_path)
    for wrong in ({}, {1: digest}, {0: 'e' * 64}, {False: digest}):
        with pytest.raises(ValueError, match='图片摘要|步骤图'):
            reading_review.prepare_revision(folder, corrected, review_sha256=sha, checked_images=wrong)
    checked = reading_review.prepare_revision(folder, corrected, review_sha256=sha, checked_images={0: digest})
    with pytest.raises(ValueError, match='步骤图'):
        reading_review.save_revision(folder, {**checked, 'content': first}, provider='codex')
    media.write_bytes(b'changed')
    with pytest.raises(ValueError, match='步骤图'):
        reading_review.save_revision(folder, checked, provider='codex')
    media.write_bytes(originals[media])
    manifest = read_json(path)
    atomic_write_json(path, {**manifest, 'signature': 'b' * 64})
    with pytest.raises(ValueError, match='原始来源'):
        reading_review.prepare_revision(folder, corrected, review_sha256=sha, checked_images={0: digest})
    atomic_write_json(path, {**manifest, 'images': [dict(published, time=3)]})
    with pytest.raises(ValueError, match='时间范围'):
        reading_review.prepare_revision(folder, corrected, review_sha256=sha, checked_images={0: digest})
    path.write_bytes(originals[path])
    assert file_sha256(review_path) == sha
    before = load_ai_review(folder)
    batch = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, reading_revisions={folder: checked},
                                                 only_pending=False)
    done = ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])
    assert done['completed'] == 1, done
    assert list_review_history(folder)[0]['review'] == before
    assert reading_review.save_revision(folder, checked, provider='codex') == load_ai_review(folder)
    assert all(p.read_bytes() == data for p, data in originals.items())
    ctx.store.index_recipes(pending_only=True)
    updated = ctx.store.recipe_details([identity])[0]
    assert updated['steps'][0]['image_sha256'] == digest and updated['steps'][0]['title'] == '下锅'
    doc, fp = step_media._document(ctx, folder)
    assert step_media.verified_images(folder, doc, fp) == {0: published}
    assert not step_media.verified_images(folder, doc, 'stale')
    assert not step_media.verified_images(folder, {**doc, 'steps': [dict(doc['steps'][0], action='其他')]}, fp)
    atomic_write_json(path, {**manifest, 'images': [dict(published, time=1.25)]})
    assert not step_media.verified_images(folder, doc, fp)
    path.write_bytes(originals[path])
    media.write_bytes(b'damaged')
    ctx.store.index_recipes()
    assert not ctx.store.recipe_details([identity])[0]['steps'][0].get('image_sha256')
    media.write_bytes(originals[media])
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['steps'][0]['image_sha256'] == digest


def test_source_subtitle_revision_queue_is_independent_and_expires(kitchen, monkeypatch, launch_without_worker):
    ctx, folder, identity = kitchen
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    set_ai_review_visibility(folder, 'visible')
    before = load_ai_review(folder)
    originals = {path: path.read_bytes() for path in folder.rglob('*') if path.is_file() and path.name != 'recipe.ai-review.json'}
    digest = file_sha256(folder / 'recipe.ai-review.json')
    operation = stage_frames(ctx, [identity], interval=0.5)
    frames = step_media.retain_captions(ctx, operation['id'], identity, [(1, '鸡蛋两个'), (3, '中火炒熟')])
    suggestion = {'title': '煎炒鸡蛋', 'steps': [['炒熟', '鸡蛋中火炒熟。', [1, 2]]],
                  'ingredients': [['鸡蛋', '两个', [1]]], 'seasonings': [], 'questions': ['需核对调味料。']}
    with pytest.raises(ValueError, match='参数'):
        reading_review.prepare_revision(folder, {**suggestion, 'steps': [['炒熟', '大火炒熟。', [2]]]},
                                        review_sha256=digest, evidence=frames)
    revision = reading_review.prepare_revision(folder, suggestion, review_sha256=digest, evidence=frames)
    batch = ai_review_runner.start_ai_review_batch(ctx.root, reading=True, reading_revisions={folder: revision},
                                                 only_pending=False)
    result = ai_review_runner.run_ai_review_batch(ctx.root, batch['batch_id'], batch['run_token'])
    assert result['completed'] == 1, result
    after = load_ai_review(folder)
    assert after['reading_suggestion']['content'] == suggestion
    assert {key: value for key, value in after.items() if key != 'reading_suggestion'} == before
    assert list_review_history(folder)[0]['review'] == before
    assert all(path.read_bytes() == content for path, content in originals.items())
    assert reading_review.save_revision(folder, revision, provider='codex') == after
    assert [event['event'] for event in list_review_history(folder)] == ['reading_revision', 'manual_visibility']
    with pytest.raises(ValueError, match='已更新'):
        reading_review.save_revision(folder, {**revision, 'content': {}}, provider='codex')
    with pytest.raises(ValueError, match='字段'):
        reading_review.save_revision(folder, {**revision, 'captions': []}, provider='codex')
    intro = dish_info.prepare_dish_info(folder, summary='煎炒鸡蛋', method='鸡蛋中火炒熟')
    dish_info.generate_dish_info(folder, prepared=intro, provider='codex')
    step_media.publish_steps(ctx, operation['id'], identity, {0: 3})
    ctx.store.index_recipes(pending_only=True)
    updated = ctx.store.recipe_details([identity])[0]
    assert updated['title'] == '煎炒鸡蛋'
    assert updated['dish_info']['based_on_reading']
    step = updated['steps'][0]
    assert '画面字幕：中火炒熟' in step['evidence'] and step['image_sha256'] == frames['frames'][1]['sha256']
    step_media.image_path(folder, frames['frames'][0]['sha256']).unlink()
    assert not reading_review.load_reading(folder)
    assert not dish_info.load_dish_info(folder)
    ctx.store.index_recipes()
    reverted = ctx.store.recipe_details([identity])[0]
    assert reverted['title'] == '炒鸡蛋' and not reverted['steps'][0].get('image_sha256')


def test_whole_source_only_for_verified_complete_single_dish(kitchen):
    ctx, folder, _ = kitchen
    video_hash = file_sha256(folder / 'media/video.mkv')
    source = dict(video_sha256=video_hash, recovery_fingerprint='f' * 64, transcript_source='screen_captions',
                  source_url=read_json(folder / 'recipe.json')['source_url'], caption_frames=[{'time': 1}])
    recipe = dict(read_json(folder / 'recipe.json'), dish_count=1, dish_index=1,
                  source_segment_ranges=[dict(start_index=0, end_index=0)])

    def scope(raw, metadata):
        atomic_write_json(folder / 'source.json', metadata)
        atomic_write_json(folder / 'recipe.json', raw)
        inputs = frame_selection_service._fingerprint(folder)[1]
        result = frame_review.cover_inputs(folder, inputs, video_hash)
        assert inputs['recipe']['source_time_ranges'] and result['recipe']['source_time_ranges'] is None

    scope(recipe, source)
    for changes in ({'dish_id': 'side'}, {'dish_count': 2}, {'dish_index': 2},
                    {'source_segment_ranges': []}, {'source_time_ranges': [{'start': 0, 'end': 4}]}):
        with pytest.raises(ValueError, match='独立菜谱'):
            scope({**recipe, **changes}, source)
    for changes in ({'caption_frames': []}, {'video_sha256': '0' * 64}, {'transcript_source': 'auto'},
                    {'source_url': 'other'}, {'source_time_ranges': [{'start': 1, 'end': 3}]}):
        with pytest.raises(ValueError, match='独立菜谱'):
            scope(recipe, {**source, **changes})
    (folder / 'dishes').mkdir()
    with pytest.raises(ValueError, match='独立菜谱'):
        scope(recipe, source)


@pytest.fixture
def review_book(tmp_path, monkeypatch):
    pytest.importorskip('external.video-frame-choose.video_frame_choose.pipeline')
    from reportlab.pdfgen.canvas import Canvas

    data = tmp_path / 'data'
    monkeypatch.setenv('BILI_RECIPE_DATA_DIR', str(data))
    ctx = AdminContext(MobileSyncStore(tmp_path), None)
    folder = ctx.root / 'author/book'
    book = data / 'sources/book.pdf'
    book.parent.mkdir(parents=True, exist_ok=True)
    canvas = Canvas(str(book))
    for number, color in enumerate(('black', 'red', 'blue', 'green'), 1):
        width, height = (72, 48) if number == 3 else (144, 96)
        canvas.setPageSize((width, height))
        canvas.setFillColor(color)
        canvas.rect(0, 0, width, height, fill=1, stroke=0)
        canvas.showPage()
    canvas.save()
    atomic_write_json(folder / 'recipe.json', {
        'title': '面包', 'source_url': f'pdf://{book}#page=1', 'pdf_pages': {'start': 2, 'end': 4},
        'ingredients': [{'name': '面粉'}], 'steps': [{'title': '烘焙', 'action': '烘烤。'}],
    })
    assert ctx.store.index_recipes()['indexed'] == 1
    return ctx, folder, ctx.store.list_recipes()[0]['id'], book


def stage_review(ctx, identity, **sampling):
    batch = frame_review.start_review_batch(ctx, [identity], **sampling)['id']
    path = ctx.store.database_path.parent / 'admin-operations' / (batch + '.json')
    admin_settings._RUNNING[str(path)].join(30)
    return admin_settings.get_settings_operation(ctx, batch)


@pytest.mark.parametrize('outside', [True, False], ids=['outside-sources', 'missing-page-range'])
def test_reviewed_pdf_requires_local_book_and_explicit_range(review_book, tmp_path, outside):
    ctx, folder, identity, book = review_book
    recipe = read_json(folder / 'recipe.json')
    if outside:
        other = book.rename(tmp_path / 'other.pdf')
        recipe['source_url'] = f'pdf://{other}#page=1'
    else:
        del recipe['pdf_pages']
    atomic_write_json(folder / 'recipe.json', recipe)
    operation = stage_review(ctx, identity)
    assert operation['items'][0]['status'] == 'failed', operation
    assert ('资料目录' if outside else '页码范围') in operation['items'][0]['error']
    assert not automatic_cover(folder, ctx.root)


@pytest.mark.parametrize('selected_page', [None, 3], ids=['no-match', 'original-page'])
def test_reviewed_pdf_preserves_page_scope_and_source(review_book, selected_page):
    ctx, folder, identity, book = review_book
    original = (folder / 'recipe.json').read_bytes()
    sampling = dict(coarse_limit=2, interval=3)
    operation = stage_review(ctx, identity, **sampling)
    assert operation['status'] == 'completed', operation['items']
    batch = operation['id']
    options = dict(sampling, backend='reviewed', review_batch=batch)
    for phase in ('coarse', 'fine'):
        frames = frame_review.previews(ctx, batch, identity, phase)
        if phase == 'coarse':
            assert [row['page_number'] for row in frames] == [2, 3, 4]
        opinions = {}
        for index, row in enumerate(frames):
            assert 2 <= row['page_number'] <= 4
            match = row['page_number'] == selected_page
            opinions[index] = dict(pixels=row['pixels'], pts=row['pts'], food_visible=match,
                                   completion='finished' if match else 'uncertain',
                                   identity='compatible' if match else 'uncertain',
                                   presentation='serving' if match else 'uncertain',
                                   constraints_satisfied=match, reason='测试页核对', observation='测试书页')
        if phase == 'coarse' and selected_page:
            with pytest.raises(ValueError, match='完整原页'):
                frame_review.assess(ctx, batch, identity, phase,
                                    {**opinions, 1: dict(opinions[1], display_crop=[0, 0, 0.5, 0.5])})
        frame_review.assess(ctx, batch, identity, phase, opinions)
    view = frame_selection_service.generate_frame_candidate(folder, out_dir=ctx.root, options=options)
    assert view['source_type'] == 'pdf' and view['page_number'] == selected_page
    if selected_page is None:
        assert view['status'] == 'not_found' and not view['image_path']
        assert not automatic_cover(folder, ctx.root)
    else:
        # The lossless transport uses the largest page size, but page 3 is smaller.
        assert view['status'] == 'ok' and view['dimensions'] == [150, 100]
        with Image.open(view['image_path']) as image:
            assert image.size == (150, 100) and image.convert('RGB').getpixel((75, 50)) == (0, 0, 255)
        book.write_bytes(book.read_bytes() + b'tamper')
        with pytest.raises(frame_selection_service.FrameSelectionError, match='PDF 原文件'):
            frame_selection_service.generate_frame_candidate(folder, out_dir=ctx.root, options=options)
    frame_review.discard(ctx, batch, identity)
    assert book.is_file() and (folder / 'recipe.json').read_bytes() == original
    assert not (ctx.root.parent / 'tmp/frame-review' / batch).exists()
    if selected_page:
        assert Path(view['image_path']).is_file()


def test_full_resolution_review_requires_both_passes_and_exact_video(kitchen, tmp_path):
    pytest.importorskip('external.video-frame-choose.video_frame_choose.pipeline')
    ctx, folder, identity = kitchen
    sampling = dict(coarse_limit=4, fine_limit=3, top_k=1, interval=0.4)
    operation = stage_review(ctx, identity, **sampling)
    assert operation['status'] == 'completed', operation
    batch = operation['id']
    options = dict(sampling, backend='reviewed', review_batch=batch)
    video = folder / 'media/video.mkv'
    with frame_review.staged_video(ctx, folder, batch) as reused:
        assert reused == video
        with pytest.raises(RuntimeError, match='正在核对'):
            frame_review.discard(ctx, batch, identity)
    staged = stage_frames(ctx, [identity], interval=.5, frame_batch=batch)
    assert staged['status'] == 'completed'
    assert len(step_media.candidates(ctx, staged['id'], identity)[1]['frames']) == 4
    with pytest.raises(ValueError, match='逐帧'):
        frame_review.assess(ctx, batch, identity, 'coarse', {})
    with pytest.raises(frame_selection_service.FrameSelectionError, match='两轮'):
        frame_selection_service.generate_frame_candidate(folder, out_dir=ctx.root, options=options)
    for phase in ('coarse', 'fine'):
        frames = frame_review.previews(ctx, batch, identity, phase)
        assert frames and all(1 <= row['context']['timestamp'] < 3 and row['context']['subtitles'] for row in frames)
        opinions = {index: {'pixels': row['pixels'], 'pts': row['pts'], 'food_visible': True,
                            'completion': 'finished', 'identity': 'compatible', 'presentation': 'serving',
                            'constraints_satisfied': True, 'composition': 3 if phase == 'fine' else 2,
                            'reason': '测试画面满足条件', 'observation': '测试画面'}
                    for index, row in enumerate(frames)}
        with pytest.raises(ValueError, match='不一致'):
            frame_review.assess(ctx, batch, identity, phase, {**opinions, 0: {**opinions[0], 'pts': -1}})
        if phase == 'fine':
            with pytest.raises(ValueError, match='展示区域'):
                frame_review.assess(ctx, batch, identity, phase, {**opinions, 0: {**opinions[0], 'display_crop': [0, 1, 1, 0]}})
            for decision in opinions.values():
                decision['display_crop'] = [.25, .25, .75, 1]
        frame_review.assess(ctx, batch, identity, phase, opinions)
    fingerprint, inputs = frame_selection_service._fingerprint(folder)
    _, _, selection, key = frame_selection_service._locations(ctx.root, folder)
    stage = frame_review._stage(key, batch, ctx.store.project_root)
    checked = frame_review._load(stage, fingerprint)
    different = deepcopy(checked)
    different['coarse'][0]['pts'] += 1
    atomic_write_json(stage / 'index.json', different)
    with pytest.raises(ValueError, match='清单已更改'):
        frame_review.previews(ctx, batch, identity, 'coarse')
    atomic_write_json(stage / 'index.json', checked)
    for field, value in [('pts', -1), ('pixels', 'x'), ('context', {}), ('sharpness', -1), ('time_base', '1')]:
        rows = deepcopy(checked['coarse'])
        rows[-1][field] = value
        with pytest.raises(ValueError, match='不一致'):
            frame_review._verified_frame(video, inputs, rows, rows[0]['frame_index'])
    old = deepcopy(checked)
    old.pop('manifest_sha256')
    replay = tmp_path / 'legacy'
    reporter = frame_selection_service._Progress(None, frame_selection_service.normalize_frame_options(options))
    assert frame_review.select(video, replay, inputs, old, reporter) == 0
    view = frame_selection_service.generate_frame_candidate(folder, out_dir=ctx.root, options=options)
    assert view['status'] == 'ok' and view['timestamp'] in {row['context']['timestamp'] for row in frames}
    assert view['pts'] == read_json(replay / 'result.json')['selected']['pts']
    display = automatic_cover(folder, ctx.root)
    assert display['dimensions'] == [40, 48] and view['dimensions'] == [80, 64]
    path = Path(display['image_path'])
    assert path == selection / view['display_image_path']
    with Image.open(view['image_path']) as image:
        assert image.size == (80, 64)
        with Image.open(path) as cropped:
            assert cropped.convert('RGB').tobytes() == image.crop((20, 16, 60, 64)).convert('RGB').tobytes()
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['cover_image_sha256'] == path.stem
    before = path.read_bytes()
    Image.new('RGB', (40, 48), (1, 2, 3)).save(path, lossless=True)
    assert not automatic_cover(folder, ctx.root)
    assert not frame_selection_service.load_frame_candidate(ctx.root, folder)
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0].get('cover_image_sha256') != path.stem
    path.write_bytes(before)
    ctx.store.index_recipes()
    assert ctx.store.recipe_details([identity])[0]['cover_image_sha256'] == path.stem
    video.write_bytes(video.read_bytes() + b'tamper')
    with pytest.raises(frame_selection_service.FrameSelectionError, match='原视频'):
        frame_selection_service.generate_frame_candidate(folder, out_dir=ctx.root, options=options)
    frame_review.discard(ctx, batch, identity)
    assert video.exists() and path.exists() and not stage.exists()
    assert Path(automatic_cover(folder, ctx.root)['image_path']) == path


def test_douyin_playback_binds_original_id_duration_and_cleans_staging(kitchen, monkeypatch):
    from bili_recipe_notes import douyin, playback_stills
    from bili_recipe_notes.review_policy import read_review_inputs

    ctx, folder, _ = kitchen
    url = 'https://www.douyin.com/video/7123456789012345678'
    recipe = read_json(folder / 'recipe.json')
    atomic_write_json(folder / 'recipe.json', dict(recipe, source_url=url))
    atomic_write_json(folder / 'source.json', dict(source_url=url, duration=4))
    staged = []
    info = dict(id='7123456789012345678', duration=4.)

    def download(requested, dest):
        assert requested == url and not dest.exists()
        staged.append(dest)
        dest.write_bytes((folder / 'media/video.mkv').read_bytes())
        return info

    monkeypatch.setattr(douyin, 'download', download)
    sample = [{'time': 1.2, 'text': '鸡蛋下锅'}]
    frame = playback_stills.capture(ctx, folder, sample)['frames'][0]
    assert frame['url'] == url and not staged[0].parent.exists()
    assert playback_stills.checked_line(read_review_inputs(folder), frame)['text'] == '鸡蛋下锅'
    candidates = playback_stills.sample(ctx, folder, [1.2, 2.5, 2.0])
    assert not staged[1].parent.exists() and 'frames' not in candidates
    label = {'index': 0, 'text': '鸡蛋下锅'}
    assert playback_stills.cite(folder, candidates, [label])['frames'] == [frame]
    whole = candidates['candidates'][2]
    assert type(whole['time']) is int and whole['time'] == 2
    assert playback_stills.cite(folder, candidates, [dict(label, index=2)])['frames'][0]['time'] == 2
    for invalid in [[label, label], [dict(label, index=-1)], [dict(label, index=True)], [label] * 25]:
        with pytest.raises(ValueError):
            playback_stills.cite(folder, candidates, invalid)
    candidates['candidates'][0]['time'] = 1.5
    with pytest.raises(ValueError, match='改变'):
        playback_stills.cite(folder, candidates, [label])
    for changed in [dict(duration=2.6), dict(id='1', duration=4.)]:
        info.update(changed)
        with pytest.raises(ValueError, match='已改变'):
            playback_stills.capture(ctx, folder, sample)
        assert not staged[-1].parent.exists()
    monkeypatch.setattr(douyin, 'saved_video', lambda *a: folder / 'media/video.mkv')
    assert playback_stills.capture(ctx, folder, sample)['frames'][0]['sha256'] == frame['sha256']
    assert len(staged) == 4
    atomic_write_json(folder / 'source.json', dict(source_url=url + '1', duration=4))
    with pytest.raises(ValueError, match='作品编号'):
        playback_stills.capture(ctx, folder, sample)


def test_raw_preview_reuses_only_unchanged_source_after_generation(kitchen, monkeypatch):
    from bili_recipe_notes import douyin, playback_stills
    from bili_recipe_notes.review_policy import read_review_inputs, review_content_fingerprint

    ctx, folder, _ = kitchen
    url = 'https://www.douyin.com/video/7123456789012345678'
    recipe = dict(read_json(folder / 'recipe.json'), source_url=url)
    (folder / 'recipe.json').unlink()
    source = dict(source_url=url, duration=4)
    atomic_write_json(folder / 'source.json', source)
    atomic_write_json(folder / 'job.json', dict(source_url=url))
    monkeypatch.setattr(douyin, 'saved_video', lambda *a: folder / 'media/video.mkv')
    original = {p: p.read_bytes() for p in folder.glob('*.json')}
    with pytest.raises(ValueError, match='库内'):
        playback_stills.sample(ctx, folder, [1.2])
    sampled = playback_stills.sample(ctx, folder, [1.2, 3.2], raw_source=True)
    labels = [dict(index=0, text='鸡蛋下锅')]
    assert sampled['raw_source'] and sampled['fingerprint'] == review_content_fingerprint(folder)
    with pytest.raises(ValueError, match='正式菜谱'):
        playback_stills.cite(folder, sampled, labels)
    assert original == {p: p.read_bytes() for p in folder.glob('*.json')}
    atomic_write_json(folder / 'recipe.json', recipe)
    with pytest.raises(ValueError, match='已有菜谱'):
        playback_stills.sample(ctx, folder, [1.2], raw_source=True)
    cited = playback_stills.cite(folder, sampled, labels)
    assert cited['fingerprint'] == review_content_fingerprint(folder) != sampled['fingerprint']
    assert playback_stills.checked_line(read_review_inputs(folder), cited['frames'][0])['start'] == 1.2
    with pytest.raises(ValueError, match='超出'):
        playback_stills.cite(folder, sampled, [dict(index=1, text='收汁')])
    tamper = deepcopy(sampled)
    tamper['candidates'][0]['time'] = 1.4
    with pytest.raises(ValueError, match='改变'):
        playback_stills.cite(folder, tamper, labels)
    with pytest.raises(ValueError, match='改变'):
        playback_stills.cite(folder, dict(playback_stills.sample(ctx, folder, [1.2]), raw_source=True), labels)
    for path, changed in [('source.json', dict(source, duration=5)), ('transcript.json', [dict(text='换了内容')]),
                          ('recipe.json', dict(recipe, dish_id='another'))]:
        p = folder / path
        old = p.read_bytes()
        atomic_write_json(p, changed)
        with pytest.raises(ValueError):
            playback_stills.cite(folder, sampled, labels)
        p.write_bytes(old)
    (folder / 'recipe.json').unlink()
    (folder / 'job.json').unlink()
    (folder / 'job.json').symlink_to(folder / 'source.json')
    with pytest.raises(ValueError, match='符号链接'):
        playback_stills.sample(ctx, folder, [1.2], raw_source=True)


def test_dense_playback_captions_keep_fixed_image_budget(kitchen, monkeypatch):
    from bili_recipe_notes import playback_stills
    from bili_recipe_notes.review_policy import read_review_inputs

    ctx, folder, _ = kitchen
    inputs = read_review_inputs(folder)

    def stream(_ctx, url, positions):
        for i, when in enumerate(positions):
            yield Image.new('RGB', (80, 64), (i * 9, 37, 45)), dict(time=when, pts=i)

    monkeypatch.setattr(step_media, '_playback_frames', stream)
    candidates = playback_stills.sample(ctx, folder, [1 + i / 20 for i in range(25)])
    labels = [dict(index=i, text=f'第{i}条字幕') for i in range(25)]
    selected = playback_stills.cite(folder, candidates, labels[:24])['frames']
    assert len(selected) == 24
    size = sum(len(playback_stills.image_bytes(frame)) for frame in selected)
    assert size < playback_stills._MAX_TOTAL_BYTES == 12 * 160 * 1024
    monkeypatch.setattr(playback_stills, '_MAX_TOTAL_BYTES', size)
    assert len(reading_review._source_lines(folder, inputs, selected)) == 25
    with pytest.raises(ValueError, match='24 个'):
        playback_stills.cite(folder, candidates, labels)
    with pytest.raises(ValueError, match='24 个'):
        reading_review._source_lines(folder, inputs, selected + selected[:1])
    monkeypatch.setattr(playback_stills, '_MAX_TOTAL_BYTES', size - 1)
    with pytest.raises(ValueError, match='总大小'):
        playback_stills.cite(folder, candidates, labels[:24])
    with pytest.raises(ValueError, match='总大小'):
        reading_review._source_lines(folder, inputs, selected)


def test_playback_citations_are_read_only_bounded_and_visible_offline(kitchen, monkeypatch, authorize_client):
    from bili_recipe_notes import playback_stills

    ctx, folder, identity = kitchen
    mock_answer(monkeypatch, answer('uncertain'))
    ai_review.review_recipe(folder)
    initial = {path: path.read_bytes() for path in folder.rglob('*')
               if path.is_file() and path.name != 'recipe.ai-review.json'}
    review = folder / 'recipe.ai-review.json'
    calls = []

    def stream(_ctx, url, positions):
        calls.append(url)
        assert positions == [1.2, 2]
        yield from step_media._frames(folder / 'media/video.mkv', {}, None, positions=positions)

    monkeypatch.setattr(step_media, '_playback_frames', stream)
    for t in [0, 3.5, float('nan'), True]:
        with pytest.raises(ValueError, match='超出'):
            playback_stills.capture(ctx, folder, [{'time': t, 'text': '盐'}])
    assert not calls
    captured = playback_stills.capture(ctx, folder, [
        {'time': 2, 'text': '翻动锅铲', 'observation': True}, {'time': 1.2, 'text': '盐五克'}])
    observation, caption = captured['frames']
    assert caption['time'] == 1.2 and observation['time'] == 2
    content = {'title': '炒蛋', 'ingredients': [['鸡蛋', '', [0]]],
               'seasonings': [['盐', '五克', [2]]], 'questions': [],
               'steps': [['翻炒', '把鸡蛋下锅炒，加入盐五克，翻动锅铲。', [0, 1, 2]]]}

    def prepare(evidence, dish=content):
        return reading_review.prepare_revision(folder, dish, review_sha256=file_sha256(review), evidence=evidence)

    for change in [dict(text='盐十克'), dict(time=2.1), dict(frame_pts=20),
                   dict(playback_still=observation['playback_still']), dict(url='BV13p411d7oR')]:
        with pytest.raises(ValueError, match='回看'):
            prepare({**captured, 'frames': [observation, {**caption, **change}]})
    with pytest.raises(ValueError, match='观察'):
        prepare(captured, dict(content, seasonings=[['盐', '五克', [1]]]))
    reading_review.save_revision(folder, prepare(captured), provider='codex')
    state = get_review_state(folder)
    active = reading_review.load_reading(folder, state)
    assert active and active['lines'][1]['observation']
    assert 'playback_still' in active['lines'][2] and active['lines'][2]['start'] == 1.2
    assert len(list_review_history(folder)) == 1
    assert all(path.read_bytes() == data for path, data in initial.items())
    assert not (folder / '.step-media').exists()
    assert ctx.store.index_recipes(pending_only=True)['indexed'] == 1
    mobile = ctx.store.recipe_details([identity])[0]
    assert '原片回看字幕' in mobile['steps'][0]['evidence']
    assert mobile['steps'][0]['start_time'] == 1 and mobile['steps'][0]['end_time'] == 3
    assert caption['playback_still'] not in str(mobile)
    app = create_app(ctx.store.project_root, out_dir=ctx.root, start_background_indexer=False)
    with TestClient(app) as client:
        authorize_client(client)
        base = f'/api/admin/v1/recipes/{identity}'
        detail = client.get(base).json()
        sources = detail['reading_sources']
        assert [source['kind'] for source in sources] == ['observation', 'frame']
        assert client.get(sources[1]['url']).content == playback_stills.image_bytes(caption)
        assert client.get(base + '/media/playback-' + '0' * 64).status_code == 404
        record = read_json(review)
        record['reading_suggestion']['source_captions'][1]['text'] = '盐十克'
        atomic_write_json(review, record)
        assert not reading_review.load_reading(folder)
        assert client.get(sources[1]['url']).status_code == 404
    assert len(calls) == 1
