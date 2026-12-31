"""Private corrections in the admin index and workbench, using synthetic recipes only."""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from PIL import Image

from bili_recipe_notes import ai_cooking_review, ai_corrections, ai_review, catalog, reading_review
from bili_recipe_notes import review_policy as policy
from bili_recipe_notes.file_cache import file_sha256
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.storage import atomic_write_json
from test_admin_library import ROOT, library, make_recipe
from test_ai_review import answer
from test_ai_review_ui import _open_page
from test_reading_review import suggestion


def _prepare_reading(folder, monkeypatch, *, notes=False, exact=False):
    recipe = folder / 'recipe.json'
    if not exact:
        original = json.loads(recipe.read_text())
        original['ingredients'][0]['amount'] = '20个'
        original['steps'][0]['action'] = '大火炒熟'
        atomic_write_json(recipe, original, backup=False)
    audit = answer()
    audit['evidence'][0]['text'] = '准备两个鸡蛋，中火炒熟。'
    audit['item_checks'].pop(1)
    audit['item_checks'][0].update(verdict='needs_review', reason='核对配料表里的鸡蛋数量')
    if not exact:
        audit['item_checks'][1].update(verdict='needs_review', reason='火力与转写有出入')
    ai_review.review_recipe(folder, prepared=ai_review.prepare_review(folder, audit))
    content = {**suggestion(), 'seasonings': [], 'steps': [['炒制', '中火炒熟。', [0]]],
               'questions': ['另附片外提示'] if notes else []}
    monkeypatch.setattr(reading_review, 'complete_markdown_prompt', lambda *a, **kw: json.dumps(content))
    first = reading_review.suggest_reading(folder, provider='local')
    reading_review.revise_reading(folder, content, generated_at=first['reading_suggestion']['generated_at'],
                                  captions=[{'line': 0, 'step': 0, 'text': audit['evidence'][0]['text']}])


def _correct(folder, *keys):
    prepared = ai_corrections.prepare_corrections(
        folder, review_sha256=file_sha256(folder / policy.AI_REVIEW_FILE_NAME),
        items={key: {'targets': [key], 'reason': '核对画面字幕与做法后纠正'} for key in keys},
    )
    ai_corrections.save_corrections(folder, prepared, provider='codex')


@pytest.mark.parametrize('notes', [True, False])
def test_partial_and_full_corrections_in_index_and_fallback(library, monkeypatch, notes):
    app, client, folder, identity = library
    store = app.state.store
    _prepare_reading(folder, monkeypatch, notes=notes)
    target = folder / policy.AI_REVIEW_FILE_NAME
    prepared = ai_cooking_review.prepare_cooking_review(folder, review_sha256=file_sha256(target),
                                                        edition='reading', verdict='ready')
    ai_cooking_review.save_cooking_review(folder, prepared, provider='codex')
    assert not store.index_recipes()['errors']
    original = {p: p.read_bytes() for p in folder.rglob('*') if p.is_file() and p != target}
    mobile = store.recipe_details([identity])[0]
    revision = store.current_revision()
    assert mobile['reading_suggestion'] and 'pending_item_ids' not in mobile

    def verify(count, status, issues, *, ready=True):
        pending = status == 'needs_review'
        for indexed in (True, False):
            with monkeypatch.context() as patch:
                if not indexed:
                    patch.setattr(catalog, 'browse', lambda *args: None)
                    patch.setattr(catalog, 'overview', lambda *args: None)
                overview = client.get(ROOT + '/overview').json()
                assert overview['counts']['review_corrected'] == int(count > 0)
                assert overview['counts']['review_pending'] == int(pending)
                card, = overview['recent']
                assert card['review_status'] == status and card['ai_corrected_count'] == count
                assert card['review_issues'] == issues and 'ai_corrections' not in card
                for scope, expected in [('corrected', count > 0), ('reviewed', False), ('pending', pending),
                                        ('confirmed', status == 'confirmed'), ('cook_ready', ready)]:
                    result = client.get(ROOT + '/recipes', params={'review_status': scope}).json()
                    assert result['total'] == int(expected)
                    assert result['items'] == ([card] if expected else [])
        return card

    verify(0, 'needs_review', 2)
    for index, key in enumerate(('ingredients:0', 'steps:0'), start=1):
        _correct(folder, key)
        delta = store.index_recipes(pending_only=True)
        assert delta['rebuilt'] == 1 and not delta['errors']
        assert delta['changed'] == 0 and store.current_revision() == revision
        assert store.recipe_details([identity])[0] == mobile
        detail = client.get(ROOT + f'/recipes/{identity}').json()
        assert detail['pending_item_ids'] == (['steps:0'] if index == 1 else [])
        assert detail['review']['ai_review']['status'] == 'needs_review'
        evidence, = detail['review']['ai_corrections'][key]['evidence']
        assert detail['reading_sources'][0]['sha256'] == evidence['sha256'] == file_sha256(folder / 'images/step.jpg')
        if index == 1:
            assert verify(1, 'needs_review', 1)['review_focus'] == ('questions' if notes else 'reading')
        else:
            assert verify(2, 'ai_corrected', None)['review_focus'] is None

    policy.set_ai_review_item_decision(folder, 'ingredients:0', 'needs_review', comment='人工要求再核')
    assert not store.index_recipes(pending_only=True)['errors']
    verify(1, 'needs_review', 1, ready=False)
    for key in ('ingredients:0', 'steps:0'):
        policy.set_ai_review_item_decision(folder, key, 'supported', comment='人工核对原稿')
    policy.complete_manual_ai_review(folder)
    assert not store.index_recipes(pending_only=True)['errors']
    verify(0, 'confirmed', None, ready=False)
    assert all(path.read_bytes() == data for path, data in original.items())


