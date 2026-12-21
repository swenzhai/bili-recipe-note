from __future__ import annotations

import json
import os
import statistics
import time
from datetime import datetime

import pytest

from bili_recipe_notes.admin_common import AdminContext
from bili_recipe_notes.admin_library import create_router
from bili_recipe_notes.indexing_service import RecipeIndexSupervisor
from bili_recipe_notes.mobile_sync import MobileSyncStore
from bili_recipe_notes.storage import atomic_write_json


@pytest.mark.skipif(os.getenv('RECIPE_SCALE_TEST') != '1', reason='opt-in 50k recipe benchmark')
def test_catalog_growth(tmp_path):
    store = MobileSyncStore(tmp_path)
    routes = {route.path: route.endpoint for route in create_router(AdminContext(store, RecipeIndexSupervisor(store))).routes}
    previous = 0
    for count in (10000, 30000, 50000):
        for index in range(previous, count):
            folder = store.out_dir / f'菜谱{index:05}'
            folder.mkdir(parents=True)
            payload = dict(title=f'家常菜{index:05}', category='家常菜', creator_name=f'作者{index % 10}',
                           ingredients=[{'name': '番茄' if index % 5 else '土豆', 'amount': '一份'}],
                           steps=[{'title': '炒制', 'action': '翻炒'}], summary_tips=['数据' * 1800])
            (folder / 'recipe.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        start = time.perf_counter()
        result = store.index_recipes()
        assert not result['errors'] and result['indexed'] == count
        print(f'{count} indexed in {time.perf_counter()-start:.2f}s', flush=True)
        start = time.perf_counter()
        cold = MobileSyncStore(tmp_path)
        resumed = cold.scheduled_index(datetime.now().astimezone())
        print(f'{count} cold restart in {time.perf_counter()-start:.2f}s, rebuilt {resumed["rebuilt"]}', flush=True)
        assert resumed['checked'] == count and not resumed['rebuilt'] and not cold._recipe_candidates
        for label, action in [('overview', routes['/overview']),
                              ('list', lambda: routes['/recipes'](page=1, page_size=24)),
                              ('search', lambda: routes['/recipes'](q='西红柿', page=2, page_size=24))]:
            times = []
            for trial in range(6):
                start = time.perf_counter()
                response = action()
                times.append((time.perf_counter()-start)*1000)
            if label == 'overview':
                assert response['counts']['total'] == count and len(response['recent']) == 6
            else:
                assert response['total'] == (count * 4 // 5 if label == 'search' else count)
                assert len(response['items']) == 24
            elapsed = statistics.median(times[1:])
            print(f'{label} median {elapsed:.1f} ms', flush=True)
            assert elapsed < (1500 if label == 'search' else 500)
        title = f'更新一道菜{count}'
        atomic_write_json(folder / 'recipe.json', {**payload, 'title': title})
        result = store.index_recipes(pending_only=True)
        assert result['rebuilt'] == result['changed'] == 1
        assert routes['/recipes'](q=title, page=1, page_size=24)['total'] == 1
        previous = count
