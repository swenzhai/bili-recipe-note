import type { Practice, Recipe } from "./sync";

export type Preference = { rating: number; wanted: boolean; version: number };
export type Verdict = "ready" | "reference" | null;
export type KitchenState = {
  owner: boolean; stamp: string; epoch?: string;
  records: Record<string, [Verdict, string, number, boolean, boolean?]>;
  preferences: Record<string, Preference>;
};
export type Filter = "all" | "ready" | "reference" | "wanted" | "untried" | "regular" | "missed" | "cooked" | "pending" | "conflict" | "changes" | "unrated" | "top" | "1" | "2" | "3" | "4" | "5";
export type Sort = "title" | "rating" | "recent" | "cooked";
export type Meta = Preference & {
  verdict: Verdict; excluded?: boolean; updated: string; pending: boolean; cooked: string; times: number; good: number; last?: Practice;
};
export type Step = NonNullable<Recipe["steps"]>[number];
export type Material = NonNullable<Recipe["ingredients"]>[number];
export type Progress = { index: number; signature: string; at: number; multiplier: number; note?: string };
export const ratingHints = ["未评级", "基本不会做", "很少做", "偶尔做", "喜欢", "非常喜欢"];
export const emptyPreference = { rating: 0, wanted: false, version: 0 };
export const blankMeta: Meta = { ...emptyPreference, verdict: null, updated: "", pending: false, cooked: "", times: 0, good: 0 };

export function kitchenMeta(recipes: Recipe[], state: KitchenState | null, practices: Practice[], favorites: string[]) {
  const logs = new Map<string, { count: number; good: number; last: Practice }>();
  for (const item of practices) {
    const old = logs.get(item.recipe_id);
    logs.set(item.recipe_id, { count: (old?.count || 0) + 1, good: (old?.good || 0) + Number((item.rating || 0) >= 4), last: old && old.last.cooked_on > item.cooked_on ? old.last : item });
  }
  const legacy = new Set(favorites);
  const map = new Map<string, Meta>();
  for (const recipe of recipes) {
    const { id } = recipe;
    const info = state?.records[id];
    // Never display a judgement for a different menu revision, even during a paginated refresh.
    const current = info && info[2] === recipe.menu_revision ? info : null;
    const pref = state?.preferences[id];
    const saved = logs.get(id);
    map.set(id, {
      rating: pref?.rating || 0, wanted: pref?.wanted ?? legacy.has(id), version: pref?.version || 0,
      verdict: current?.[0] || null, excluded: !!current?.[4] || (!!state && !current), updated: info?.[1] || "", pending: !!current?.[3],
      last: saved?.last, good: saved?.good || 0, times: saved?.count || 0, cooked: saved?.last.cooked_on || "",
    });
  }
  return map;
}

export function matchesFilter(filter: Filter, recipe: Recipe, meta: Meta) {
  switch (filter) {
    case "all": return true;
    case "top": return meta.rating >= 4;
    case "unrated": return !meta.rating;
    case "ready": case "reference": return meta.verdict === filter && !recipe.kitchen_conflicts?.length;
    case "cooked": return !!meta.times;
    case "wanted": return meta.wanted;
    case "untried": return meta.wanted && !meta.times;
    case "regular": return meta.rating >= 4 && meta.good >= 2;
    case "missed": return meta.rating >= 4 && !!meta.cooked && daysSince(meta.cooked, localDate()) >= 30;
    case "conflict": return !!recipe.kitchen_conflicts?.length;
    case "pending": return meta.pending || !!recipe.kitchen_conflicts?.length;
    case "changes": return !!recipe.kitchen_edition;
    default: return meta.rating === Number(filter);
  }
}

export function sortDishes(items: Recipe[], sort: Sort, get: (id: string) => Meta) {
  if (sort === "title") return items;
  return items.slice().sort((a, b) => {
    const left = get(a.id), right = get(b.id);
    if (sort === "rating") return right.rating - left.rating;
    const key = sort === "recent" ? "updated" : "cooked";
    return left[key] < right[key] ? 1 : left[key] > right[key] ? -1 : 0;
  });
}

