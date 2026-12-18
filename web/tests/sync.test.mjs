import assert from "node:assert/strict";
import test from "node:test";
import {
  CLIENT_SYNC_BATCH,
  detailBatch,
  fillDetails,
  frequentDishes,
  retainDetails,
  menuRecipes,
  mergeChanges,
  optimisticallyAddQuantity,
  optimisticallySetDishStage,
  synchronizeBatch,
} from "../src/sync.ts";
import { evictionList } from '../src/imageCache.ts';

const device = { id: "phone", name: "手机", token: "test" };

test('keeps pinned, selected, meal and recent details while retaining menu summaries', () => {
  const logs = Array.from({ length: 32 }, (_, index) => ({ recipe_id: String(index) }));
  const frequent = frequentDishes([...logs, ...logs, logs[31], { recipe_id: 'once' }]);
  assert.equal(frequent.length, 30);
  assert.equal(frequent[0], '31');
  assert.ok(!frequent.includes('once'));
  const recipes = ['favorite', '31', 'chosen', 'meal', 'older', 'last'].map((id, viewed_at) => ({
    id, title: id, viewed_at, menu_revision: 2, steps: [{ action: '煮' }], ingredients: [{ name: '鸡蛋', amount: '2个' }],
  }));
  const cached = retainDetails(recipes, ['favorite', ...frequent], { selections: [{ recipe_id: 'meal' }] }, 'chosen', 1);
  assert.deepEqual(cached.filter(item => item.summary_only).map(item => item.id), ['older']);
  assert.equal(cached[4].steps, undefined);
  assert.deepEqual(cached[4].ingredients, recipes[4].ingredients);
  assert.deepEqual(detailBatch(cached, 'older', null), ['older']);
});
const meal = () => ({ order: { id: "dinner", epoch: 1, phase: "ordering", status: "active" }, selections: [], dish_states: [] });
const operation = (id = "add-1", extra = {}) => ({
  op_id: id, entity_type: "meal_selection", action: "add_quantity",
  order_id: "dinner", epoch: 1, phase: "ordering", recipe_id: "egg", quantity: 1, ...extra,
});
const payload = (extra = {}) => ({ operation_results: [], changes: [], next_cursor: 1, has_more: false, ...extra });

function client(initial = [], answers = ["server"]) {
  const outbox = initial.map((item, index) => ({ ...item, sequence: index + 1, queued_at: 1000 + index }));
  const notices = [];
  const pending = [];
  const effects = {
    queue: async item => { outbox.push(item); },
    dequeue: async id => { const index = outbox.findIndex(item => item.op_id === id); if (index >= 0) outbox.splice(index, 1); },
    markPending: (item, value) => { pending.push([item.op_id, value]); },
    flash: message => { notices.push(message); },
    prompt: () => answers.shift(),
    newUuid: () => "conflict-resolution",
  };
  return {
    outbox, notices, pending,
    run: (requestPage, cursor = 0) => synchronizeBatch({
      cursor, queued: async limit => outbox.slice(0, limit), effects, requestPage,
    }),
  };
}

test('restored database replaces stale page and saves its new epoch before the next request', async () => {
  let epoch = '';
  let recipes = [{ id: 'obsolete' }];
  const previous = { revision: 8, section: 'recipe', after: 'egg' };
  const next = { revision: 4, section: 'recipe', after: 'soup' };
  await synchronizeBatch({ cursor: 0, page: previous, queued: async () => [],
    requestPage: async (cursor, operations, page) => {
      if (page === previous) return payload({ restore_epoch: 'restored', bootstrap: true, next_page: next, has_more: true,
        changes: [{ entity_type: 'recipe', action: 'upsert', payload: { id: 'soup' } }] });
      assert.equal(epoch, 'restored');
      assert.equal(page, next);
      return payload({ restore_epoch: epoch, next_cursor: 4 });
    },
    onPage: page => { epoch = page.restoreEpoch; recipes = mergeChanges(recipes, page.changes, 'recipe', page.bootstrap); },
  });
  assert.deepEqual(recipes, [{ id: 'soup' }]);
});

