"""Cold process checks against synthetic libraries and actual SQLite snapshots."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from bili_recipe_notes import index_checkpoint, index_queue
from bili_recipe_notes.admin_common import AdminContext
from bili_recipe_notes.database_backup import backup_database, restore_database
from bili_recipe_notes.file_cache import clear_file_cache
from bili_recipe_notes.indexing_service import RecipeIndexSupervisor
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.review_policy import set_ai_review_visibility
from bili_recipe_notes.storage import atomic_write_json
from test_admin_library import synthetic_uncertain_frame
from test_mobile_sync import _ai_review, _paired, _recipe
from test_multi_dish_library import collection


@pytest.fixture(autouse=True)
def settled(monkeypatch):
    # Simulate restarting after the filesystem timestamp settling window.
    monkeypatch.setattr(index_checkpoint, 'fingerprint_is_stable', lambda _: True)


def restart(project):
    clear_file_cache()
    store = MobileSyncStore(project)
    service = RecipeIndexSupervisor(store)
    asyncio.run(service.run_once())
    state = service.snapshot()
    assert state['status'] == 'ok', state
    return store, state['last_result']


def identity(folder):
    return json.loads((folder / 'sync-meta.json').read_text())['recipe_id']


def update_title(folder, title, *, queue=False):
    path = folder / 'recipe.json'
    data = {**json.loads(path.read_text()), 'title': title}
    if queue:
        atomic_write_json(path, data)
    else:
        path.write_text(json.dumps(data))


def test_restart_uses_persisted_menu_without_walking_reading_decoding_or_relocating(tmp_path, monkeypatch):
    folder = _recipe(tmp_path, '热菜/番茄')
    _recipe(tmp_path, '旧版/番茄')
    _recipe(tmp_path, '凉菜/黄瓜', cid='202')
    hidden = _recipe(tmp_path, '其他/不展示', cid='303')
    _ai_review(hidden)
    collection(tmp_path)
    raw = tmp_path / 'data/recipes/未完成'
    raw.mkdir()
    (raw / 'job.json').write_text('{}')
    store = MobileSyncStore(tmp_path)
    manifest, _ = synthetic_uncertain_frame(SimpleNamespace(state=SimpleNamespace(store=store)), folder)
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), 'status': 'ok'}))
    result = store.index_recipes()
    assert result['rebuilt'] == 6 and not result['errors']
    revision = store.current_revision()

    def unexpected(*args, **kwargs):
        pytest.fail('cold process must reuse the committed snapshot')

    for target in ('bili_recipe_notes.mobile_sync.relocate_value', 'bili_recipe_notes.mobile_sync.read_json_cached',
                   'bili_recipe_notes.index_checkpoint.iter_output_folders', 'bili_recipe_notes.sync_index.iter_output_folders',
                   'bili_recipe_notes.frame_selection_service._image', 'bili_recipe_notes.sync_index.reconcile_assets'):
        monkeypatch.setattr(target, unexpected)
    monkeypatch.setattr(MobileSyncStore, '_candidate_for_folder', unexpected)
    cold, result = restart(tmp_path)
    assert result == {'mode': 'startup', 'checked': 6, 'changed': 0, 'rebuilt': 0, 'deleted': 0, 'errors': []}
    assert cold.current_revision() == revision and not cold._recipe_candidates
    assert cold.index_recipes(pending_only=True)['idle']
    rows = AdminContext(cold, None).rows()
    assert len(rows) == 5 and [r['id'] for r in rows if r['hidden']] == [identity(hidden)]
    assert cold.management_recipe_folder(identity(hidden)) == hidden
    assert not cold.recipe_details([identity(hidden)])


def test_idle_poll_does_not_wait_for_another_full_scan(tmp_path, monkeypatch):
    store = MobileSyncStore(tmp_path)
    monkeypatch.setattr(store, 'index_lock', lambda: pytest.fail('idle poll requested index lock'))
    assert store.index_recipes(pending_only=True)['idle']


@pytest.mark.parametrize('book', [True, False])
def test_legacy_page_and_bv_collisions_keep_the_published_id_and_separate_new_sources(tmp_path, book):
    def add(name, second):
        folder = _recipe(tmp_path, name, bvid='BV1ZW411x7AZ' if second else 'BV1ZW411x7aZ', cid='')
        if book:
            (folder / 'job.json').unlink()
            recipe = json.loads((folder / 'recipe.json').read_text())
            recipe['source_url'] = 'pdf:///书.pdf#page=' + ('16' if second else '3')
            atomic_write_json(folder / 'recipe.json', recipe)
        return folder

    original = add('第一道', False)
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    first = identity(original)
    device, _ = _paired(store)
    cursor = store.current_revision()
    archived = (original / 'sync-meta.json').read_bytes()
    second = add('第二道', True)
    (second / 'sync-meta.json').write_bytes(archived)
    index_queue.notify(second / 'recipe.json', {})
    report = store.index_recipes(pending_only=True)
    assert not report['errors'] and not report['duplicates']
    assert report['changed'] == 1 and report['deleted'] == 0
    added, = store.sync(device, cursor, [])['changes']
    other = added['entity_id']
    assert added['action'] == 'upsert' and other != first
    assert store.management_recipe_folder(first) == original
    assert store.management_recipe_folder(other) == second
    assert (second / 'sync-meta.json').read_bytes() == (original / 'sync-meta.json').read_bytes() == archived
    payload = store.recipe_details([other])[0]
    assert payload['title'] == '第二道' and payload['id'] == other
    assert {asset['recipe_id'] for asset in payload['assets']} == {other}
    store.set_recipe_publications({other: False})
    new = second.rename(second.with_name('移到这里'))
    assert not store.recipe_visibility_states([new])[str(new)]['published']
    restarted, report = restart(tmp_path)
    assert restarted.management_recipe_folder(other) == new and report['deleted'] == 0
    assert not restarted.recipe_details([other])
    restarted.set_recipe_publications({other: True})
    copy = add('第二道新版', True)
    result = restarted.index_recipes()
    assert result['indexed'] == 2 and result['duplicates'][0]['recipe_id'] == other
    assert restarted.management_recipe_folder(other) == copy
    set_ai_review_visibility(copy, 'hidden')
    assert restarted.index_recipes(pending_only=True)['deleted'] == 1
    assert [row['id'] for row in restarted.list_recipes()] == [first]
    set_ai_review_visibility(copy, 'visible')
    original.rename(tmp_path / '移走')
    assert restarted.index_recipes()['deleted'] == 1
    assert [row['id'] for row in restarted.list_recipes()] == [other]
    assert restarted.index_recipes()['changed'] == 0


def test_legacy_id_stays_with_removed_video_until_it_returns(tmp_path):
    first = _recipe(tmp_path, '原菜', bvid='BV1ZW411x7aZ', cid='')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    old_id = identity(first)
    store.set_recipe_publications({old_id: False})
    moved = first.rename(tmp_path / '移出菜谱库')
    assert store.index_recipes()['deleted'] == 1
    second = _recipe(tmp_path, '后来添加', bvid='BV1ZW411x7AZ', cid='')
    cold, result = restart(tmp_path)
    assert result['changed'] == 1 and identity(second) == old_id
    added, = cold.list_recipes()
    assert added['id'] != old_id and added['title'] == '后来添加'
    moved.rename(first)
    cold, result = restart(tmp_path)
    assert not result['errors'] and cold.management_recipe_folder(old_id) == first
    assert not cold.recipe_visibility_states([first])[str(first)]['published']
    assert [row['id'] for row in cold.recipe_details([old_id, added['id']])] == [added['id']]


def test_failed_legacy_copy_only_protects_its_own_menu_entry(tmp_path):
    first = _recipe(tmp_path, '第一道', bvid='BV1ZW411x7aZ')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    second = _recipe(tmp_path, '第二道', bvid='BV1ZW411x7AZ')
    store.index_recipes()
    first_id = identity(first)
    titles = {row['title']: row['id'] for row in store.list_management_recipes()}
    assert titles['第一道'] == first_id and titles['第二道'] != first_id
    update_title(first, '只更新第一道', queue=True)
    path = second / 'recipe.json'
    recipe = json.loads(path.read_text())
    atomic_write_json(path, {**recipe, 'source_url': 'https://[无效的链接'})
    report = store.index_recipes(pending_only=True)
    assert len(report['errors']) == 1 and report['changed'] == 1 and not report['deleted']
    assert store.recipe_details([first_id])[0]['title'] == '只更新第一道'
    assert store.recipe_details([titles['第二道']])[0]['title'] == '第二道'
    atomic_write_json(path, {**recipe, 'title': '第二道已恢复'})
    assert store.index_recipes(pending_only=True)['changed'] == 1
    assert store.recipe_details([titles['第二道']])[0]['title'] == '第二道已恢复'


def test_visibility_one_folder_is_indexed_and_does_not_resolve_unrelated_paths(tmp_path, monkeypatch):
    first = _recipe(tmp_path, '一')
    _recipe(tmp_path, '二', cid='202')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    store.set_recipe_publications({identity(first): False})
    store.set_video_classifications([json.loads((first / 'recipe.json').read_text())['source_url']], 'technique')
    monkeypatch.setattr('bili_recipe_notes.mobile_sync.resolve_stored_path', lambda *a: pytest.fail('library walk'))
    state = store.recipe_visibility_states([first])[str(first)]
    assert not state['published'] and state['source_classification'] == 'technique'
    renamed = first.rename(first.with_name('改名'))
    assert not store.recipe_visibility_states([renamed])[str(renamed)]['published']


def test_restart_combines_queue_with_offline_edits_and_preserves_newer_tokens(tmp_path, monkeypatch):
    a, b, c = [_recipe(tmp_path, name, cid=str(i)) for i, name in enumerate('abc', 1)]
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    store.set_recipe_publications({identity(a): False})
    update_title(a, '新标题', queue=True)
    (b / 'images/step.jpg').write_bytes(b'replaced')
    original = MobileSyncStore._candidate_for_folder
    visited = []

    def build(self, folder):
        visited.append(folder)
        result = original(self, folder)
        if folder == a:
            update_title(a, '并发编辑', queue=True)
        return result

    monkeypatch.setattr(MobileSyncStore, '_candidate_for_folder', build)
    cold, result = restart(tmp_path)
    assert result['mode'] == 'startup' and result['rebuilt'] == result['changed'] == 2
    assert visited == [a, b] and c not in visited
    assert not cold.recipe_details([identity(a)])
    assert cold.recipe_details([identity(b)])[0]['steps'][0]['image_sha256'] == hashlib.sha256(b'replaced').hexdigest()
    monkeypatch.setattr(MobileSyncStore, '_candidate_for_folder', original)
    assert cold.index_recipes(pending_only=True)['changed'] == 1
    assert cold.index_recipes(pending_only=True)['idle']
    assert next(r for r in cold.list_management_cards() if r['id'] == identity(a))['title'] == '并发编辑'
    assert restart(tmp_path)[1]['rebuilt'] == 0


def test_offline_add_move_remove_shared_asset_and_tombstone(tmp_path):
    first = _recipe(tmp_path, '作者/一')
    other = _recipe(tmp_path, '作者/二', cid='222')
    _recipe(tmp_path, '保留', cid='333')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    ids = identity(first), identity(other)
    device, _ = _paired(store)
    cursor = store.current_revision()
    first.rename(tmp_path / 'removed')
    moved = other.rename(other.with_name('三'))
    new = _recipe(tmp_path, '新作者/菜', cid='444')
    cold, result = restart(tmp_path)
    assert result['mode'] == 'startup' and result['deleted'] == 1 and result['rebuilt'] == 2
    assert cold.management_recipe_folder(ids[1]) == moved and identity(new) in {r['id'] for r in cold.list_recipes()}
    assert not cold.recipe_details([ids[0]])
    assert cold.asset_path(hashlib.sha256(b'fake-jpeg').hexdigest())[0].is_file()
    assert [(r['entity_id'], r['action']) for r in cold.sync(device, cursor, [])['changes']
            if r['entity_id'] == ids[0]] == [(ids[0], 'delete')]
    assert restart(tmp_path)[1]['rebuilt'] == 0


def test_raw_output_reappears_and_deleted_recipe_is_rediscovered(tmp_path):
    folder = _recipe(tmp_path, '旧稿')
    store = MobileSyncStore(tmp_path)
    recipe = folder / 'recipe.json'
    saved = recipe.read_bytes()
    store.index_recipes()
    recipe.unlink()
    assert restart(tmp_path)[1]['deleted'] == 1
    assert restart(tmp_path)[1]['rebuilt'] == 0
    recipe.write_bytes(saved)
    cold, result = restart(tmp_path)
    assert result['changed'] == 1 and cold.recipe_details([identity(folder)])
    raw = _recipe(tmp_path, '未完成', cid='200')
    path = raw / 'recipe.json'
    content = path.read_bytes()
    path.unlink()
    assert restart(tmp_path)[1]['rebuilt'] == 0
    path.write_bytes(content)
    assert restart(tmp_path)[1]['changed'] == 1


def test_new_duplicate_and_removal_choose_only_related_folders(tmp_path):
    first = _recipe(tmp_path, '旧')
    os.utime(first / 'recipe.json', (100, 100))
    _recipe(tmp_path, '无关', cid='222')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    new = _recipe(tmp_path, '新')
    cold, result = restart(tmp_path)
    assert result['mode'] == 'startup' and len(result['duplicates']) == 1
    assert cold.management_recipe_folder(identity(first)) == new
    new.rename(tmp_path / 'removed')
    cold, result = restart(tmp_path)
    assert result['mode'] == 'startup' and result['rebuilt'] == 1 and result['deleted'] == 0
    assert cold.management_recipe_folder(identity(first)) == first


def test_cover_image_corruption_and_repair_without_new_manifest(tmp_path):
    folder = _recipe(tmp_path, '封面')
    store = MobileSyncStore(tmp_path)
    manifest, image = synthetic_uncertain_frame(SimpleNamespace(state=SimpleNamespace(store=store)), folder)
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), 'status': 'ok'}))
    data = image.read_bytes()
    store.index_recipes()
    digest = hashlib.sha256(data).hexdigest()
    assert store.recipe_details([identity(folder)])[0]['cover_image_sha256'] == digest
    image.write_bytes(b'broken')
    cold, result = restart(tmp_path)
    assert result['changed'] == 1 and not cold.recipe_details([identity(folder)])[0].get('cover_image_sha256')
    image.write_bytes(data)
    cold, result = restart(tmp_path)
    assert result['changed'] == 1 and cold.recipe_details([identity(folder)])[0]['cover_image_sha256'] == digest


def test_manual_hide_stale_review_and_unpublished_menu_are_independent(tmp_path):
    folder = _recipe(tmp_path, '审核')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    key = identity(folder)
    store.set_recipe_publications({key: False})
    _ai_review(folder)
    cold, result = restart(tmp_path)
    assert result['deleted'] == 1 and cold.list_management_cards()[0]['hidden']
    (folder / 'transcript.json').write_text('[]')
    cold, result = restart(tmp_path)
    assert result['changed'] == 1 and not cold.list_management_cards()[0]['hidden']
    assert not cold.recipe_details([key])
    set_ai_review_visibility(folder, 'hidden')
    assert restart(tmp_path)[0].list_management_cards()[0]['hidden']
    set_ai_review_visibility(folder, 'visible')
    cold, _ = restart(tmp_path)
    assert not cold.list_management_cards()[0]['hidden'] and not cold.recipe_details([key])


def test_simple_pending_poll_stays_bounded_and_respects_priority(tmp_path):
    folder = _recipe(tmp_path, 'first')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    with store._write_connection() as connection:
        for i in range(101):
            index_queue.enqueue(connection, f'removed-{i}')
    update_title(folder, '优先', queue=True)
    result = store.index_recipes(pending_only=True, priority_folder=folder.name)
    assert result['mode'] == 'pending' and not result['errors']
    assert store.recipe_details([identity(folder)])[0]['title'] == '优先'
    with store._connect() as connection:
        assert {row[0] for row in connection.execute('SELECT folder FROM index_queue')} == {'removed-99', 'removed-100'}


def test_collection_fallback_consumes_full_snapshot_but_keeps_late_edits_and_failures(tmp_path, monkeypatch):
    parent, _ = collection(tmp_path)
    late, broken, other = [_recipe(tmp_path, name, cid=str(i)) for i, name in enumerate(('a', 'b', 'c'), 201)]
    store = MobileSyncStore(tmp_path)
    assert not store.index_recipes()['errors']
    with store._write_connection() as connection:
        index_queue.enqueue(connection, parent.name)
        for i in range(100):
            index_queue.enqueue(connection, f'removed-{i}')
    update_title(late, '第一次', queue=True)
    update_title(other, '批次末尾', queue=True)
    original = (broken / 'recipe.json').read_bytes()
    (broken / 'recipe.json').write_bytes(b'{')
    index_queue.notify(broken / 'recipe.json', {})
    scan = store._index_recipes

    def scan_then_edit(**kwargs):
        assert kwargs['folders'] is None
        result = scan(**kwargs)
        update_title(late, '第二次', queue=True)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, '_index_recipes', scan_then_edit)
        result = store.index_recipes(pending_only=True)
    assert result['mode'] == 'full' and len(result['errors']) == 1
    assert store.recipe_details([identity(other)])[0]['title'] == '批次末尾'
    with store._connect() as connection:
        assert {row[0] for row in connection.execute('SELECT folder FROM index_queue')} == {'a', 'b'}
    (broken / 'recipe.json').write_bytes(original)
    assert not store.index_recipes(pending_only=True)['errors']
    assert store.recipe_details([identity(late)])[0]['title'] == '第二次'
    assert store.index_recipes(pending_only=True)['idle']


def test_failure_keeps_last_good_menu_and_pending_retry_while_other_changes_commit(tmp_path):
    a, b = [_recipe(tmp_path, name, cid=str(i)) for i, name in enumerate('ab', 1)]
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    corrupt = a / 'recipe.json'
    original = corrupt.read_bytes()
    corrupt.write_text('{')
    update_title(b, '仍可提交')
    cold = MobileSyncStore(tmp_path)
    supervisor = RecipeIndexSupervisor(cold)
    asyncio.run(supervisor.run_once())
    assert supervisor.snapshot()['status'] == 'degraded'
    assert cold.recipe_details([identity(a)])[0]['title'] == 'a'
    assert cold.recipe_details([identity(b)])[0]['title'] == '仍可提交'
    with cold._connect() as connection:
        assert dict(connection.execute('SELECT folder,token FROM index_queue')).keys() == {'a'}
    corrupt.write_bytes(original)
    update_title(a, '已恢复')
    asyncio.run(supervisor.run_once())
    assert supervisor.snapshot()['status'] == 'ok'
    assert cold.recipe_details([identity(a)])[0]['title'] == '已恢复'
    assert cold.index_recipes(pending_only=True)['idle']


def test_hidden_only_card_survives_cold_error_and_can_be_restored(tmp_path):
    folder = _recipe(tmp_path, '单独保留')
    _ai_review(folder)
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    recipe = folder / 'recipe.json'
    original = recipe.read_bytes()
    recipe.write_text('{')
    cold = MobileSyncStore(tmp_path)
    assert cold.scheduled_index(datetime.now().astimezone())['errors']
    assert cold.list_management_cards()[0]['hidden']
    recipe.write_bytes(original)
    set_ai_review_visibility(folder, 'visible')
    assert restart(tmp_path)[0].recipe_details([identity(folder)])


def test_interrupted_commit_never_advances_file_checkpoint(tmp_path, monkeypatch):
    folder = _recipe(tmp_path, '原稿')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    before = store.current_revision()
    update_title(folder, '更新')
    save = index_checkpoint.save

    def interrupt(*args, **kwargs):
        save(*args, **kwargs)
        raise OSError('interrupted')

    with monkeypatch.context() as broken:
        broken.setattr(index_checkpoint, 'save', interrupt)
        with pytest.raises(OSError, match='interrupted'):
            MobileSyncStore(tmp_path).scheduled_index(datetime.now().astimezone())
    assert before == store.current_revision()
    cold, result = restart(tmp_path)
    assert result['changed'] == 1 and cold.recipe_details([identity(folder)])[0]['title'] == '更新'


def test_unmounted_library_or_damaged_collection_retains_menu(tmp_path):
    parent, children = collection(tmp_path)
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    before = store.current_revision()
    removed = store.out_dir.rename(tmp_path / 'unmounted')
    for empty in (False, True):
        if empty:
            store.out_dir.mkdir()
        with pytest.raises(OSError, match='保留现有菜单'):
            MobileSyncStore(tmp_path).scheduled_index(datetime.now().astimezone())
        assert store.current_revision() == before
    store.out_dir.rmdir()
    removed.rename(store.out_dir)
    plan = parent / 'dish-plan.json'
    original = plan.read_bytes()
    plan.write_text('{')
    failed = MobileSyncStore(tmp_path).scheduled_index(datetime.now().astimezone())
    assert failed['mode'] == 'full' and failed['errors'] and store.current_revision() == before
    plan.write_bytes(original)
    assert restart(tmp_path)[1]['mode'] == 'full'
    assert restart(tmp_path)[1]['rebuilt'] == 0


def test_refresh_cycle_at_three_manual_rebuild_version_change_and_background_idle(tmp_path, monkeypatch):
    _recipe(tmp_path, '定时更新')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    today = datetime.now().astimezone().replace(hour=3, minute=0, second=0, microsecond=0)
    before = today - timedelta(minutes=1)
    with store._write_connection() as connection:
        state = json.loads(connection.execute("SELECT value FROM meta WHERE key='index_checkpoint'").fetchone()[0])
        state['last_full'] = (before - timedelta(hours=2)).isoformat()
        connection.execute("UPDATE meta SET value=? WHERE key='index_checkpoint'", (json.dumps(state),))
    assert MobileSyncStore(tmp_path).scheduled_index(before)['mode'] == 'startup'
    assert MobileSyncStore(tmp_path).scheduled_index(today)['mode'] == 'full'
    with store._write_connection() as connection:
        index_queue.enqueue(connection, '*')
    assert restart(tmp_path)[1]['mode'] == 'full'
    monkeypatch.setattr(index_checkpoint.review_policy, 'AI_REVIEW_PROMPT_VERSION', 'changed')
    cold, result = restart(tmp_path)
    assert result['mode'] == 'full'
    supervisor = RecipeIndexSupervisor(cold)
    asyncio.run(supervisor.run_once())
    last = supervisor.snapshot()['last_result']
    monkeypatch.setattr(index_checkpoint, 'changes', lambda *a: pytest.fail('idle tick rescanned files'))
    asyncio.run(supervisor.run_once())
    assert supervisor.snapshot()['last_result'] == last and last['mode'] == 'startup'


def test_moving_library_and_restoring_snapshot_recheck_once_without_republishing(tmp_path, monkeypatch):
    folder = _recipe(tmp_path, '迁移')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    key = identity(folder)
    store.set_recipe_publications({key: False})
    new_data = tmp_path / 'moved'
    shutil.move(str(tmp_path / 'data'), new_data)
    monkeypatch.setenv('BILI_RECIPE_DATA_DIR', str(new_data))
    moved = new_data / 'recipes/迁移'
    cold, result = restart(tmp_path)
    assert result['mode'] == 'full' and result['changed'] == 0
    assert not cold.recipe_visibility_states([moved])[str(moved)]['published']
    snapshot = backup_database(tmp_path, cold.database_path)
    cold.set_recipe_publications({key: True})
    restore_database(tmp_path, snapshot.name)
    cold, result = restart(tmp_path)
    assert result['mode'] == 'full' and not cold.recipe_details([key])
    assert restart(tmp_path)[1]['rebuilt'] == 0


def test_legacy_v9_backup_and_repair_missing_or_malformed_dependencies(tmp_path):
    _recipe(tmp_path, '一')
    _recipe(tmp_path, '二', cid='222')
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    with store._write_connection() as connection:
        connection.execute('DROP TABLE index_dependencies')
        connection.execute("DELETE FROM meta WHERE key IN ('index_checkpoint', 'index_discovery', 'relocated_paths')")
        connection.execute('PRAGMA user_version=9')
    cold, result = restart(tmp_path)
    assert result['mode'] == 'full' and result['rebuilt'] == 2 and result['changed'] == 0
    assert list(store.database_path.parent.glob('mobile-sync.before-v9-to-v10-*.bak'))
    with cold._write_connection() as connection:
        connection.execute("DELETE FROM index_dependencies WHERE folder='一'")
    assert restart(tmp_path)[1]['rebuilt'] == 1
    with cold._write_connection() as connection:
        connection.execute("UPDATE index_dependencies SET paths='invalid' WHERE folder='二'")
    assert restart(tmp_path)[1]['rebuilt'] == 1
    with cold._write_connection() as connection:
        connection.execute("UPDATE meta SET value='invalid' WHERE key='index_discovery'")
    assert restart(tmp_path)[1]['mode'] == 'full'


def test_changed_link_exclusions_and_source_classes_are_checked_on_restart(tmp_path):
    from bili_recipe_notes import link_only
    folder = _recipe(tmp_path, '排除', bvid='BV13p411d7oQ')
    url = json.loads((folder / 'recipe.json').read_text())['source_url']
    store = MobileSyncStore(tmp_path)
    store.index_recipes()
    link_only.mark(store.out_dir, url, '纯广告')
    assert restart(tmp_path)[1]['deleted'] == 1
    link_only.mark(store.out_dir, url, None)
    assert restart(tmp_path)[1]['changed'] == 1
    store.set_video_classifications([url], 'technique')
    assert restart(tmp_path)[1]['deleted'] == 1
    assert restart(tmp_path)[1]['rebuilt'] == 0