export function parseQuery(text: string, normalize: (value: string) => string) {
  let max = 0;
  const original = normalize(text).replace(/[，,。？！、?]/g, " ");
  const wanted = /收藏|想做清单/.test(original);
  const untried = /(?:还?没(?:有)?|未)做过/.test(original);
  const words = original
    .replace(/(?:最近)?(?:收藏|想做清单)(?:了)?(?:但)?(?:还?没(?:有)?做过|未做过)?(?:的菜谱?|的)?/g, " ")
    .replace(/(?:还?没(?:有)?|未)做过(?:的菜谱?|的)?/g, " ")
    .replace(/(?:我家|今天|冰箱里?|家里|手上|我)(?:有|还剩|只有)(?=\S)|^有(?!(?:机|点|味))/g, " ")
    .replace(/(?:给我|我)?(?:找一道|找个|推荐一道|来一道|想吃|想做)|(?:可以|能)?做什么(?:菜)?|能做好的?|可以做的|的菜谱/g, " ")
    .replace(/([\u4e00-\u9fa5])和(?=[\u4e00-\u9fa5])/g, "$1 ")
    .replace(/([\u4e00-\u9fa5])的(?=[^ ]{2,})/g, "$1 ")
    .replace(/(作者|食材)[:：]/g, " ")
    .replace(/的菜\s*$/g, " ")
    .replace(/半小时(?:以内|内)?/g, "30分钟")
    .replace(/(?:冰箱里?|手上|家里)有\s+/g, " ");
  const terms = words.replace(/(\d+)\s*(分钟|小时)(?:\s*(\d+)\s*分钟)?(?:以内|内)?/g, (_, n, unit, minutes) => {
    max = Number(n) * (unit === "小时" ? 60 : 1) + Number(minutes || 0);
    return " ";
  }).trim().split(/\s+/).filter(term => term && !["和", "与", "以及", "的"].includes(term)).map(term => term === "肉菜" ? "肉类" : term);
  return { terms, max, wanted, untried };
}

export function totalMinutes(time: string) {
  const raw = time.replace(/\s+/g, "").replace(/^(?:共|约|大约|大概)/, "").replace(/(?:左右|以内|内|上下)$/, "");
  if (raw === "半小时" || raw === "半个小时") return 30;
  if (raw === "一小时" || raw === "一个小时") return 60;
  const range = /^(\d+)(小时|分钟)?[-~～—至到](\d+)(小时|分钟)$/.exec(raw);
  if (range) return Math.max(Number(range[1]) * ((range[2] || range[4]) === "小时" ? 60 : 1),
    Number(range[3]) * (range[4] === "小时" ? 60 : 1)) || Infinity;
  const exact = /^(?:(\d+(?:\.\d+)?)个?小时)?(?:(\d+)分(?:钟)?)?$/.exec(raw);
  if (!exact) return Infinity;
  return (Number(exact[1] || 0) * 60 + Number(exact[2] || 0)) || Infinity;
}

export function queryMatches(query: ReturnType<typeof parseQuery>, search: string, recipe: Recipe, meta = blankMeta) {
  return (!query.wanted || meta.wanted) && (!query.untried || !meta.times)
    && (!query.max || totalMinutes(recipe.total_time || "") <= query.max)
    && query.terms.every(term => term[0] === "-" && term.length > 1 ? !search.includes(term.slice(1)) : search.includes(term));
}

function daysSince(last: string, day: string) {
  return last ? Math.floor((Date.parse(day + "T12:00:00Z") - Date.parse(last + "T12:00:00Z")) / 86400000) : Infinity;
}

