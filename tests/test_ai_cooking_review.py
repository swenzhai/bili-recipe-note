from __future__ import annotations

import json

import pytest

from bili_recipe_notes import ai_cooking_review as cooking
from bili_recipe_notes import ai_review, ai_review_runner as runner, catalog, reading_review, review_policy as policy
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.storage import atomic_write_json
from test_admin_library import ROOT, library
from test_ai_review import answer, write_recipe
from test_ai_review_runner import launch_without_worker
from test_reading_review import suggestion


def prepare(folder, **options):
    defaults = dict(edition='original', verdict='ready',
                    review_sha256=file_sha256(folder / policy.AI_REVIEW_FILE_NAME))
    return cooking.prepare_cooking_review(folder, **{**defaults, **options})


def test_operation_cues_only_change_navigation_and_keep_evidence(tmp_path, launch_without_worker):
    folder = write_recipe(tmp_path)
    review = folder / policy.AI_REVIEW_FILE_NAME
    transcript = folder / 'transcript.json'
    cues = [dict(start=0, end=2, text='准备两个鸡蛋，加少许盐，中火炒熟。'),
            dict(start=25, end=31, text='现在开始中火炒熟'), dict(start=36, end=40, text='盛出')]
    atomic_write_json(transcript, cues)
    originals = {f: f.read_bytes() for f in folder.iterdir()}
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer()))
    content = dict(title='炒鸡蛋', ingredients=[['鸡蛋', '两个', [0]]], seasonings=[['盐', '少许', [0]]],
                   steps=[['炒制', '加少许盐，中火炒熟', [0, 1]], ['装盘', '盛出', [2]]], questions=[])
    revision = reading_review.prepare_revision(folder, content, review_sha256=file_sha256(review))
    reading_review.save_revision(folder, revision, provider='codex')
    cooking.save_cooking_review(folder, prepare(folder, edition='reading'), provider='codex')
    before = policy.load_ai_review(folder)

    def timing(rows):
        return reading_review.prepare_step_timing(folder, rows, review_sha256=file_sha256(review))

    valid = dict(step=0, refs=[1])
    for bad in [[], [valid, valid], [None], [dict(valid, step=True)], [dict(valid, step=-1)],
                [dict(valid, unknown=True)]]:
        with pytest.raises(ValueError):
            timing(bad)
    for invalid in [[2], [], [0, 1], [1, 1], [True], [-1]]:
        with pytest.raises(ValueError):
            timing([dict(valid, refs=invalid)])
    payload = timing([valid])
    for change in [dict(content=content), dict(operation_cues=[dict(valid, refs=[0])])]:
        with pytest.raises(ValueError):
            reading_review.save_revision(folder, {**payload, **change}, provider='codex')
    assert policy.load_ai_review(folder) == before
    task = runner.start_ai_review_batch(tmp_path, reading=True, only_pending=False, reading_revisions={folder: payload})
    result = runner.run_ai_review_batch(tmp_path, task['batch_id'], task['run_token'])
    assert result['completed'] == 1, result
    after = policy.load_ai_review(folder)
    assert reading_review.save_revision(folder, payload, provider='codex') == after
    assert policy.list_review_history(folder)[0]['review'] == before
    assert after['reading_suggestion']['content'] == content
    assert after['item_checks'] == before['item_checks']
    assert cooking.load_cooking_review(folder)['verdict'] == 'ready'
    document = reading_review.reading_document(folder, json.loads((folder / 'recipe.json').read_text()),
                                              policy.get_review_state(folder))
    first, second = document['steps']
    assert (first['start_time'], first['end_time'], second['start_time']) == (25, 31, 36)
    assert all(cue['text'] in first['evidence'] for cue in cues[:2])
    assert all(f.read_bytes() == data for f, data in originals.items())
    with pytest.raises(ValueError, match='不能覆盖'):
        timing([dict(valid, refs=[0])])
    atomic_write_json(transcript, [*cues, dict(start=40, end=44, text='新增字幕')])
    with pytest.raises(ValueError, match='失效'):
        reading_review.save_revision(folder, payload, provider='codex')
    assert not reading_review.load_reading(folder)


def test_independent_cooking_queue_guards_versions_resumes_and_preserves_manual_inputs(tmp_path, launch_without_worker):
    a, b, c = [write_recipe(tmp_path, name) for name in ('a', 'b', 'c')]
    for folder in (a, b, c):
        ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, answer()))
    policy.set_ai_review_visibility(b, 'visible')
    policy.set_ai_review_item_decision(b, 'steps:0', 'supported', comment='明确炒熟')
    prior = policy.load_ai_review(b)
    original = {p: p.read_bytes() for p in b.iterdir() if p.is_file() and p.name != policy.AI_REVIEW_FILE_NAME}
    checks = {a: prepare(a), b: prepare(b, verdict='reference', reason='调味量未交代'), c: prepare(c)}
    for mix in [dict(reading=True), dict(folders=[c]), dict(cover_reviews=checks), dict(prepared_reviews=checks),
                dict(reading_revisions=checks), dict(retry_failed=True)]:
        with pytest.raises(ValueError):
            runner.start_ai_review_batch(tmp_path, cooking_reviews=checks, **mix)
    task = runner.start_ai_review_batch(tmp_path, cooking_reviews=checks, run_limit=1)
    policy.set_ai_review_visibility(a, 'hidden')
    result = runner.run_ai_review_batch(tmp_path, task['batch_id'], task['run_token'])
    assert result['failed'] == 1 and result['status'] == 'paused'
    assert policy.get_review_state(a)['hidden'] and not cooking.load_cooking_review(a)
    resumed = runner.resume_ai_review_batch(tmp_path, task['batch_id'], run_limit=0)
    result = runner.run_ai_review_batch(tmp_path, task['batch_id'], resumed['run_token'])
    assert result['completed'] == 2 and result['failed'] == 1
    assert result['items'][1]['cooking_verdict'] == 'reference' and result['items'][2]['cooking_verdict'] == 'ready'
    assert runner.start_ai_review_batch(tmp_path, cooking_reviews={b: checks[b], c: checks[c]})['total'] == 0
    assert runner.start_ai_review_batch(tmp_path, retry_failed=True)['total'] == 0
    current = policy.load_ai_review(b)
    assert {k: v for k, v in current.items() if k != 'cooking_review'} == prior
    assert cooking.save_cooking_review(b, checks[b], provider='codex') == current
    assert policy.list_review_history(b)[0]['review'] == prior
    assert not policy.get_review_state(b)['manual_completed']
    assert all(p.read_bytes() == data for p, data in original.items())
    policy.set_ai_review_item_decision(b, 'steps:0', 'needs_review', comment='再核对')
    assert cooking.load_cooking_review(b) is None
    with pytest.raises(ValueError):
        prepare(b)


