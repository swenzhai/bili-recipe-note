import test from "node:test";
import assert from "node:assert/strict";
import {
  blankMeta, cookSignature, discover, kitchenMeta, matchesFilter, newUuid, parseQuery, practiceProposal, queryMatches,
  relatedRename, scaled, sortDishes, stepSupplies, timerLabel, timerOptions, totalMinutes,
} from "../src/kitchen.ts";
import { mealSupplies, menuSearchName, shoppingList, standardName, suggest } from "../src/planning.ts";
import { createMenuIndex, initialMenuQuery, recipeOrderCategories } from "../src/menu.ts";
import { downloadName, offlinePage, portableImages, groceryText } from "../src/offline.ts";

const dish = { id: "egg", title: "番茄炒蛋", creator_name: "测试厨房", menu_revision: 7, total_time: "约20分钟",
  ingredients: [{ name: "鸡蛋", amount: "2个" }, { name: "西红柿", amount: "120克" }],
  seasonings: [{ name: "盐" }, { name: "油", amount: "2茶勺" }, { name: "酱油", amount: "半勺" }],
  steps: [{ title: "翻炒", action: "加鸡蛋，淋酱油，炒30秒" }] };
const other = { ...dish, id: "egg-2", creator_name: "其他作者", ingredients: [{ name: "番茄", amount: "60克" }] };
const state = { owner: true, records: { egg: ["ready", "2026-12-20", 7, true], "egg-2": ["reference", "2026-12-21", 6, false] },
  preferences: { egg: { rating: 5, version: 2, wanted: false }, "egg-2": { rating: 1, version: 1, wanted: true } } };

test("regional octopus names preserve both dishes and their original shopping labels", () => {
  const index = createMenuIndex(menuSearchName);
  const recipes = ["八带鱼", "八爪鱼", "带鱼"].map((name, id) => ({ id, title: name + "红烧肉", ingredients: [{ name }] }));
  const find = q => recipes.filter(r => queryMatches(parseQuery(q, menuSearchName), index(r).search, r)).map(r => r.title);
  for (const q of ["八带鱼红烧肉", "八爪鱼红烧肉", "章鱼和红烧肉", "八带"]) {
    assert.deepEqual(find(q), ["八带鱼红烧肉", "八爪鱼红烧肉"]);
  }
  assert.deepEqual(find("带鱼"), ["带鱼红烧肉"]);
  assert.deepEqual(find("红烧肉 -八爪鱼"), ["带鱼红烧肉"]);
  assert.ok(recipeOrderCategories({ title: "唐海馇八带" }).includes("海鲜"));
  assert.equal(mealSupplies([{ recipe: recipes[0], multiple: 1 }], "")[0].name, "八带鱼");
});

test("title correction proposes one exact material name and previews text fields without touching measures", () => {
  const doc = {
    title: "八带鱼红烧肉", servings: "4人", total_time: "半小时",
    ingredients: [{ name: "八带鱼", amount: "2只", note: "八带鱼洗净", stage: "" },
      { name: "猪肉", amount: "一块", note: "", stage: "" }], seasonings: [],
    steps: [{ title: "处理八带鱼", action: "八带鱼入锅，带皮猪肉切块。", tips: "八带鱼去牙", duration: "1分钟", heat: "中火" }],
  };
  const before = structuredClone(doc);
  const target = relatedRename(doc, "八爪鱼红烧肉");
  assert.equal(target.name, "八带鱼");
  assert.equal(target.replacement, "八爪鱼");
  assert.equal(target.preview.length, 5);
  assert.equal(target.document.steps[0].action, "八爪鱼入锅，带皮猪肉切块。");
  assert.equal(target.document.steps[0].duration, "1分钟");
  assert.equal(target.document.ingredients[0].amount, "2只");
  assert.deepEqual(doc, before);
  for (const title of ["八带鱼红烧肉", "家常八带鱼红烧肉", "红烧肉", "猪肉红烧肉", "3个红烧肉", ""]) {
    assert.equal(relatedRename(doc, title), undefined);
  }
  assert.equal(relatedRename({ ...doc, ingredients: [{ name: "带" }] }, "八爪鱼红烧肉"), undefined);
  assert.equal(relatedRename({ ...doc, ingredients: [...doc.ingredients, { name: "八带" }] }, "八爪鱼红烧肉"), undefined);
});