export function discover(recipes: Recipe[], get: (id: string) => Meta, day: string,
  family?: Map<string, { score: number; ready: boolean }>, maxMinutes = 0) {
  const seed = [...day].reduce((hash, c) => (hash * 31 + c.charCodeAt(0)) >>> 0, 0);
  const loved = new Map<string, number>();
  for (const recipe of recipes) {
    if (get(recipe.id).rating < 4) continue;
    for (const item of recipe.ingredients || []) if (item.name && !/^(?:水|油|盐|糖|食用油|开水|清水|姜|葱|蒜)$/.test(item.name)) loved.set(item.name, 1);
  }
  return recipes.flatMap(recipe => {
    const meta = get(recipe.id);
    if (meta.rating === 1 || meta.excluded || meta.verdict === "reference" || recipe.kitchen_conflicts?.length || recipe.published === false) return [];
    const match = family?.get(recipe.id);
    if ((family && !match) || (maxMinutes && totalMinutes(recipe.total_time || "") > maxMinutes)) return [];
    const days = daysSince(meta.cooked, day);
    const similar = recipe.ingredients?.some(item => item.name && loved.has(item.name));
    const taste = [0, -100, -9, 1, 5, 8][meta.rating] || 0;
    const score = (match?.score || 0) + taste + (meta.verdict === "ready" ? 5 : 0) + (recipe.recommended ? 2 : 0)
      + (meta.wanted ? 3 : 0) + (days < 5 ? -9 : 0) + (similar && !meta.rating ? 2 : 0);
    const order = [...recipe.id].reduce((n, ch) => Math.imul(n ^ ch.charCodeAt(0), 16777619) >>> 0, seed);
    const reason = meta.wanted ? "想做清单" : meta.rating >= 4 && days >= 30 && meta.times ? "好久没做了"
      : meta.rating >= 4 && meta.good >= 2 ? "拿手菜" : meta.rating >= 4 ? "你的高星菜"
      : match?.ready ? "家中食材齐全" : similar && !meta.rating ? "和你喜欢的菜用料相近" : recipe.recommended ? "主厨推荐" : "换个口味";
    return [{ recipe, reason, score, order }];
  }).sort((a, b) => b.score - a.score || a.order - b.order);
}

export function localDate(date = new Date()) {
  return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, "0"), String(date.getDate()).padStart(2, "0")].join("-");
}

export function cookSignature(recipe: Recipe) {
  const values = JSON.stringify([recipe.kitchen_edition, recipe.steps?.map(s => [s.title, s.action, s.heat, s.duration]),
    ...[recipe.ingredients, recipe.seasonings].map(items => items?.map(i => [i.name, i.amount, i.stage]))]);
  // A short change detector, so interrupted cooks do not store full recipes twice.
  let hash = 2166136261;
  for (let i = 0; i < values.length; i++) hash = Math.imul(hash ^ values.charCodeAt(i), 16777619);
  return values.length + "-" + (hash >>> 0);
}

export function stepSupplies(recipe: Recipe, step: Step) {
  const text = [step.title, step.action].join(" ");
  const all = [...(recipe.ingredients || []), ...(recipe.seasonings || [])].filter(i => i.name?.trim());
  const names = all.map(item => {
    const full = item.name!.trim();
    const split = /^(.+?)[（(](.+)[）)]$/.exec(full);
    return split && text.includes(split[2]) ? split[1].trim() : full;
  });
  // Match the longest name at each occurrence. “排骨酱” doesn't imply “排骨”,
  // but “排骨拌排骨酱” should still show both amounts in the original order.
  const compounds = ["酱油", "香油", "黄油", "蚝油", "辣椒油", "猪油", "花生油", "菜籽油", "盐水", "淀粉水", "水淀粉"];
  const found = new Set<string>();
  let remaining = text;
  for (const name of [...new Set([...names, ...compounds])].sort((a, b) => b.length - a.length)) {
    if (name && remaining.includes(name)) {
      found.add(name);
      remaining = remaining.replaceAll(name, " ");
    }
  }
  return all.filter((_, i) => found.has(names[i]));
}