test("meal-only synchronization preserves the recipe cache reference", () => {
  const recipes = [{ id: "egg", title: "炒蛋" }];
  assert.equal(mergeChanges(recipes, [], "recipe", false), recipes);
  assert.equal(mergeChanges(recipes, [{ entity_type: "meal_order", action: "upsert", payload: { id: "dinner" } }], "recipe", false), recipes);
  assert.notEqual(mergeChanges(recipes, [], "recipe", true), recipes, "bootstrap must still discard obsolete cached recipes");
});

test('menu continuation survives a network interruption and catches up from the initial revision', async () => {
  let checkpoint;
  const page = { revision: 8, section: 'recipe', after: 'egg' };
  const options = { cursor: 0, queued: async () => [], effects: {}, onPage: update => { checkpoint = update.nextPage; } };
  await assert.rejects(synchronizeBatch({ ...options, requestPage: async (_cursor, _operations, nextPage) => {
    if (nextPage) throw new Error('interrupted');
    return payload({ next_page: page, bootstrap: true, has_more: true, next_cursor: 0 });
  } }), /interrupted/);
  assert.deepEqual(checkpoint, page);
  const result = await synchronizeBatch({ ...options, page: checkpoint, requestPage: async (_cursor, _operations, nextPage) => {
    assert.deepEqual(nextPage, page);
    return payload({ next_cursor: 8 });
  } });
  assert.equal(checkpoint, undefined);
  assert.equal(result.nextCursor, 8);
  assert.equal(result.bootstrap, false);
  assert.equal(result.resync, true);
});

test('detail priority and revisions prevent stale results from reviving hidden dishes', () => {
  const recipes = Array.from({ length: 50 }, (_, index) => ({ id: String(index), summary_only: true, menu_revision: 3 }));
  assert.deepEqual(detailBatch(recipes, '49', null), ['49']);
  const batch = detailBatch(recipes, null, { selections: [{ recipe_id: '44' }] });
  assert.equal(batch[0], '44');
  assert.deepEqual(batch, ['44']);
  assert.deepEqual(detailBatch(recipes, null, null), []);
  assert.deepEqual(detailBatch(recipes, null, null, ['1','4','1']), ['1','4']);
  assert.equal(detailBatch(recipes, null, null, recipes.map(item => item.id)).length, 40);
  const merged = fillDetails(recipes, [{ id: '1', menu_revision: 1 }, { id: '2', menu_revision: 3, steps: [] }, { id: 'missing' }]);
  assert.equal(merged.length, 50);
  assert.equal(merged[1], recipes[1]);
  assert.deepEqual(merged[2].steps, []);
});

test('image cache evicts least recently used photos and protects unsubmitted practice images', () => {
  const images = [{ digest: 'outbox', size: 3, used: 1 }, { digest: 'old', size: 4, used: 2 },
    { digest: 'new', size: 5, used: 5 }, { digest: 'upload', size: 6, used: 3, protectUntil: 20 }];
  assert.deepEqual(evictionList(images, new Set(['outbox']), 14, 10), ['old']);
  assert.deepEqual(evictionList(images, new Set(['outbox']), 9, 21), ['old', 'upload']);
});

test("first-page recipes are available before later pages and bootstrap resets only once", async () => {
  let recipes = [{ id: "old", title: "旧菜" }];
  let pageCount = 0;
  const result = await synchronizeBatch({
    cursor: 0, queued: async () => [],
    effects: { queue: async () => {}, dequeue: async () => {}, markPending: () => {}, flash: () => {}, prompt: () => null, newUuid: () => "test" },
    requestPage: async cursor => {
      if (cursor === 0) return payload({ bootstrap: true, has_more: true, next_cursor: 1, changes: [{ entity_type: "recipe", action: "upsert", payload: { id: "egg", title: "炒蛋" } }] });
      assert.deepEqual(recipes.map(recipe => recipe.id), ["egg"], "the first page is usable while requesting the second page");
      return payload({ bootstrap: true, next_cursor: 2, changes: [{ entity_type: "recipe", action: "upsert", payload: { id: "rice", title: "米饭" } }] });
    },
    onPage: page => { pageCount += 1; recipes = mergeChanges(recipes, page.changes, "recipe", page.bootstrap); },
  });
  assert.equal(pageCount, 2);
  assert.equal(result.nextCursor, 2);
  assert.deepEqual(recipes.map(recipe => recipe.id), ["egg", "rice"]);
});