test("stars, old favorites, want-to-cook, practice outcomes and source assessments stay independent", () => {
  const logs = [2, 5, 4].map((rating, i) => ({ cooked_on: "2026-12-2" + (3-i), recipe_id: "egg", rating }));
  const meta = kitchenMeta([dish,other], state, logs, ["egg"]);
  assert.equal(meta.get("egg").good,2);
  assert.equal(meta.get("egg").times,3);
  assert.equal(meta.get("egg").last.rating,2);
  assert.equal(meta.get("egg").rating,5);
  assert.equal(meta.get("egg").wanted,false);
  assert.equal(meta.get("egg-2").rating,1);
  assert.equal(meta.get("egg-2").wanted,true);
  assert.equal(meta.get("egg-2").verdict,null);
  assert.equal(meta.get("egg").pending,true);
  for (const f of ["ready","5","top","cooked","regular","pending"])
    assert.ok(matchesFilter(f,dish,meta.get("egg")), f);
  for (const f of ["1","untried","wanted"]) assert.ok(matchesFilter(f,other,meta.get("egg-2")),f);
  assert.ok(!matchesFilter("ready",{ ...dish, kitchen_conflicts:["steps"] },meta.get("egg")));
  const legacy = kitchenMeta([dish],null,[],["egg"]).get("egg");
  assert.ok(legacy.wanted && matchesFilter("unrated",dish,legacy));
  assert.deepEqual(sortDishes([other,dish],"rating",id=>meta.get(id)),[dish,other]);
  assert.deepEqual(sortDishes([dish,other],"recent",id=>meta.get(id)),[other,dish]);
});

test("personal picks skip one-star, conflicts, references and stale or excluded menu versions", () => {
  const rows = ["one","two","high","new","reference","blocked","removed"].map(id => ({ ...dish,id }));
  const get = id => ({...blankMeta, rating: ({ one:1,two:2,high:5 })[id] || 0,
    excluded: id==="blocked" || id==="removed", verdict: id==="reference" ? "reference" : "ready" });
  const results = discover(rows,get,"2027-01-01");
  assert.deepEqual(results.map(p=>p.recipe.id),["high","new","two"]);
  assert.match(results[1].reason,/用料相近/);
  assert.deepEqual(discover(rows,get,"2027-01-01",new Map([["new",{score:10, ready:true}]]),15),[]);
  assert.equal(discover(rows,get,"2027-01-01",new Map([["new",{score:10, ready:true}]]),30).length,1);
  const plan = { members:[], avoid:"酱油", pantry:"鸡蛋", tastes:"",people:2 };
  assert.deepEqual(suggest(rows,plan,[],recipeOrderCategories,new Map(),get),[]);
  assert.deepEqual(suggest(rows,{ ...plan, avoid:"" },[],recipeOrderCategories,new Map(),get)
    .map(x=>x.recipe.id),["high","new","two"]);
});