// These are whole-recipe reminders, never a split of a quantity between steps.
export function stepAmounts(recipe: Recipe, step: Step, multiplier: number) {
  const text = [step.title, step.action].map(value => (value || "").replace(/\s/g, "")).join("。");
  return stepSupplies(recipe, step).flatMap(item => {
    if (!item.name || !item.amount) return [];
    const dose = item.amount.replace(/\s/g, "");
    const before = text.indexOf(dose + item.name);
    const after = text.indexOf(item.name + dose);
    // Don't drop "5克" because the instructions happen to mention "15克".
    if (multiplier === 1 && dose && (
      (before >= 0 && !/[\d.零一二三四五六七八九十百千万两半至到~～/／–—-]/.test(text.charAt(before - 1))) ||
      (after >= 0 && !/[\d.半至到~～/／–—-]/.test(text.charAt(after + item.name.length + dose.length)))
    )) return [];
    const amount = scaled(item.amount, multiplier);
    return [[item.name, amount, multiplier !== 1 && amount === item.amount && "（原方）",
      item.stage && "（" + item.stage + "）"].filter(Boolean).join(" ")];
  });
}

export function timerOptions(step: Step) {
  const result = new Set<number>();
  for (const text of [step.duration || "", step.action || ""]) {
    // Treat compound times as one timer. A range must never turn into its last number.
    const re = /(?:\d+(?:\.\d+)?\s*小时(?:\s*\d+\s*分(?:钟)?)?(?:\s*\d+\s*秒(?:钟)?)?|\d+(?:\.\d+)?\s*分(?:钟)?(?:\s*\d+\s*秒(?:钟)?)?|\d+(?:\.\d+)?\s*秒(?:钟)?|半小时)/g;
    for (const m of text.matchAll(re)) {
      const left = text.slice(0, m.index).trimEnd(), right = text.slice(m.index! + m[0].length).trimStart();
      if (/(?:(?:\d|半)\s*(?:小时|分钟|分|秒钟|秒)?\s*(?:至|到|或|[-–—~～、/])|(?:小时|分钟|秒)半?|至少|最多|不超过|少于|大于|每)$/.test(left) ||
        /^(?:至|到|或|[-–—~～]|半|以上|以内|以下|之一)/.test(right) || /^\d+分$/.test(m[0])) continue;
      const seconds = m[0] === "半小时" ? 1800 :
        [...m[0].matchAll(/(\d+(?:\.\d+)?)\s*(小时|分|秒)/g)].reduce((sum, part) =>
          sum + Number(part[1]) * (part[2] === "小时" ? 3600 : part[2] === "分" ? 60 : 1), 0);
      if (Number.isInteger(seconds) && seconds > 0 && seconds <= 86400) result.add(seconds);
    }
  }
  return [...result];
}

export function timerLabel(seconds: number) {
  const minutes = Math.floor(seconds / 60), rest = seconds % 60;
  return [minutes && minutes + " 分钟", rest && rest + " 秒"].filter(Boolean).join(" ");
}

export function scaled(value = "", multiple = 1) {
  const match = /^(\d+(?:\.\d+)?)\s*(克|千克|公斤|斤|两|毫升|升|个|颗|片|根|枚|瓣|只|条|杯|茶勺|小勺|大勺|勺|ml|kg|g|l)$/i.exec(value.trim());
  return match && multiple !== 1 ? Number((Number(match[1]) * multiple).toFixed(4)) + match[2] : value;
}

export type FinalMaterial = { name: string; amount: string; stage: string; note: string };
export type FinalStep = { title: string; action: string; duration: string; heat: string; tips: string };
export type FinalDoc = {
  title: string; servings: string; total_time: string;
  ingredients: FinalMaterial[]; seasonings: FinalMaterial[]; steps: FinalStep[];
};

