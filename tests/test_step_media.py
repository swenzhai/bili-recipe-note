import av
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from bili_recipe_notes import admin_settings, ai_review, ai_review_runner, frame_review, frame_selection_service
from bili_recipe_notes import dish_info, reading_review, step_media
from bili_recipe_notes.admin_common import AdminContext
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.mobile_api import create_app
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.review_policy import list_review_history, load_ai_review, set_ai_review_visibility
from bili_recipe_notes.storage import atomic_write_json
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


def stage_frames(ctx, identities, interval=None):
    operation = step_media.start_step_media_batch(ctx, identities, interval=interval)
    path = ctx.store.database_path.parent / 'admin-operations' / (operation['id'] + '.json')
    admin_settings._RUNNING[str(path)].join(20)
    return admin_settings.get_settings_operation(ctx, operation['id'])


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


def test_full_resolution_review_requires_both_passes_and_exact_video(kitchen):
    pytest.importorskip('external.video-frame-choose.video_frame_choose.pipeline')
    ctx, folder, identity = kitchen
    sampling = dict(coarse_limit=4, fine_limit=3, top_k=1, interval=0.4)
    operation = frame_review.start_review_batch(ctx, [identity], **sampling)
    batch = operation['id']
    admin_settings._RUNNING[str(ctx.store.database_path.parent / 'admin-operations' / (batch + '.json'))].join(30)
    options = dict(sampling, backend='reviewed', review_batch=batch)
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
        frame_review.assess(ctx, batch, identity, phase, opinions)
    view = frame_selection_service.generate_frame_candidate(folder, out_dir=ctx.root, options=options)
    assert view['status'] == 'ok' and view['timestamp'] in {row['context']['timestamp'] for row in frames}
    with Image.open(view['image_path']) as image:
        assert image.size == (80, 64)
    video = folder / 'media/video.mkv'
    video.write_bytes(video.read_bytes() + b'tamper')
    with pytest.raises(frame_selection_service.FrameSelectionError, match='原视频'):
        frame_selection_service.generate_frame_candidate(folder, out_dir=ctx.root, options=options)
    frame_review.discard(ctx, batch, identity)
    assert video.exists()