def test_stale_and_malformed_cooking_assessments_do_not_appear(tmp_path):
    folder = write_recipe(tmp_path)
    decision = answer()
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision))
    for bad in [dict(edition='reading'), dict(edition='other'), dict(verdict='passed'), dict(verdict='reference'),
                dict(reason=' '), dict(reason='x' * 251), dict(review_sha256='0' * 64)]:
        with pytest.raises(ValueError):
            prepare(folder, **bad)
    draft = prepare(folder, reason='按片中示范')
    with pytest.raises(ValueError):
        cooking.save_cooking_review(folder, {**draft, 'decision': {**draft['decision'], 'reason': '被改动'}},
                                    provider='codex')
    policy.set_ai_review_visibility(folder, 'visible')
    with pytest.raises(ValueError):
        cooking.save_cooking_review(folder, draft, provider='codex')
    saved = cooking.save_cooking_review(folder, prepare(folder), provider='codex')
    path = folder / policy.AI_REVIEW_FILE_NAME
    for edited in [False, {}, {'verdict': 'ready'}, {**saved['cooking_review'], 'reason': '失效'}]:
        atomic_write_json(path, {**saved, 'cooking_review': edited})
        assert cooking.load_cooking_review(folder) is None
    atomic_write_json(path, saved)
    recipe = folder / 'recipe.json'
    atomic_write_json(recipe, {**json.loads(recipe.read_text()), 'cover_image_path': 'cover.jpg', 'rating': 5})
    assert cooking.load_cooking_review(folder)['verdict'] == 'ready'
    decision['item_checks'][0].update(verdict='needs_review', reason='数量待核')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, decision), only_pending=False)
    assert not cooking.load_cooking_review(folder)
    other = write_recipe(tmp_path, 'hidden')
    ai_review.review_recipe(other, prepared=ai_review.prepare_review(other, answer('uncertain')))
    with pytest.raises(ValueError):
        prepare(other)


@pytest.mark.parametrize('reading', [False, True])
def test_cooking_review_stays_independent_of_pending_queue_menu_and_image_layout(library, monkeypatch, reading):
    app, client, folder, identity = library
    store = app.state.store
    audit = answer()
    audit['item_checks'].pop(1)
    audit['item_checks'][0].update(verdict='needs_review', reason='原稿数量待核')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, audit))
    content = {**suggestion(), 'seasonings': [], 'steps': [['炒制', '中火炒熟。', [0]]]}
    if reading:
        monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *args, **options: json.dumps(content))
        reading_review.suggest_reading(folder, provider='local')
    assert not store.index_recipes()['errors']
    before = store.recipe_details([identity])[0]
    edition = 'reading' if reading else 'original'
    verdict = 'ready' if reading else 'reference'
    fields = dict(edition=edition, verdict=verdict, reason='按整理稿备料' if reading else '数量待核')
    cooking.save_cooking_review(folder, prepare(folder, **fields), provider='codex')
    assert store.index_recipes(pending_only=True)['changed'] == 0
    assert store.recipe_details([identity])[0] == before
    store.set_recipe_publications({identity: False})
    detail = client.get(ROOT + f'/recipes/{identity}').json()
    assert detail['review']['needs_confirmation'] and not detail['review']['manual_completed']
    assert detail['cooking_review'] == fields
    for indexed in (True, False):
        with monkeypatch.context() as patch:
            if not indexed:
                patch.setattr(catalog, 'browse', lambda *a: None)
            for scope, expected in [('pending', 1), ('reviewed', 0), ('confirmed', 0),
                                    ('cook_ready', int(reading)), ('cook_reference', int(not reading))]:
                rows = client.get(ROOT + '/recipes?review_status=' + scope).json()
                assert rows['total'] == expected
                if expected:
                    assert rows['items'][0]['cooking_review'] == fields
                    assert not rows['items'][0]['published']
    if reading:
        old = policy.load_ai_review(folder)['reading_suggestion']
        reading_review.revise_reading(folder, {**content, 'questions': ['配料数量仍有疑问。']},
                                      generated_at=old['generated_at'], captions=[])
    else:
        atomic_write_json(folder / 'transcript.json', [])
    assert not cooking.load_cooking_review(folder)
    assert not store.index_recipes()['errors']
    assert not client.get(ROOT + '/recipes?review_status=cook_' + verdict).json()['total']
    assert not client.get(ROOT + f'/recipes/{identity}').json()['cooking_review']
    assert not store.recipe_details([identity]) and not store.list_indexed_recipes()[0]['published']