// Offer a whole material name, never the one-character diff between two titles.
// All changes are opt-in and are confined to the owner's editable document.
export function relatedRename(original: FinalDoc, title: string) {
  const next = title.trim();
  if (!next || next === original.title) return;
  const names = new Set([...original.ingredients, ...original.seasonings].map(item => item.name));
  const matches = [];
  for (const name of names) {
    if (name.length < 2 || next.includes(name)) continue;
    const parts = original.title.split(name);
    if (parts.length !== 2 || !next.startsWith(parts[0]) || !next.endsWith(parts[1])) continue;
    const replacement = next.slice(parts[0].length, next.length - parts[1].length);
    if (!/^[\p{Script=Han}a-zA-Z]{2,20}$/u.test(replacement) || names.has(replacement)) continue;
    matches.push({ name, replacement });
  }
  if (matches.length !== 1) return;
  const { name, replacement } = matches[0];
  const preview: { location: string; before: string; after: string }[] = [];
  function change(text: string, location: string) {
    if (!text.includes(name)) return text;
    const after = text.replaceAll(name, () => replacement);
    preview.push({ location, before: text, after });
    return after;
  }
  const materials = (items: FinalMaterial[], label: string) => items.map((item, i) => {
    const location = label + (i + 1);
    return { ...item, name: item.name === name ? change(item.name, location) : item.name,
      note: change(item.note, location + "备注"), stage: change(item.stage, location + "用途") };
  });
  return { name, replacement, preview, document: {
    ...original, title, ingredients: materials(original.ingredients, "食材"), seasonings: materials(original.seasonings, "调料"),
    steps: original.steps.map((step, i) => {
      const location = "第 " + (i + 1) + " 步";
      return { ...step, title: change(step.title, location + "标题"), action: change(step.action, location),
        tips: change(step.tips, location + "提示") };
    }),
  }};
}

export function practiceProposal(note: string, doc: FinalDoc) {
  // Only suggest a single explicit next-time value for a single unambiguous material.
  const matches = [...note.matchAll(/(?:下次|以后|改为|改成|改用|换成)/g)];
  if (!matches.length || /不改|不换|不要改|不再用|不建议/.test(note)) return;
  const target = note.slice(matches.at(-1)!.index);
  const amounts = [...target.matchAll(/(?:[0-9]+(?:\.[0-9]+)?|[零一二三四五六七八九十百两半]+)\s*(?:千克|公斤|克|斤|两|毫升|升|个|片|枚|杯|茶勺|小勺|大勺|勺|ml|kg|g)(?:半)?/gi)];
  if (amounts.length !== 1 || /不要|不用|不放|不加|少放|多放|减|少用|多用|增加|不超过|不到|至|[~～\-到/／]|或|大约|左右|约|几|至少|最多|一两(?:克|勺|个|茶勺)|[二两]三|三四|四五|五六|六七|七八|八九/.test(target)) return;
  const records = (["ingredients", "seasonings"] as const).flatMap(group =>
    doc[group].flatMap((v, i) => {
      const key = v.name.trim().split(/[（(]/)[0];
      const named = key === "油" ? note.replace(/酱油|蚝油|香油|黄油|辣椒油|猪油|花生油|菜籽油/g, "") : note;
      if (!key || !named.includes(key)) return [];
      return [{ group, i, name: v.name, amount: amounts[0][0] }];
    }));
  if (records.length === 1) return records[0];
}

export function newUuid(): string {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map(value => value.toString(16).padStart(2, "0"));
  return `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex.slice(6, 8).join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10).join("")}`;
}

export type Draft = { document: FinalDoc; revision: string };

export function readDraft(raw: string | null): Draft | undefined {
  if (!raw) return;
  try {
    const draft = JSON.parse(raw);
    const value = draft?.document;
    if (!value || typeof draft.revision !== "string" || !/^[0-9a-f]{64}$/.test(draft.revision)) return;
    const text = (row: unknown, fields: string[]) => !!row && typeof row === "object"
      && fields.every(key => typeof (row as Record<string,unknown>)[key] === "string");
    if (!text(value,["title","servings","total_time"])) return;
    for (const section of ["ingredients","seasonings","steps"]) {
      const rows = value[section];
      const fields = section === "steps" ? ["title","action","heat","duration","tips"] : ["name","amount","stage","note"];
      if (!Array.isArray(rows) || rows.length > 300 || !rows.every(row => text(row,fields))) return;
    }
    return draft;
  } catch { return; }
}

export function sessionDrafts(storage: Storage, owner: boolean) {
  const result: { id: string; final: boolean }[] = [];
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i);
    if (!key) continue;
    if (owner && key.startsWith("kitchen-edit:") && readDraft(storage.getItem(key))) {
      result.push({ id: key.slice("kitchen-edit:".length), final: true });
    } else if (key.startsWith("practice:") && storage.getItem(key)?.trim()) {
      result.push({ id: key.slice("practice:".length), final: false });
    }
  }
  return result;
}