def test_correction_evidence_invalidation_and_recovery(library, monkeypatch):
    app, client, folder, identity = library
    store = app.state.store
    _prepare_reading(folder, monkeypatch)
    _correct(folder, 'ingredients:0', 'steps:0')
    assert not store.index_recipes()['errors']
    image = folder / 'images/step.jpg'
    original = image.read_bytes()
    for valid in (False, True):
        if valid:
            image.write_bytes(original)
        else:
            Image.new('RGB', (80, 60), 'blue').save(image)
        assert not store.scheduled_index(datetime.now().astimezone())['errors']
        corrected = client.get(ROOT + '/recipes?review_status=corrected').json()
        assert corrected['total'] == int(valid)
        menu, = store.recipe_details([identity])
        assert bool(menu.get('reading_suggestion')) == valid
        assert menu.get('pending_item_ids', []) == ([] if valid else ['ingredients:0', 'steps:0'])
        assert 'ai_corrections' not in menu and '核对画面字幕与做法后纠正' not in str(menu)


def test_verified_original_in_reviewed_queue_only(library, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app, client, folder, identity = library
    _prepare_reading(folder, monkeypatch, notes=True, exact=True)
    prepared = ai_corrections.prepare_corrections(
        folder, review_sha256=file_sha256(folder / policy.AI_REVIEW_FILE_NAME),
        items={'ingredients:0': {'targets': ['ingredients:0'], 'reason': '画面字幕与原稿用量相符', 'verify': True}},
    )
    ai_corrections.save_corrections(folder, prepared, provider='codex')
    assert not app.state.store.index_recipes(pending_only=True)['errors']
    card, = client.get(ROOT + '/recipes?review_status=reviewed').json()['items']
    assert card['id'] == identity and not card['ai_corrected_count'] and card['review_status'] == 'reviewed'
    assert not client.get(ROOT + '/recipes?review_status=corrected').json()['total']
    assert not client.get(ROOT + '/recipes?review_status=pending').json()['total']
    page = _open_page(app.state.store.out_dir)
    page.radio(key='ai_review_result_filter').set_value('AI 已核实').run()
    assert not page.exception
    selector = next(widget for widget in page.selectbox if widget.label == '核对用料或步骤')
    assert selector.options[0].startswith('AI 已核实') and selector.options[1].startswith('原稿有依据')
    assert any('画面字幕与原稿用量相符' in widget.value for widget in page.text)


def test_old_cards_migrate_in_place_then_refresh_just_the_corrected_recipe(library, tmp_path, monkeypatch):
    app, client, folder, identity = library
    store = app.state.store
    _prepare_reading(folder, monkeypatch)
    make_recipe(store.out_dir, '保留旧卡片', 'BV1xx411c7mD')
    assert not store.index_recipes()['errors']
    with store._write_connection() as connection:
        cards = dict(connection.execute('SELECT id, card_json FROM admin_recipe_cards'))
        connection.execute('DROP INDEX cards_corrected')
        connection.execute('ALTER TABLE admin_recipe_cards DROP COLUMN ai_corrected_count')
    cold = MobileSyncStore(tmp_path)
    with cold._connect() as connection:
        assert dict(connection.execute('SELECT id, card_json FROM admin_recipe_cards')) == cards
        assert connection.execute('SELECT sum(ai_corrected_count) FROM admin_recipe_cards').fetchone()[0] == 0
    _correct(folder, 'steps:0')
    result = cold.index_recipes(pending_only=True)
    assert result['rebuilt'] == 1 and not result['changed'] and not result['errors']
    card, = client.get(ROOT + '/recipes?review_status=corrected').json()['items']
    assert card['id'] == identity and card['ai_corrected_count'] == 1
    with cold._connect() as connection:
        old = connection.execute('SELECT id, card_json FROM admin_recipe_cards WHERE id != ?', (identity,)).fetchone()
        assert cards[old[0]] == old[1]
    # Before the first full index, report unknown totals but accurate per-page status.
    with cold._write_connection() as connection:
        connection.execute('DELETE FROM admin_recipe_cards')
    assert client.get(ROOT + '/overview').json()['counts']['review_corrected'] is None
    assert client.get(ROOT + '/recipes?review_status=corrected').json()['items'] == [card]


def test_legacy_workbench_separates_corrections_and_manual_decisions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = make_recipe(tmp_path)
    _prepare_reading(folder, monkeypatch)
    _correct(folder, 'ingredients:0')
    page = _open_page(tmp_path)
    assert not page.exception
    page.radio(key='ai_review_result_filter').set_value('AI 已纠正').run()
    selector = next(widget for widget in page.selectbox if widget.label == '核对用料或步骤')
    assert selector.value == 'steps:0'
    assert selector.options[0].startswith('AI 已纠正') and selector.options[1].startswith('待核实')
    selector.set_value('ingredients:0').run()
    assert not page.exception
    assert any('核对画面字幕与做法后纠正' in widget.value for widget in page.text)
    assert any('已人工确认 0 / 2 项' in widget.value for widget in page.caption)
    policy.set_ai_review_item_decision(folder, 'ingredients:0', 'needs_review', comment='人工要求再核')
    page.radio(key='ai_review_result_filter').set_value('待人工确认').run()
    selector = next(widget for widget in page.selectbox if widget.label == '核对用料或步骤')
    assert selector.options[0].startswith('人工标记待核实')
    assert not any('核对画面字幕与做法后纠正' in widget.value for widget in page.text)
