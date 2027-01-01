import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createMenuIndex, recipeOrderCategories, recipeSearchText } from "../src/menu.ts";
import { illustrations, seasoningTray } from "../src/seasonings.ts";
import { cookSignature, stepAmounts } from "../src/kitchen.ts";
import "./views.mjs";

const { RecipeContent, safeSourceUrl, readingAmount } = await import("../src/RecipeContent.tsx");
const { RecipeSupplies } = await import("../src/RecipeSupplies.tsx");
const { RemoveCandidate, RemovedRecipes } = await import("../src/RecipeCandidates.tsx");
const { ingredientIcon, ingredientIllustrations } = await import("../src/ingredients.ts");
const { default: CookMode } = await import("../src/CookMode.tsx");
const render = recipe => renderToStaticMarkup(React.createElement(RecipeContent, { recipe, renderImage: (digest, alt) => React.createElement("img", { src: `/test/${digest}`, alt }) }));

function checkSprite(file, expected) {
  const sprite = readFileSync(new URL("../src/" + file, import.meta.url), "utf8");
  const ids = [...sprite.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);
  assert.equal(new Set(ids).size, ids.length);
  const symbols = [...sprite.matchAll(/<symbol id="([^"]+)"/g)].map(m => m[1]);
  assert.deepEqual(symbols.sort(), expected.sort());
  for (const m of sprite.matchAll(/(?:href="|url\()#([\w-]+)/g)) assert.ok(ids.includes(m[1]), m[1]);
  assert.doesNotMatch(sprite, /<script|href="(?!#)|url\((?!#)/i);
}

test("every seasoning alias uses an existing local illustration with resolved references", () => {
  checkSprite("seasoning-icons.svg", [...Object.keys(illustrations), "other"]);
  for (const [icon, words] of Object.entries(illustrations)) {
    for (const name of words.split(" ")) {
      assert.equal(seasoningTray([{name}])[0].icon, icon, name);
      assert.equal(ingredientIcon(name), "seasoning-icons.svg#" + icon, name);
    }
  }
});

test("ingredient illustrations match whole names and preserve the distinct seasoning palette", () => {
  checkSprite("ingredient-icons.svg", Object.keys(ingredientIllustrations));
  for (const [icon, words] of Object.entries(ingredientIllustrations)) {
    for (const name of words.split(" ")) assert.equal(ingredientIcon(name), "ingredient-icons.svg#" + icon, name);
  }
  assert.equal(ingredientIcon(" 土豆（去皮前） "), "ingredient-icons.svg#potato");
  assert.equal(ingredientIcon("排骨(焯水)"), "ingredient-icons.svg#ribs");
  assert.equal(ingredientIcon("八带鱼"), ingredientIcon("八爪鱼"));
  assert.notEqual(ingredientIcon("带鱼"), ingredientIcon("八爪鱼"));
  assert.equal(ingredientIcon("排骨酱"), "seasoning-icons.svg#ribsauce");
  assert.equal(ingredientIcon("洋葱"), "ingredient-icons.svg#onionBulb");
  assert.equal(ingredientIcon("葱"), "seasoning-icons.svg#onion");
  assert.equal(ingredientIcon("姜米"), "seasoning-icons.svg#ginger");
  assert.equal(ingredientIcon("鸡蛋清"), "ingredient-icons.svg#white");
  assert.equal(ingredientIcon("鸡汤"), "seasoning-icons.svg#broth");
  assert.equal(seasoningTray([{name:"土豆"}])[0].icon, "other");
  for (const name of [undefined, null, "", "toString", "鸡子", "鸡蛋或豆腐", "土豆泥酱", "鸡蛋（破损", "蒜香排骨", "https://example.org/#egg"]) {
    assert.equal(ingredientIcon(name), undefined, name);
  }
});

test("recipe shortcuts keep a continuous method and require an explicit removal reason", () => {
  const recipe = { id: "demo", menu_revision: 4, title: "蒜香虾", steps: [
    { title: "处理虾", action: "去虾线" }, { title: "翻炒", action: "炒至变色" },
  ] };
  const owner = renderToStaticMarkup(React.createElement(RecipeContent, { recipe, compact: true, editStep: () => {} }));
  assert.match(owner, /修改第 1 步.*去虾线.*修改第 2 步.*炒至变色/);
  assert.doesNotMatch(render(recipe), /修改第|editStep/);
  const confirm = renderToStaticMarkup(React.createElement(RemoveCandidate, { recipe, close() {}, removed() {} }));
  assert.match(confirm, /蒜香虾/);
  assert.match(confirm, /回顾盘点.*广告推广.*烹饪技巧.*其他非菜谱/);
  assert.equal(confirm.match(/aria-pressed="false"/g).length, 4);
  assert.match(confirm, /disabled="">确认移出/);
  const restore = renderToStaticMarkup(React.createElement(RemovedRecipes, { close() {}, refresh() {} }));
  assert.match(restore, /已移出的菜谱/);
  assert.match(restore, /\/admin\/review\?scope=hidden/);
});

test("inline food icons preserve doses, stages, editing and the plain-text fallback", () => {
  const recipe = { ingredients: [
    {name:"鸡蛋（打散）", amount:"2个", stage:"蛋液",note:"先蒸一半"},
    {name:"特色配菜<script>", amount:"一小把"}, {name:"鸡蛋", stage:"收尾"}, {name:"葱", amount:"10克"},
  ] };
  const original = structuredClone(recipe);
  const show = props => renderToStaticMarkup(React.createElement(RecipeSupplies, {recipe, ...props}));
  const html = show({multiplier:1.5});
  assert.equal(html.match(/class="ingredientIcon"/g)?.length, 3);
  assert.equal(html.match(/aria-hidden="true" focusable="false"/g)?.length, 3);
  assert.match(html, /#egg.*鸡蛋（打散）.*蛋液.*3个.*特色配菜&lt;script&gt;.*一小把.*原方.*#egg.*鸡蛋.*收尾.*#onion.*葱.*15克.*先蒸一半/);
  assert.doesNotMatch(html, /<button|#other|<script>|适量|<input/);
  const owner = show({editAmount:()=>{},pending:new Set(["ingredients:2"])});
  assert.equal(owner.match(/<button/g)?.length, 4);
  assert.equal(owner.match(/class="needsCheck"/g)?.length, 1);
  assert.match(owner, /修改鸡蛋用量，收尾，待核对/);
  assert.deepEqual(recipe, original);
});

test("seasoning pictures never decide identity, doses or the original indices", () => {
  const items = [
    { name: "盐（腌肉）", amount: "2克" }, { name: "生抽" }, { name: "盐(收汁)", amount: "1克" },
    { name: "老抽" }, { name: "酱油" }, { name: "生抽酱油" }, { name: "盐", stage: "焯水" },
    { name: "酱油或盐" }, { name: "toString" }, {}, {},
  ];
  const original = structuredClone(items);
  const tray = seasoningTray(items);
  assert.deepEqual(tray.map(x => x.name), ["盐","生抽","老抽","酱油","生抽酱油","酱油或盐","toString","未命名调料","未命名调料"]);
  assert.deepEqual(tray.map(x => x.icon), ["salt","soy","dark","soybase","soy","other","other","other","other"]);
  assert.deepEqual(tray[0].parts.map(x => [x.label,x.item.amount,x.index]),
    [["腌肉","2克",0],["收汁","1克",2],["焯水",undefined,6]]);
  assert.deepEqual(items,original);
});

test("compact recipes show every seasoning, qualifier, note and check without extra taps", () => {
  const recipe = { title:"家常炖菜", ingredients:[{name:"土豆",amount:"两个",note:"切块"}],
    seasonings:[{name:"盐（调汁）",amount:"2克"},{name:"生抽", amount:"10毫升"},{name:"盐（收汁）",note:"先尝再加"},
      {name:"<script>未知特殊调料</script>（可选）"},...Array.from({length:20},(_,n)=>({name:"料"+n}))],
    pending_item_ids:["seasonings:2"], steps:[{action:"下锅"},{action:"收汁"}] };
  const show = props => renderToStaticMarkup(React.createElement(RecipeContent,{recipe,compact:true,...props}));
  const html = show({});
  assert.equal(html.match(/class="seasoningIcon"/g)?.length,23);
  assert.equal(html.match(/class="needsCheck"/g)?.length,1);
  assert.match(html,/调汁.*2克.*收汁.*待核对.*生抽.*10毫升.*&lt;script&gt;未知特殊调料.*可选.*料19.*切块.*先尝再加/);
  assert.match(html,/详细做法.*下锅.*收汁.*简介和做法概览/);
  assert.doesNotMatch(html,/记用量|checkbox|<script>|适量|<button/);
  const owner = show({editAmount:()=>{}});
  assert.match(owner,/修改盐（收汁）用量，待核对/);
  assert.match(owner,/修改生抽用量，10毫升/);
  assert.doesNotMatch(owner,/记用量|checkbox|<script>/);
});

test("cooking is one scrollable list with supplies, timers and source links, including on resume", () => {
  const recipe = { title:"香辣肉丝", source_url:"https://www.bilibili.com/video/BVdemo?p=3",
    seasonings:[{name:"生抽",amount:"5克"},{name:"盐（调汁）",amount:"半勺"}],
    steps:[{title:"切肉",action:"切丝",start_time:0},{title:"调汁",action:"加盐和生抽",start_time:7.5},
      {title:"翻炒",action:"下锅翻炒",duration:"30秒",heat:"中火"},{title:"起锅",action:"装盘"}] };
  const initial = {signature:cookSignature(recipe),index:2,multiplier:2,checked:["seasonings0"],note:"留意咸度"};
  const show = data => renderToStaticMarkup(React.createElement(CookMode, {
    recipe, initial:data, image:i=>i===1?React.createElement("img",{src:"step.jpg",alt:"调汁"}):null,
  }));
  const html=show(initial);
  assert.equal(html.match(/class="cookStep"/g)?.length,4);
  assert.match(html,/切肉.*切丝.*调汁.*step.jpg.*加盐和生抽.*生抽 10克.*半勺 （原方）.*翻炒.*中火 · 30秒.*计时 30 秒.*起锅.*装盘/);
  assert.match(html,/BVdemo\?p=3&amp;t=7"/);
  assert.match(html,/做好了/);
  assert.doesNotMatch(html,/上一步|下一步|checkbox|菜谱有变动|<progress/);
  assert.match(show({...initial,signature:"old"}),/菜谱有变动.*生抽.*5克/);
});

test("step hints don't duplicate written doses or confuse a different number with the same suffix", () => {
  const recipe={seasonings:[{name:"盐",amount:"5克"},{name:"糖"}]};
  for(const action of ["加 5 克盐","盐 5克，糖拌匀"]) assert.deepEqual(stepAmounts(recipe,{action},1),[]);
  for(const action of ["加15克盐","加0.5克盐","加3至5克盐","加盐和糖"]) assert.deepEqual(stepAmounts(recipe,{action},1),["盐 5克"]);
  assert.deepEqual(stepAmounts(recipe,{action:"加5克盐"},2),["盐 10克"]);
});

test("compound sauces don't accidentally include the meat or oil in step reminders", () => {
  const recipe = { ingredients: [{name:"排骨",amount:"1000克"}],
    seasonings: [{name:"排骨酱",amount:"30克"},{name:"油",amount:"10克"},{name:"蚝油",amount:"5克"}] };
  assert.deepEqual(stepAmounts(recipe,{action:"调汁，混合排骨酱和蚝油。"},1),["排骨酱 30克","蚝油 5克"]);
  assert.deepEqual(stepAmounts(recipe,{action:"锅里加油，排骨拌排骨酱。"},1),["排骨 1000克","排骨酱 30克","油 10克"]);
});

test("compact steps keep book pages and shared images distinct from side-by-side video shots", () => {
  const recipe = { title:"鸡蛋", cover_image_sha256:"cover", cover_source_kind:"ai_generated",
    steps: [{title:"翻炒",action:"拌匀",image_sha256:"pan"},{title:"调味",image_sha256:"pan"},
      {title:"装盘",image_sha256:"page",screenshot_page:4}] };
  const html = renderToStaticMarkup(React.createElement(RecipeContent, {recipe, compact:true,
    renderImage: digest => React.createElement("img", {src:"/test/"+digest})}));
  assert.equal(html.match(/class="stepPhoto"/g)?.length,1);
  assert.match(html,/翻炒.*stepPhoto.*test\/pan.*拌匀.*与第 1 步共用配图.*原书摘图 · PDF 第 4 页/);
  assert.match(html,/简介和做法概览.*test\/cover.*AI 生成示意图 · 非实拍/);
});

test("reading notes link complete replay addresses without trusting other source text", () => {
  const base = "https://www.bilibili.com/video/BV1ab4z5Y6c7";
  const notes = ["用量 " + base + "?t=0，复述 " + base + "?t=931。",
    "评论 " + base + "/#reply81293 同版 https://www.youtube.com/watch?v=abC9_f-1234",
    "<b>原句</b> javascript:alert(1) https://www.bilibili.com.evil.test/video/BV1ab4z5Y6c7?t=3",
    [base + "?t=-1", base + "?t=1.2", base + "?t=3&next=https://evil.test", base + "?t=4#other",
      "https://elsewhere.test/?url=" + base + "?t=7", base.replace("https:", "http:") + "?t=8"].join(" ")];
  for (const steps of [[], [{ title: "下锅", action: "翻炒" }]]) {
    const html = render({ title: "试做", reading_suggestion: true, steps, uncertain_points: notes });
    assert.equal((html.match(/<a /g) || []).length, 4);
    assert.equal((html.match(/target="_blank" rel="noreferrer"/g) || []).length, 4);
    assert.match(html, /\?t=0".*回看 0:00 ↗<\/a>，复述 .*\?t=931".*回看 15:31 ↗<\/a>。/);
    assert.match(html, /#reply81293".*B站评论.*YouTube 视频/);
    assert.match(html, /&lt;b&gt;原句&lt;\/b&gt;/);
    assert.doesNotMatch(html, /href="(?:http:|javascript:|https:\/\/www.bilibili.com.evil)/);
  }
});

test("readings shorten a single approximate amount without rounding, scaling, or changing the original", () => {
  assert.equal(readingAmount("大概就是0.5克"), "约0.5克");
  assert.equal(readingAmount("大约搁了有50克"), "约50克");
  assert.equal(readingAmount("差不多有一克"), "约一克");
  for (const amount of ["大约6-10克", "大概只有10克都不到的样子", "大约是所有底料的4倍", "一勺差不多有5克", "3大勺大约20克左右"]) {
    assert.equal(readingAmount(amount), amount);
  }
  const recipe = { title: "面", ingredients: [{name: "水", amount: "大概是500毫升"}], steps: [{}] };
  assert.match(render({ ...recipe, reading_suggestion: true }), /title="大概是500毫升">约500毫升/);
  assert.match(render(recipe), />大概是500毫升</);
});

test("frame notes cite the original step without mixing with the reading or rendering source markup", () => {
  const recipe = { title: "炒蛋", steps: [{ action: "翻炒" }, { action: "出锅" }],
    frame_notes: [{ text: "出锅前再淋油。", items: ["steps:1"],
      frames: [{ step: 0, caption: "中火" }, { step: 1, caption: "<script>热油</script>" }] }] };
  const html = render(recipe);
  assert.match(html, /出锅前再淋油。/);
  assert.match(html, /查看第 1、2 步截图文字/);
  assert.match(html, /&lt;script&gt;热油/);
  assert.doesNotMatch(html, /<script>/);
  assert.doesNotMatch(render({ ...recipe, reading_suggestion: true }), /出锅前再淋油/);
});

test("pending positions, ingredient stages and notes survive offline without crossing into a reading", () => {
  const recipe = {
    title: "面包", source_url: "pdf://book#page=1",
    ingredients: [{ name: "面粉", amount: "20克", stage: "酵头" },
      { name: "面粉", amount: "100克", stage: "面团", note: "<script>分次用</script>" }],
    seasonings: [{ name: "盐", note: "已计入主面团" }],
    steps: [{ title: "准备" }, { title: "和面" }],
    pending_item_ids: ["ingredients:1", "seasonings:0", "steps:1"]
  };
  const html = render(recipe);
  assert.equal(html.match(/class="needsCheck"/g)?.length, 3);
  assert.match(html, /面粉<small class="ingredientNote">酵头/);
  assert.match(html, /面团 · &lt;script&gt;分次用/);
  assert.match(html, /盐<small class="needsCheck">待核对/);
  assert.match(html, /和面<small class="needsCheck">待核对/);
  assert.doesNotMatch(html, /<script>|准备<small/);
  assert.doesNotMatch(render({ ...recipe, reading_suggestion: true }), /needsCheck|均待核对/);
  const all = render({ ...recipe, pending_item_ids: [...recipe.pending_item_ids, "ingredients:0", "steps:0"] });
  assert.match(all, /均待核对，请以原书为准/);
  assert.doesNotMatch(all, /needsCheck|原视频/);
});

test("saved book excerpts identify the PDF page for each original step", () => {
  const recipe = { title: "面包", source_url: "pdf://book#page=3", steps: [{}, {}, {}],
    frame_notes: [{ text: "按原书核对面粉。", items: ["ingredients:0"], frames: [
      { step: 0, caption: "<i>面粉</i>", page: 3 }, { step: 1, caption: "筛粉", page: 3 },
      { step: 2, caption: "混匀", page: 4 }
    ] }] };
  const html = render(recipe);
  assert.match(html, /对照原书/);
  assert.match(html, /查看PDF 第 3、4 页摘录/);
  assert.match(html, /PDF 第 3 页 · 第 1 步 · &lt;i&gt;面粉/);
  assert.match(html, /PDF 第 4 页 · 第 3 步 · 混匀/);
  assert.doesNotMatch(html, /原片|<i>/);
  assert.match(render({ ...recipe, reading_suggestion: true, steps: [] }), /书页内容待核对/);
});

test('shared images stay available without displaying duplicate photos in the step list', () => {
  const html = render({ title: '炖汤', steps: [
    { title: '备料', image_sha256: 'shared' }, { title: '加水', image_sha256: 'water' },
    { title: '慢炖', image_sha256: 'shared' },
  ] });
  assert.equal(html.match(/共用配图/g)?.length, 1);
  assert.match(html, /与第 1 步共用配图<\/summary><img[^>]+shared/);
  assert.equal(html.match(/src="\/test\/shared"/g)?.length, 2);
});

test('multiple verified photos share one step and keep the original first', () => {
  const html = render({ title: '炒蛋', steps: [{title: '搅拌'}, {title: '入锅', image_sha256: 'egg'}],
    assets: [
      {sha256: 'egg', kind: 'recipe_image', step_index: 1},
      {sha256: 'pan', kind: 'recipe_image', step_index: 1},
      {sha256: 'other', kind: 'recipe_cover', step_index: 1},
      {sha256: 'stale', kind: 'recipe_image', step_index: 0},
    ] });
  assert.match(html, /入锅.*test\/egg.*图 1.*test\/pan.*图 2/);
  assert.equal(html.match(/<img/g)?.length, 2);
});

test('menu distinguishes suggestions from confirmed instructions and stale introductions', () => {
  const html = render({title: '炒蛋', reading_suggestion: true, uncertain_points: ['油量待确认'],
    summary: '原稿错误', dish_info: {method: '原稿错误'}, steps: [{ title: '翻炒', action: '炒匀' }]});
  assert.match(html, /AI 整理稿/);
  assert.match(html, /<details open=""><summary>整理稿说明.*对照原片.*油量待确认.*菜品简介/);
  assert.equal(html.match(/油量待确认/g)?.length, 1);
  assert.match(html, /炒匀/);
  assert.doesNotMatch(html, /原稿错误/);
  const intro = { based_on_reading: true, summary: '来自整理稿' };
  assert.doesNotMatch(render({ reading_suggestion: true, steps: [{ title: '炒蛋' }] }), /整理稿说明/);
  assert.match(render({reading_suggestion: true, dish_info: intro, steps: [{title: '炒蛋'}]}), /来自整理稿/);
  assert.doesNotMatch(render({dish_info: intro}), /来自整理稿/);
  const checked = { summary: '已核实的原稿介绍', checked_for_reading: true };
  const htmlWithInfo = render({ reading_suggestion: true, dish_info: checked, steps: [{ title: '炒蛋' }] });
  assert.match(htmlWithInfo, /已核实的原稿介绍/);
  assert.match(htmlWithInfo, /对照当前整理稿核对/);
  assert.doesNotMatch(render({ dish_info: checked }), /已核实的原稿介绍/);
});

test('mobile displays neutral reading notes without private review evidence or a blanket pending label', () => {
  const ai_corrections = { 'ingredients:0': { correction: '私有纠正', reason: '私有证据' } };
  const html = render({ title: '拌面', reading_suggestion: true, uncertain_points: ['葱花留到最后撒。'],
    ingredients: [{ name: '面条' }], steps: [{ action: '拌匀' }], ai_corrections,
    review: { ai_corrections, ai_verifications: ai_corrections }, pending_item_ids: ['ingredients:0'] });
  assert.match(html, /整理稿说明（1） · 对照原片.*葱花留到最后撒/);
  assert.doesNotMatch(html, /私有|待确认|待核对|待核实|AI 已纠正|AI 已核实/);
});

test('source-only readings show the explanation and retain the original video link', () => {
  const html = render({ title: '花絮', reading_suggestion: true, uncertain_points: ['多道菜混剪'],
    steps: [], source_url: 'https://www.bilibili.com/video/BVdemo', creator_name: '厨房老师' });
  for (const label of ['视频内容待核对', '多道菜混剪', '查看原视频', '厨房老师']) assert.ok(html.includes(label));
  assert.doesNotMatch(html, /详细做法|菜品简介|用料清单/);
});

test('supplemental book images show their source page', () => {
  const html = render({title: '面包', reading_suggestion: true, source_url: 'pdf:///book.pdf#page=1',
    uncertain_points: ['面粉用量'], steps: [{title: '揉面', image_sha256: 'page', screenshot_page: 310}]});
  assert.match(html, /对照原书/);
  assert.doesNotMatch(html, /原视频/);
  assert.match(html, /src="\/test\/page"/);
  assert.match(html, /原书摘图 · PDF 第 310 页/);
});

test("the dish detail renders cached ingredients, seasoning and actual cooking instructions", () => {
  const html = render({
    id: "egg", title: "炒鸡蛋", creator_name: "家常厨房", source_url: "https://www.bilibili.com/video/BVdemo",
    ingredients: [{ name: "鸡蛋", amount: "2个" }, { name: "葱花" }], seasonings: [{ name: "盐" }],
    prep_items: ["打散鸡蛋"], tools: ["炒锅"], summary_tips: ["出锅前再撒葱花"],
    steps: [{ title: "炒制", action: "将蛋液倒入锅中翻炒", heat: "中火", duration: "30秒", image_sha256: "image" }],
  });
  for (const text of ["菜品简介", "主要用料：鸡蛋、葱花", "主要食材", "调料", "盐", "打散鸡蛋", "炒锅", "详细做法", "将蛋液倒入锅中翻炒", "中火 · 30秒", "出锅前再撒葱花", "查看原视频"]) assert.ok(html.includes(text), text);
  assert.match(html, /src="\/test\/image"/);
  assert.doesNotMatch(html, /适量|AI 根据|外部参考/);
});

test("AI dish information augments original steps and distinguishes external references", () => {
  const html = render({
    id: "egg", title: "炒蛋", steps: [{ action: "按原菜谱翻炒" }],
    dish_info: { summary: "鸡蛋与葱花一起炒制。", method: "打蛋后炒制。", origin: "参考资料提到类似家常做法。", sources: [{ title: "外部参考标题", url: "https://example.com/dish", excerpt: "候选来源描述" }] },
  });
  for (const text of ["鸡蛋与葱花一起炒制", "打蛋后炒制", "按原菜谱翻炒", "AI 根据本菜谱整理", "尚未核实与这份菜谱的对应关系", "外部参考标题"]) assert.ok(html.includes(text), text);
  assert.match(html, /href="https:\/\/example.com\/dish"/);
});

test("missing facts stay absent and source text cannot introduce executable links or HTML", () => {
  const html = render({ id: "empty", title: "待补充", source_url: "javascript:alert(1)", dish_info: { summary: "<script>bad</script>", sources: [{ title: "链接", url: "data:text/html,bad" }] } });
  assert.match(html, /暂时没有用料清单/);
  assert.match(html, /暂时没有详细步骤/);
  assert.match(html, /&lt;script&gt;bad&lt;\/script&gt;/);
  assert.doesNotMatch(html, /href=|<script>|适量|中火/);
  assert.equal(safeSourceUrl("//example.com"), undefined);
});

test("external reference confidence and unavailable search results remain explicit", () => {
  const html = render({ id: "dish", title: "菜", dish_info: { search_status: "failed", warnings: ["同名做法可能不同"], sources: [
    { title: "同名菜", match_status: "unverified" }, { title: "相近做法", match_status: "possible_match" },
  ] } });
  for (const text of ["可能不是同一道菜，未采用其历史内容", "可能相关，尚待核实", "未能查询外部资料", "同名做法可能不同"]) assert.ok(html.includes(text), text);
  assert.match(render({ id: "dish", title: "菜", dish_info: { search_status: "no_results" } }), /暂时没有找到可供参考的外部资料/);
});

test("menu indexing searches dish facts without scanning the entire recipe document", () => {
  const recipe = { id: "noodles", title: "虾仁炒面", category: "主食", ingredients: [{ name: "虾仁" }], seasonings: [{ name: "黑胡椒" }], creator_name: "厨房老师", steps: [{ action: "与检索无关的很长文本" }] };
  assert.ok(recipeSearchText(recipe).includes("黑胡椒"));
  assert.ok(recipeSearchText(recipe).includes("厨房老师"));
  assert.ok(!recipeSearchText(recipe).includes("与检索无关"));
  assert.ok(recipeOrderCategories(recipe).includes("面条"));
  assert.ok(recipeOrderCategories(recipe).includes("海鲜"));
  const index = createMenuIndex(text => text);
  assert.equal(index(recipe), index(recipe));
  const changed = index({ ...recipe, title: '葱油面', ingredients: [] });
  assert.ok(!changed.categories.includes('海鲜'));
  assert.ok(changed.search.includes('葱油面'));
});

test("offline transcript notes keep verbatim quotes and link to the right video part", () => {
  const recipe = { title: "炒蛋", source_url: "https://www.bilibili.com/video/test?p=3&t=8",
    ingredients: [{ name: "鸡蛋" }], steps: [{ action: "翻炒" }, { action: "起锅" }],
    pending_item_ids: ["ingredients:0", "steps:1"],
    transcript_notes: [{ items: ["ingredients:0", "steps:1"], text: "另有一份蛋液。", quotes: [
      { index: 0, start: 0, text: "鸡蛋" }, { index: 5, start: 12.5, text: "<b>蛋液</b>" },
      { index: 7, text: "装盘" }
    ] }] };
  const html = render(recipe);
  assert.match(html, /对照字幕.*另有一份蛋液。.*食材 1、第 2 步 · 查看原句/);
  assert.match(html, /第0行 .*p=3&amp;t=0".*第5行 .*p=3&amp;t=12".*&lt;b&gt;蛋液/);
  assert.match(html, /第7行 <\/small> 装盘/);
  assert.match(html, /起锅/);
  assert.equal(html.match(/class="needsCheck"/g)?.length, 2);
  assert.doesNotMatch(html, /<b>/);
  const unsafeSource = render({ ...recipe, source_url: "javascript:alert(1)" });
  assert.doesNotMatch(unsafeSource, /<a\b|javascript:/i);
  assert.deepEqual(unsafeSource.match(/href="[^"]*"/g), ['href="ingredient-icons.svg#egg"']);
  assert.doesNotMatch(render({ ...recipe, reading_suggestion: true }), /另有一份|对照字幕|第0行/);
});
