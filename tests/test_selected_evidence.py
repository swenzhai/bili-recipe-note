from __future__ import annotations

import hashlib
import io
import json
import os
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from bili_recipe_notes import ai_review, reading_review, selected_evidence
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.review_policy import AI_REVIEW_FILE_NAME, get_review_state
from bili_recipe_notes.storage_maintenance import _frame_targets
from test_admin_library import ROOT, library, synthetic_uncertain_frame
from test_ai_review import answer


@pytest.fixture
def still(library):
    app, client, folder, identity = library
    root = app.state.store.out_dir
    (root / '.ai-review').mkdir(exist_ok=True)
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer('uncertain')))
    path, _ = synthetic_uncertain_frame(app, folder)
    manifest = json.loads(path.read_text())
    data = io.BytesIO()
    Image.new('RGB', (1000, 800), 'green').save(data, 'WEBP')
    digest = hashlib.sha256(data.getvalue()).hexdigest()
    image = root / '.frame-selection' / 'covers' / path.stem / f'{digest}.webp'
    image.parent.mkdir(parents=True)
    image.write_bytes(data.getvalue())
    manifest.update(status='ok', timestamp=8, image_path=image.relative_to(root / '.frame-selection').as_posix())
    path.write_text(json.dumps(manifest))
    return folder, path, image


def prepare(folder, frames, *, refs=None):
    content = {'title': '炒鸡蛋', 'ingredients': [['鸡蛋', '两个', [0]]], 'seasonings': [['盐', '3克', [1]]],
               'steps': [['下锅', '加盐，中火炒熟。', refs or [0, 1]]], 'questions': []}
    checks = {'frames': frames, 'fingerprint': get_review_state(folder)['content_fingerprint']}
    return reading_review.prepare_revision(folder, content, review_sha256=file_sha256(folder / AI_REVIEW_FILE_NAME),
                                           evidence=checks)


def test_original_selection_in_admin_and_incremental_menu(still, library, monkeypatch):
    app, client, _, identity = library
    store = app.state.store
    folder, manifest, image = still
    original = image.read_bytes()
    caption = selected_evidence.selected_frame(folder, sha256=image.stem, text='盐3克')
    observation = selected_evidence.selected_frame(folder, sha256=image.stem, text='鸡蛋已装盘', observation=True)
    revision = prepare(folder, [caption, observation], refs=[0, 1, 2])
    reading_review.save_revision(folder, revision, provider='codex')
    manifest.unlink()  # Switching displayed covers must not discard a cited original.
    assert image in reading_review.reading_dependencies(folder, get_review_state(folder))
    assert prepare(folder, [caption, observation], refs=[0, 1, 2])['source_captions'] == [caption, observation]
    assert reading_review.load_reading(folder)
    document = reading_review.reading_document(folder, json.loads((folder / 'recipe.json').read_text()),
                                               get_review_state(folder))
    assert document['steps'][0]['start_time'] == 0
    assert document['steps'][0]['end_time'] != 8
    assert '原片选帧字幕（8秒）' in document['steps'][0]['evidence']
    assert '原片选帧观察（8秒）' in document['steps'][0]['evidence']
    monkeypatch.setattr('bili_recipe_notes.index_checkpoint.fingerprint_is_stable', lambda _: True)
    monkeypatch.setattr('bili_recipe_notes.mobile_sync.fingerprint_is_stable', lambda _: True)
    assert not store.index_recipes()['errors']
    route = ROOT + f'/recipes/{identity}'
    detail = client.get(route).json()
    word, visual = detail['reading_sources']
    assert word['kind'] == 'frame' and word['start'] == 8 and word['used_by'] == ['盐', '下锅']
    assert visual['kind'] == 'observation' and visual['used_by'] == ['下锅']
    assert '盐3克' not in str(detail['transcript'])
    assert client.get(word['url']).content == original
    assert store.recipe_details([identity])[0]['seasonings'][0]['amount'] == '3克'
    for valid in (False, True):
        image.write_bytes(original if valid else b'different')
        assert client.get(word['url']).status_code == (200 if valid else 404)
        assert bool(client.get(route).json()['reading_sources']) is valid
        assert not store.scheduled_index(datetime.now().astimezone())['errors']
        assert bool(store.recipe_details([identity])[0]['seasonings']) is valid
        assert get_review_state(folder)['needs_confirmation']