test("a failed later page retains visible first-page dishes and permits a clean retry", async () => {
  let recipes = [{ id: "old", title: "旧菜" }];
  const options = {
    cursor: 0, queued: async () => [],
    effects: { queue: async () => {}, dequeue: async () => {}, markPending: () => {}, flash: () => {}, prompt: () => null, newUuid: () => "test" },
    onPage: page => { recipes = mergeChanges(recipes, page.changes, "recipe", page.bootstrap); },
    requestPage: async cursor => {
      if (cursor) throw new Error("second page unavailable");
      return payload({ bootstrap: true, has_more: true, next_cursor: 1, changes: [{ entity_type: "recipe", action: "upsert", payload: { id: "egg", title: "炒蛋" } }] });
    },
  };
  await assert.rejects(synchronizeBatch(options), /second page unavailable/);
  assert.deepEqual(recipes.map(recipe => recipe.id), ["egg"]);
  await synchronizeBatch({ ...options, requestPage: async () => payload({ bootstrap: true, next_cursor: 2, changes: [{ entity_type: "recipe", action: "upsert", payload: { id: "rice", title: "米饭" } }] }) });
  assert.deepEqual(recipes.map(recipe => recipe.id), ["rice"]);
});

test("server hiding and restoring a recipe updates the actual menu selector", async () => {
  const app = client();
  let recipes = [{ id: "egg", title: "炒蛋", published: true }, { id: "rice", title: "米饭", published: true }];
  const hidden = await app.run(async () => payload({
    changes: [{ entity_type: "recipe", action: "delete", payload: { id: "egg" } }],
  }));
  recipes = mergeChanges(recipes, hidden.changes, "recipe", hidden.bootstrap);
  assert.deepEqual(menuRecipes(recipes).map(item => item.id), ["rice"]);

  const restored = await app.run(async cursor => {
    assert.equal(cursor, hidden.nextCursor);
    return payload({ next_cursor: 2, changes: [
      { entity_type: "recipe", action: "upsert", payload: { id: "egg", title: "炒蛋", published: true, recommended: true } },
      { entity_type: "recipe", action: "upsert", payload: { id: "unpublished", title: "未上架", published: false } },
    ] });
  }, hidden.nextCursor);
  recipes = mergeChanges(recipes, restored.changes, "recipe", restored.bootstrap);
  assert.deepEqual(menuRecipes(recipes).map(item => item.id), ["egg", "rice"]);
  assert.equal(recipes.length, 3, "unpublished recipes may remain cached without entering the menu");
});

test("offline meal additions remain queued and reconcile with the server after reconnect", async () => {
  const add = operation();
  const app = client([add]);
  const optimistic = optimisticallyAddQuantity(meal(), add, device);
  assert.equal(optimistic.selections[0].quantity, 1);
  await assert.rejects(app.run(async () => { throw new TypeError("network offline"); }), /offline/);
  assert.equal(app.outbox.length, 1);
  assert.deepEqual(app.pending, []);

  const result = await app.run(async (cursor, operations) => {
    assert.equal(cursor, 0);
    assert.deepEqual(operations, [add], "local queue metadata never crosses the transport boundary");
    return payload({ operation_results: [{ op_id: add.op_id, status: "accepted" }], meal: optimistic });
  });
  assert.deepEqual(app.outbox, []);
  assert.deepEqual(app.pending, [[add.op_id, false]]);
  assert.equal(result.mealSnapshot.selections[0].quantity, 1, "server state replaces optimistic state without double counting");
});

test("a lost response retries the original operation ID and does not double add a dish", async () => {
  const app = client([operation()]);
  const applied = new Set();
  let serverQuantity = 0;
  let loseResponse = true;
  const request = async (_cursor, operations) => {
    for (const item of operations) {
      if (!applied.has(item.op_id)) { serverQuantity += item.quantity; applied.add(item.op_id); }
    }
    if (loseResponse) { loseResponse = false; throw new TypeError("response lost"); }
    return payload({ operation_results: operations.map(item => ({ op_id: item.op_id, status: "accepted" })) });
  };
  await assert.rejects(app.run(request), /response lost/);
  assert.equal(app.outbox[0].op_id, "add-1");
  await app.run(request);
  assert.equal(serverQuantity, 1);
  assert.deepEqual(app.outbox, []);
});

