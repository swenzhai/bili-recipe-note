import type { Meal, Recipe } from './sync';

export type Member = { name: string; attending: boolean; likes: string; dislikes: string; avoid: string };
export type Household = {
  version: number; people: number; tastes: string; avoid: string; pantry: string;
  members: Member[]; start: string; days: string[][];
};

export function standardName(value: string) {
  return value.trim().toLowerCase().replaceAll('西红柿', '番茄').replace(/洋芋|马铃薯/g, '土豆')
    .replaceAll('青葱', '小葱').replaceAll('芫荽', '香菜').replace(/包菜|圆白菜/g, '卷心菜')
    .replaceAll('花椰菜', '菜花').replaceAll('凤梨','菠萝');
}

// Expand regional names only for lookup. Procurement keeps the recipe's own label.
export function menuSearchName(value: string) {
  return standardName(value).replace(/章鱼|八带(?:鱼|蛸|鮹)?/g, '八爪鱼');
}

function words(...values: string[]) {
  return [...new Set(standardName(values.join(' ')).split(/[、，,；;\s]+/).filter(Boolean))];
}

function supplies(recipe: Recipe) {
  return [...(recipe.ingredients || []), ...(recipe.seasonings || [])].filter(item => item.name?.trim());
}

export function suggest(recipes: Recipe[], plan: Household, history: Meal[], categories: (recipe: Recipe) => readonly string[], checked = new Map<string, number>(), preference?: (id: string) => { rating: number; wanted: boolean; verdict: string | null; excluded?: boolean }, allowManual = false) {
  const members = plan.members.filter(member => member.attending);
  const avoid = words(plan.avoid, ...members.map(member => member.avoid));
  const likes = words(plan.tastes, ...members.map(member => member.likes));
  const dislikes = words(...members.map(member => member.dislikes));
  const pantry = new Set(words(plan.pantry));
  const recent = new Set(history.slice(0, 5).flatMap(meal => meal.selections.map(selection => selection.recipe_id)));
  return recipes.flatMap(recipe => {
    const mine = preference?.(recipe.id);
    if (recipe.published === false || (!allowManual && (mine?.rating === 1 || mine?.excluded || mine?.verdict === "reference" || recipe.kitchen_conflicts?.length))) return [];
    const names = [...new Set(supplies(recipe).map(item => item.name!.trim()))];
    const text = standardName([recipe.title, recipe.summary, recipe.cuisine, ...(recipe.tags || []), ...names,
      ...(recipe.steps || []).map(step => step.action)].join(' '));
    const unverified = recipe.summary_only && (!recipe.menu_revision || checked.get(recipe.id) !== recipe.menu_revision);
    if (avoid.length && (unverified || !names.length || avoid.some(word => text.includes(word)))) return [];
    const missing = names.filter(name => !pantry.has(standardName(name)));
    const stock = names.length ? 1 - missing.length / names.length : 0;
    const liked = likes.filter(word => text.includes(word));
    const disliked = dislikes.some(word => text.includes(word));
    const servings = Number(String(recipe.servings || '').match(/^(\d+)\s*人(?:份)?$/)?.[1]);
    const eaten = recent.has(recipe.id);
    const personal = mine ? ([0, -100, -9, 1, 4, 6][mine.rating] || 0) + Number(mine.wanted) * 2 + Number(mine.verdict === "ready") * 2 : 0;
    const score = personal + stock * 6 + liked.length * 3 + Number(recipe.recommended || false)
      + (servings === plan.people ? 2 : 0) - Number(eaten) * 6 - Number(disliked) * 10;
    const tags = categories(recipe);
    const role = tags.includes('主食') ? '主食' : tags.some(tag => ['肉类', '海鲜'].includes(tag)) ? '荤菜'
      : tags.includes('素菜') || recipe.category === '素菜' ? '素菜' : '其他';
    return [{ recipe, role, missing, ready: stock === 1, known: !!names.length, liked, disliked, eaten, score }];
  }).sort((left, right) => right.score - left.score);
}

export function planWeek(ranked: ReturnType<typeof suggest>, people: number) {
  const uses = new Map<string, number>();
  const count = Math.min(12, Math.max(3, people + 1));
  return Array.from({ length: 7 }, () => {
    const sorted = [...ranked].sort((left, right) => (uses.get(left.recipe.id) || 0) - (uses.get(right.recipe.id) || 0));
    const dishes = new Set<string>();
    const roles = ['荤菜', '素菜', '主食'];
    for (const role of roles) {
      const item = sorted.find(candidate => candidate.role === role);
      if (item) dishes.add(item.recipe.id);
    }
    for (const item of sorted) {
      if (dishes.size >= count) break;
      if (item.role !== '主食' || !dishes.size) dishes.add(item.recipe.id);
    }
    dishes.forEach(id => uses.set(id, (uses.get(id) || 0) + 1));
    return [...dishes];
  });
}

export function shoppingList(days: string[][], recipes: Recipe[], pantry: string) {
  const byId = new Map(recipes.map(recipe => [recipe.id, recipe]));
  const dishes = days.flat().flatMap(id => {
    const recipe = byId.get(id);
    return recipe ? [{ recipe, multiple: 1 }] : [];
  });
  return mealSupplies(dishes, pantry).map(({ name, stocked, amount, incomplete }) =>
    ({ name, stocked, amount: amount + (incomplete ? "（另有用量未注明）" : "") }));
}

export function mealSupplies(dishes: { recipe: Recipe; multiple: number }[], pantry: string) {
  const stock = new Set(words(pantry));
  const byName = new Map<string, { spice: boolean; amounts: Map<string, number>; sources: Set<string> }>();
  for (const { recipe, multiple } of dishes) {
    if (!(multiple > 0) || !Number.isFinite(multiple)) continue;
    for (const section of ["ingredients", "seasonings"] as const) {
      for (const item of recipe[section] || []) {
        if (!item.name?.trim()) continue;
        const name = standardName(item.name);
        const entry = byName.get(name) || { spice: true, amounts: new Map<string, number>(), sources: new Set<string>() };
        if (section === "ingredients") entry.spice = false;
        const amount = item.amount?.trim() || "";
        const match = /^(\d+(?:\.\d+)?)\s*(克|千克|公斤|斤|两|毫升|升|个|颗|片|根|枚|瓣|只|条|杯|茶勺|小勺|大勺|勺|g|ml|l|kg)$/i.exec(amount);
        const key = match ? "+" + match[2] : "~" + amount;
        entry.amounts.set(key, (entry.amounts.get(key) || 0) + (match ? Number(match[1]) : 1) * multiple);
        entry.sources.add([recipe.title, item.stage].filter(Boolean).join(" · "));
        byName.set(name, entry);
      }
    }
  }
  return [...byName].map(([name, entry]) => {
    const amounts = [...entry.amounts].map(([key, value]) => {
      if (key === "~") return "";
      return key[0] === "+" ? Number(value.toFixed(5)) + key.slice(1)
        : key.slice(1) + (value === 1 ? "" : " × " + Number(value.toFixed(5)));
    });
    return { name, stocked: stock.has(name), spice: entry.spice, sources: [...entry.sources],
      amount: amounts.filter(Boolean).join("、"), incomplete: amounts.length > 1 && amounts.includes("") };
  });
}