def test_selected_frame_binding_and_locked_save(still):
    folder, path, image = still
    target = folder / AI_REVIEW_FILE_NAME
    before = target.read_bytes()
    caption = selected_evidence.selected_frame(folder, sha256=image.stem, text='盐3克')
    revision = prepare(folder, [caption])
    with pytest.raises(ValueError, match='引用重复'):
        prepare(folder, [caption, caption])
    for change in ({'time': 9}, {'time': True}, {'text': '盐5克'}, {'selected_frame': '../other'},
                   {'sha256': 'b' * 64}, {'selection_fingerprint': '0' * 64}):
        with pytest.raises(ValueError):
            prepare(folder, [{**caption, **change}])
    with pytest.raises(ValueError, match='只能补充'):
        prepare(folder, [selected_evidence.selected_frame(folder, sha256=image.stem, text='盐3克', observation=True)])
    manifest = json.loads(path.read_text())
    for changed in ({'source_type': 'generated', 'timestamp': None}, {'source_type': 'other'},
                    {'status': 'needs_review'}, {'source_url': 'other'}, {'fingerprint': 'expired'},
                    {'timestamp': None}, {'timestamp': -1}, {'timestamp': True}):
        path.write_text(json.dumps({**manifest, **changed}))
        with pytest.raises(ValueError):
            selected_evidence.selected_frame(folder, sha256=image.stem, text='盐3克')
    path.write_text(json.dumps({**manifest, 'timestamp': 0, 'source_type': 'video'}))
    assert selected_evidence.selected_frame(folder, sha256=image.stem, text='盐3克')['time'] == 0
    with pytest.raises(ValueError):
        reading_review.save_revision(folder, revision, provider='codex')
    assert target.read_bytes() == before
    path.write_text(json.dumps(manifest))
    reading_review.save_revision(folder, revision, provider='codex')
    state = get_review_state(folder)
    tampered = deepcopy(state)
    tampered['ai_review']['reading_suggestion']['source_captions'][0]['time'] = 0
    assert reading_review.load_reading(folder, tampered) is None
    original = image.rename(image.with_suffix('.moved'))
    image.symlink_to(original)
    assert reading_review.load_reading(folder) is None
    assert image not in reading_review.reading_dependencies(folder, state)
    image.unlink()
    original.rename(image)
    assert reading_review.load_reading(folder)


def test_old_evidence_image_survives_maintenance_and_revision(still, library):
    app, _, _, _ = library
    folder, path, image = still
    caption = selected_evidence.selected_frame(folder, sha256=image.stem, text='盐3克')
    reading_review.save_revision(folder, prepare(folder, [caption]), provider='codex')
    other = image.with_name('b' * 64 + '.webp')
    newest = image.with_name('f' * 64 + '.webp')
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=45)).timestamp()
    for frame in (image, other):
        frame.touch()
        os.utime(frame, (old, old))
    newest.touch()
    manifest = json.loads(path.read_text())
    manifest['image_path'] = manifest['image_path'].replace(image.stem, newest.stem)
    path.write_text(json.dumps(manifest))
    (image.parent / 'best.json').write_text(json.dumps(manifest))
    for current in (True, False):
        if not current:
            fresh = {'title': '鸡蛋', 'ingredients': [], 'seasonings': [],
                     'steps': [['炒蛋', '中火炒熟。', [0]]], 'questions': []}
            revision = reading_review.prepare_revision(folder, fresh, review_sha256=file_sha256(folder / AI_REVIEW_FILE_NAME))
            reading_review.save_revision(folder, revision, provider='codex')
        assert list(_frame_targets(app.state.store, {'versions': 1}, now, set())) == [('历史封面', other)]