test("obsolete meal and unavailable recipe operations are removed with a visible explanation", async () => {
  const app = client([operation("old"), operation("hidden")]);
  const currentMeal = { ...meal(), order: { ...meal().order, id: "new-dinner", epoch: 2 } };
  const result = await app.run(async () => payload({
    operation_results: [
      { op_id: "old", status: "rejected", reason: "stale_order" },
      { op_id: "hidden", status: "rejected", reason: "recipe_unavailable" },
    ], meal: currentMeal,
  }));
  assert.deepEqual(app.outbox, []);
  assert.equal(app.notices.length, 2);
  assert.deepEqual(result.mealSnapshot, currentMeal);
});

test("paginated bootstrap submits operations once and removes obsolete cached recipes", async () => {
  const app = client([operation()]);
  let requests = 0;
  const result = await app.run(async (cursor, operations) => {
    requests += 1;
    if (requests === 1) {
      assert.equal(cursor, 0);
      assert.equal(operations.length, 1);
      return payload({ bootstrap: true, has_more: true, next_cursor: 7, operation_results: [{ op_id: "add-1", status: "accepted" }], changes: [
        { entity_type: "recipe", action: "upsert", payload: { id: "egg", title: "炒蛋" } },
      ] });
    }
    assert.equal(cursor, 7);
    assert.deepEqual(operations, []);
    return payload({ next_cursor: 9, changes: [
      { entity_type: "recipe", action: "upsert", payload: { id: "rice", title: "米饭" } },
    ] });
  });
  assert.equal(requests, 2);
  assert.equal(result.nextCursor, 9);
  const recipes = mergeChanges([{ id: "removed", title: "旧缓存" }], result.changes, "recipe", result.bootstrap);
  assert.deepEqual(recipes.map(item => item.id), ["egg", "rice"]);
});

test("a large offline queue drains in bounded batches without dropping later operations", async () => {
  const app = client(Array.from({ length: CLIENT_SYNC_BATCH + 1 }, (_, index) => operation(`add-${index}`)));
  const request = async (_cursor, operations) => payload({
    operation_results: operations.map(item => ({ op_id: item.op_id, status: "accepted" })),
  });
  const first = await app.run(request);
  assert.equal(first.resync, true);
  assert.equal(app.outbox.length, 1);
  const second = await app.run(request, first.nextCursor);
  assert.equal(second.resync, false);
  assert.deepEqual(app.outbox, []);
});

test("optimistic stage changes do not apply to a different meal epoch or phase", () => {
  const cooking = { ...meal(), order: { ...meal().order, phase: "cooking" } };
  const done = operation("done", { action: "set_dish_stage_completed", stage: "cooking", phase: "cooking", completed: true });
  assert.equal(optimisticallySetDishStage(cooking, { ...done, epoch: 0 }), cooking);
  assert.equal(optimisticallySetDishStage(cooking, { ...done, phase: "prep" }), cooking);
  assert.equal(optimisticallySetDishStage(cooking, done).dish_states[0].cook_completed, true);
});

test("resolving a practice conflict queues a new operation and continues syncing", async () => {
  const app = client([{ op_id: "practice", entity_type: "practice_log", action: "upsert", payload: { notes: "自己的心得" } }]);
  const result = await app.run(async () => payload({ operation_results: [{
    op_id: "practice", status: "conflict", conflict_id: "conflict-1",
    server: { id: "log-1", recipe_id: "egg", cooked_on: "2026-09-26", notes: "服务器心得", version: 2 },
  }] }));
  assert.equal(result.resync, true);
  assert.equal(app.outbox.length, 1);
  assert.equal(app.outbox[0].action, "resolve_conflict");
  assert.equal(app.outbox[0].payload.resolution, "server");
  assert.equal(app.outbox[0].op_id, "conflict-resolution");
});

test("cancelled, invalid and abandoned merge choices preserve the local practice", async () => {
  for (const answers of [[null], ["invalid"], ["merge", null]]) {
    const app = client([{ op_id: "practice", entity_type: "practice_log", action: "upsert", payload: { notes: "待解决" } }], answers);
    const result = await app.run(async () => payload({ operation_results: [{
      op_id: "practice", status: "conflict", conflict_id: "conflict-1", server: { id: "log-1", version: 2 },
    }] }));
    assert.equal(result.resync, false);
    assert.equal(app.outbox.length, 1);
    assert.equal(app.outbox[0].payload.notes, "待解决");
    assert.match(app.notices[0], /未解决/);
  }
});