test("natural search combines time, categories, ingredients, creators, exclusions and practice", () => {
  const index = createMenuIndex(standardName);
  const matches = (text, recipe=dish, status=blankMeta) =>
    queryMatches(parseQuery(text,standardName),index(recipe).search,recipe,status);
  assert.ok(matches("冰箱里有鸡蛋和西红柿，能做什么？"));
  assert.ok(matches("有 鸡蛋 和 番茄，半小时能做什么"));
  assert.ok(!matches("鸡蛋 -酱油"));
  const meat = { ...dish, title:"小炒肉", creator_name:"美食作家王刚", tags:["下饭菜"],ingredients:[{name:"猪肉"}] };
  assert.ok(matches("找一道王刚的下饭菜。",meat));
  assert.ok(matches("30 分钟以内能做好的肉菜。",meat));
  assert.ok(!matches("30 分钟以内能做好的肉菜。",{ ...meat, total_time:undefined }));
  assert.ok(matches("最近收藏但还没做过的菜。",meat,{wanted:true,times:0}));
  assert.ok(!matches("最近收藏但还没做过的菜。",meat,{wanted:true,times:1}));
  assert.equal(totalMinutes("约 1 小时 15 分钟"),75);
  assert.equal(totalMinutes("半小时"),30);
  assert.equal(totalMinutes("15 到 40 分钟"),40);
  assert.equal(totalMinutes("约2小时以上"),Infinity);
  assert.equal(totalMinutes("腌制5分钟"),Infinity);
});

test("meal and weekly supplies include seasonings, stocks, sources and unknowns without inventing amounts", () => {
  const entries = mealSupplies([{recipe:dish,multiple:2}, {recipe:other,multiple:1}],"盐、鸡蛋");
  const get = name => entries.find(entry=>entry.name===name);
  assert.equal(get("番茄").amount,"300克");
  assert.equal(get("鸡蛋").amount,"4个");
  assert.equal(get("盐").amount,"");
  assert.equal(get("盐").stocked,true);
  assert.equal(get("酱油").spice,true);
  assert.equal(get("油").amount,"6茶勺");
  const weekly = shoppingList([["egg","egg-2"],["egg"]],[dish,other],"盐、鸡蛋");
  assert.deepEqual(weekly,entries.map(({ name,stocked,amount }) => ({ name,stocked,amount })));
  const partial = mealSupplies([{ recipe:{ ...other,seasonings:[{name:"盐",amount:"2克"}] },multiple:1 },
    { recipe:dish,multiple:1 }],"");
  assert.equal(partial.find(row=>row.name==="盐").incomplete,true);
  const text = groceryText(entries,[true]);
  assert.match(text,/需要购买[\s\S]*番茄 300克[\s\S]*检查调料[\s\S]*油 6茶勺[\s\S]*家中已有[\s\S]*☑ 鸡蛋/);
  assert.doesNotMatch(text,/适量|未注明/);
});

test("cooking resume tracks recipe changes, not photos; quantities and timer ranges stay conservative", () => {
  assert.equal(cookSignature(dish),cookSignature({...dish,cover_image_sha256:"new"}));
  assert.notEqual(cookSignature(dish),cookSignature({...dish,steps:[]}));
  assert.ok(cookSignature(dish).length<30);
  assert.deepEqual(stepSupplies(dish,dish.steps[0]).map(x=>x.name),["鸡蛋","酱油"]);
  assert.equal(scaled("2茶勺",1.5),"3茶勺");
  for (const raw of ["半勺","", "1~2个", "1/2克", "15克左右"]) assert.equal(scaled(raw,3),raw);
  assert.deepEqual(timerOptions({duration:"1分钟30秒",action:"加热1分钟30秒，静置半小时，再煮0.5分钟"}),[90,1800,30]);
  assert.equal(timerLabel(90),"1 分钟 30 秒");
  for (const action of ["3到5分钟","半小时到1小时","1-2小时","10分钟至12分钟","24小时以上","每10分钟","一分熟","1/2分钟","5分钟以内"])
    assert.deepEqual(timerOptions({action}),[],action);
});

