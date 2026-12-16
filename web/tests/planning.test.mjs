import test from 'node:test';
import assert from 'node:assert/strict';
import { suggest, shoppingList, planWeek } from '../src/planning.ts';
import { recipeOrderCategories } from '../src/menu.ts';
import { toggleTimer, remaining, restoreTimers } from '../src/timers.ts';

test('independent kitchen timers retain paused time and recover overdue alarms', () => {
  const steaming = { label: '蒸制', deadline: 12000, id: 'first' };
  const paused = toggleTimer({ ...steaming, label: '炖煮', id: 'next' }, 4000);
  const [done, waiting] = restoreTimers(JSON.stringify([steaming, paused]));
  assert.equal(remaining(done, 15000), 0);
  assert.equal(remaining(waiting, 15000), 8000);
  assert.equal(remaining(toggleTimer(waiting, 15000), 16000), 7000);
  assert.deepEqual(restoreTimers('bad JSON'), []);
});

const recipes = [
  { id: 'fish', title: '蒸鱼', ingredients: [{ name: '鱼', amount: '1条' }], seasonings: [{ name: '花生油' }] },
  { id: 'rice', title: '米饭', ingredients: [{ name: '米', amount: '100克' }] },
  { id: 'beef', title: '牛肉', ingredients: [{ name: '牛肉', amount: '100克' }] },
  { id: 'greens', title: '清炒青菜', category: '中餐', ingredients: [{ name: '青菜', amount: '200克' }] },
];
const family = { tastes: '清炒', people: 2, avoid: '', pantry: '青菜, 鱼', members: [{ attending: true, likes: '', dislikes: '牛肉', avoid: '花生' }] };

test('planner excludes avoided seasonings, unpublished dishes and unverified summaries', () => {
  const ranked = suggest([...recipes, { ...recipes[1], summary_only: true }, { ...recipes[2], published: false }], family, [], recipeOrderCategories);
  assert.deepEqual(ranked.map(item => item.recipe.id), ['greens', 'rice', 'beef']);
  assert.equal(ranked[0].ready, true);
  assert.deepEqual(ranked[1].missing, ['米']);
  const away = suggest(recipes, { ...family, members: [] }, [{ selections: [{ recipe_id: 'greens' }] }], recipeOrderCategories);
  assert.ok(away.find(item => item.recipe.id === 'greens').eaten);
  assert.deepEqual(away.find(item => item.recipe.id === 'fish').missing, ['花生油']);
});

test('week plan rotates dishes, balances available roles and keeps unlike units separate', () => {
  const ranked = suggest(recipes, { ...family, members: [] }, [], recipeOrderCategories);
  const days = planWeek(ranked, 2);
  assert.equal(days.length, 7);
  assert.notDeepEqual(days[0], days[1]);
  assert.ok(days.every(day => day.length === 3 && day.includes('rice') && day.includes('greens')));
  const extra = { id: 'extra', ingredients: [{ name: '米', amount: '一碗' }] };
  assert.deepEqual(shoppingList([['rice', 'extra'], ['rice']], [...recipes, extra], '米'), [{ name: '米', stocked: true, amount: '200克、一碗' }]);
});