test("a dictated note only suggests one explicit, unambiguous next amount", () => {
  const note = "这次用了两茶勺盐，有点咸，下次改成一茶勺半。";
  assert.deepEqual(practiceProposal(note,dish),{group:"seasonings", i:0, name:"盐", amount:"一茶勺半"});
  for (const raw of ["这次用了两茶勺盐","下次盐放1/2勺","下次盐放一两勺","盐和鸡蛋下次改成1茶勺","盐下次不要改为2克","盐改成1到2克","盐下次少放2克"])
    assert.equal(practiceProposal(raw,dish),undefined,raw);
  assert.equal(practiceProposal(note,{...dish,seasonings:[{name:"盐"},{name:"盐（汤）"}]}),undefined);
  assert.equal(practiceProposal("酱油下次改为1茶勺",dish).name,"酱油");
});

test("portable recipe exports a bounded, inert, local copy without source or service credentials", async () => {
  const key = "a".repeat(64);
  const food = { ...dish, title:"<script>alert(1)</script>", token:"private-secret", source_url:"https://example.invalid",
    cover_image_sha256:key, steps:[{title:"第 1 步",action:"<img onerror=bad>",image_sha256:"x"}] };
  assert.throws(()=>offlinePage({...food,summary_only:true},new Map(),"",""), /完整步骤/);
  const html = offlinePage(food,new Map([[key,"data:image/png;base64,AAAA"],["x","data:image/svg+xml;base64,AAAA"]]),"需核对","2027-01-01");
  assert.match(html,/default-src 'none'/);
  assert.match(html,/&lt;script&gt;/);
  assert.match(html,/需核对/);
  assert.match(html,/data:image\/png/);
  assert.doesNotMatch(html,/<script|private-secret|example\.invalid|svg|<img onerror/);
  assert.equal(downloadName("../../"),"随身菜谱.html");
  const seen = [];
  const images = await portableImages(food,async digest=>{seen.push(digest);return new Blob(["x"],{type:"image/svg+xml"})});
  assert.equal(images.images.size,0);
  assert.deepEqual(seen,[key]);
  assert.match(newUuid(),/^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/);
});

test("drafts survive a reconnect in this tab and never offer admin recipes to family members", async () => {
  const { readDraft, sessionDrafts } = await import("../src/kitchen.ts");
  const doc = {title:"面",servings:"",total_time:"",ingredients:[],seasonings:[],steps:[]};
  const entry = { document: doc, revision:"c".repeat(64) };
  const data = { "kitchen-edit:one": JSON.stringify(entry), "practice:two":"上次忘了加盐", "other":"x", "kitchen-edit:bad":"{bad" };
  const store = { length:Object.keys(data).length, key:i=>Object.keys(data)[i], getItem:key=>data[key] };
  assert.deepEqual(readDraft(data["kitchen-edit:one"]), entry);
  assert.equal(readDraft(JSON.stringify({...entry,document:{...doc,ingredients:["raw"]}})),undefined);
  assert.deepEqual(sessionDrafts(store,false),[{id:"two",final:false}]);
  assert.deepEqual(sessionDrafts(store,true),[{id:"one",final:true},{id:"two",final:false}]);
});

test("a mobile cookbook link opens the creator search without changing other entry points", () => {
  const query = initialMenuQuery("?owner=1&view=menu&q=" + encodeURIComponent("测试厨房"));
  assert.equal(query, "测试厨房");
  const lookup = createMenuIndex(standardName);
  const selected = [dish, other].filter(recipe => queryMatches(parseQuery(query, standardName), lookup(recipe).search, recipe));
  assert.deepEqual(selected.map(recipe => recipe.id), ["egg"]);
  assert.equal(initialMenuQuery("?view=menu&q=" + encodeURIComponent("午饭 & 晚餐")), "午饭 & 晚餐");
  assert.equal(initialMenuQuery("?view=menu&q=%20%20"), "");
  assert.equal(initialMenuQuery("?view=menu&q=" + "a".repeat(300)).length, 120);
  assert.equal(initialMenuQuery("?view=planner&q=煎鱼"), "");
  assert.equal(initialMenuQuery("?pairing=first&q=鱼"), "");
});
