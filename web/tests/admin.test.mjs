import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";
import { api, post, ApiError, safeUrl, taskPath } from "../src/admin/api.ts";

const modules = new Map();
async function compiledModule(name) {
  if (modules.has(name)) return modules.get(name);
  const source = await readFile(new URL(`../src/admin/${name}`, import.meta.url), "utf8");
  let compiled = ts.transpileModule(source, { compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText;
  compiled = compiled.replace(/^import\s+["'][^"']+\.css["'];?\s*$/gm, '');
  const dependencies = [...compiled.matchAll(/from\s+["']([^"']+)["']/g)];
  for (const [, path] of dependencies) {
    const relative = new URL(path, new URL(`../src/admin/${name}`, import.meta.url));
    const local = new URL("../src/admin/", import.meta.url);
    const importPath = relative.href.startsWith(local.href)
      ? relative.href.slice(local.href.length)
      : "../" + relative.href.slice(new URL("../src/", import.meta.url).href.length);
    const resolved = path.startsWith(".") ? await compiledModule(importPath + (/\/(?:api|kitchen|timers)$/.test(path) ? ".ts" : ".tsx")) : import.meta.resolve(path);
    compiled = compiled.replaceAll(`"${path}"`, JSON.stringify(resolved)).replaceAll(`'${path}'`, JSON.stringify(resolved));
  }
  const url = `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`;
  modules.set(name, url);
  return url;
}

const { RecipeContents, scaledAmount } = await import(await compiledModule("RecipePage.tsx"));

test("admin keeps screenshot notes at original quantities and separate from reading advice", () => {
  const recipe = { title: "炒蛋", ingredients: [{ name: "鸡蛋", amount: "2个" }] };
  const frameNotes = [{ text: "全蛋2个。", items: ["ingredients:0"], frames: [{ step: 0, caption: "2个全蛋" }] }];
  const render = doc => renderToStaticMarkup(React.createElement(RecipeContents, { recipe: doc, frameNotes, multiplier: 2 }));
  const html = render(recipe);
  assert.match(html, /全蛋2个/);
  assert.match(html, /4个/);
  assert.match(html, /原片份量/);
  assert.match(html, /第 1 步截图文字/);
  assert.doesNotMatch(render({ ...recipe, steps: [{}], reading_suggestion: true }), /全蛋2个/);
});

test('step photos are collapsed by digest even when the original URLs differ', () => {
  const recipe = { title: '炖汤', steps: [{}, {}, {}, {}] };
  const images = [{ index: 0, url: '/step-0' }, { index: 1, url: '/step-1', sha256: 'shared' },
    { index: 2, url: '/step-2' }, { index: 3, url: '/step-3', sha256: 'shared' }];
  const html = renderToStaticMarkup(React.createElement(RecipeContents, { recipe, images }));
  assert.equal(html.match(/共用配图/g)?.length, 1);
  assert.match(html, /与第 2 步共用配图<\/summary><img[^>]+step-3/);
  assert.equal(html.match(/class="adm-step-image"/g)?.length, 4);
});

test('reading introductions require a matching version or an explicit recheck', () => {
  const recipe = { title: '面包', reading_suggestion: true, steps: [{ title: '预热' }] };
  const render = info => renderToStaticMarkup(React.createElement(RecipeContents, { recipe, info }));
  const original = { summary: '核过的介绍' };
  assert.doesNotMatch(render(original), /核过的介绍/);
  const html = render({ ...original, checked_for_reading: true });
  assert.match(html, /核过的介绍/);
  assert.match(html, /对照当前整理稿核对/);
  assert.match(render({ ...original, based_on_reading: true }), /核过的介绍/);
});

test('book readings distinguish page excerpts from video subtitles', () => {
  const recipe = { title: '面包', reading_suggestion: true, source_url: 'pdf:///book.pdf#page=1',
    steps: [{ title: '预热', action: '预热烤箱', evidence: 'PDF 第 2 页' }] };
  const html = renderToStaticMarkup(React.createElement(RecipeContents, { recipe }));
  assert.match(html, /核对书页/);
  assert.match(html, /PDF 第 2 页/);
  assert.doesNotMatch(html, /核对字幕/);
});

test('reading suggestions link the action to its source and distinguish incomplete footage', () => {
  const recipe = { title: '炒蛋', reading_suggestion: true, uncertain_points: ['食材不详'] };
  const empty = renderToStaticMarkup(React.createElement(RecipeContents, { recipe }));
  assert.match(empty, /视频内容待核对/);
  assert.doesNotMatch(empty, /一步一步/);
  const steps = [{ title: '翻炒', action: '翻炒均匀', evidence: '我们把它炒匀', start_time: 61.5 }];
  const html = renderToStaticMarkup(React.createElement(RecipeContents, { recipe: { ...recipe, steps },
    images: [{ index: 0, url: '/media/supplement-0', page: 310 }] }));
  assert.match(html, /核对字幕 · 1:01/);
  assert.match(html, /我们把它炒匀/);
  assert.match(html, /src="\/media\/supplement-0"/);
  assert.match(html, /原书摘图 · PDF 第 310 页/);
});
const { libraryQuery } = await import(await compiledModule("LibraryPage.tsx"));
const { RecipeCard, OverviewStats } = await import(await compiledModule("HomePage.tsx"));
const { default: TasksPage, GenerationDishes, queueOptions, controlOptions, matchesTaskFilter, taskExecutionLabels } = await import(await compiledModule("TasksPage.tsx"));
const { aiFrameCandidates, queueQuery, CoverAssessment, reviewItems, itemFilter, ItemCheck, QueueStatus, ReviewAssessment, reviewStatus } = await import(await compiledModule("ReviewPage.tsx"));
const { CorrectionDetails, ReviewHistory } = await import(await compiledModule("ReviewCorrections.tsx"));
const { CookingAssessment } = await import(await compiledModule("CookingAssessment.tsx"));
const { ReadingSources, EvidencePanel, ReadingQuestion, questionLines } = await import(await compiledModule("ReviewEvidence.tsx"));

test("pending review shows replay notes without treating other notes as open issues", () => {
  const url = "https://www.bilibili.com/video/BV1234567890?t=68";
  const points = ["后段用量不同 " + url, "另备一碗水", "https://example.com/?t=0"];
  const review = { ai_valid: true, ai_review: { classification: "recipe", reason: "原稿初审说明" }, needs_confirmation: true };
  const show = changes => renderToStaticMarkup(React.createElement(ReviewAssessment, {
    review: { ...review, ...changes }, issues: 1, points
  }));
  assert.match(show({}), /原片片段（1 条说明）.*后段用量不同 .*回看 1:08/);
  assert.doesNotMatch(show({}), /另备一碗水|example\.com/);
  for (const update of [{ ai_valid: false }, { needs_confirmation: false }, { manual_completed: true }]) {
    assert.doesNotMatch(show(update), /回看|后段用量不同/);
  }
  const row = renderToStaticMarkup(React.createElement(ReadingQuestion, { text: points[0], cues: [] }));
  assert.ok(row.includes('href="' + url + '"'));
  const recipe = { title: "测试", reading_suggestion: true, uncertain_points: points, steps: [] };
  const detail = renderToStaticMarkup(React.createElement(RecipeContents, { recipe }));
  assert.match(detail, /视频内容待核对.*回看 1:08.*另备一碗水/);
});

test("question line numbers refer to original zero-based cues with separate ranges and no duplicate quotations", () => {
  assert.deepEqual(questionLines("第0、2至4行和第3、7—8行", 9), [0, 2, 3, 4, 7, 8]);
  assert.deepEqual(questionLines("第1步，第5到0行，第4行，第1至99999999999行", 4), []);
  const cues = [{text: "倒入油", start: 0}, null, {text: "放盐", start_time: 13.5}];
  const render = text => renderToStaticMarkup(React.createElement(ReadingQuestion, { text, cues, source: "https://example.com/video?p=1" }));
  const html = render("第0、1、2行的盐？");
  assert.match(html, /第0行.*t=0.*倒入油.*第2行.*t=13.*放盐/);
  assert.doesNotMatch(render("第3行"), /对照原始字幕/);
  const panel = renderToStaticMarkup(React.createElement(EvidencePanel, { data: {recipe: {}, transcript: cues} }));
  assert.match(panel, /第0行.*第2行/);
  assert.doesNotMatch(panel, /第1行/);
});

test("frame evidence uses the referenced original step and finds notes by text or caption", () => {
  const data = { recipe: {}, step_images: [{index: 0, url: "/early"}, {index: 1, url: "/correct"}],
    frame_notes: [{text: "原稿的用量待核", items: ["ingredients:0"], frames: [{ step: 1, caption: "半斤" }]}] };
  const html = renderToStaticMarkup(React.createElement(EvidencePanel, { data }));
  assert.match(html, /补充依据.*原稿的用量待核.*原稿第 2 步.*半斤.*\/correct/);
  assert.doesNotMatch(html, /early/);
  const render = search => renderToStaticMarkup(React.createElement(ReadingSources, { data, search }));
  assert.match(render("用量"), /correct/);
  assert.match(render("半斤"), /correct/);
  assert.doesNotMatch(render("一斤"), /correct/);
});

test("approximate readings retain their evidence and do not become exact scalable amounts", () => {
  const recipe = {title: "面", reading_suggestion: true, steps: [{}], ingredients: [{name: "水", amount: "大概放个50克"}]};
  const html = renderToStaticMarkup(React.createElement(RecipeContents, { recipe, multiplier: 2 }));
  assert.match(html, /title="大概放个50克">约50克/);
  assert.doesNotMatch(html, /100克/);
});
const { default: AcquisitionPage } = await import(await compiledModule("AcquisitionPage.tsx"));

test("acquisition accepts video links, share text and local MP4", () => {
  const html = renderToStaticMarkup(React.createElement(AcquisitionPage, { navigate() {} }));
  assert.match(html, /抖音分享文案/);
  assert.match(html, /<option value="agent" selected="">自动整理、核对并更新菜单/);
  assert.match(html, /b23.tv/);
  assert.match(html, /v.douyin.com/);
  assert.match(html, /accept=".mp4,video\/mp4"/);
  assert.match(html, /B 站主页可直接更新。抖音使用已核对的作品清单/);
});

test("a video shows completed and failed dishes independently", () => {
  const html = renderToStaticMarkup(React.createElement(GenerationDishes, { item: {
    completed_dish_count: 1, dishes: [
      { dish_id: "first", title: "炒蛋", status: "done" },
      { dish_id: "second", title: "炒青菜", status: "failed", error: "模型超时" },
    ],
  } }));
  assert.match(html, /本视频 2 道菜，已完成 1 道/);
  assert.match(html, /炒蛋 · 已完成/);
  assert.match(html, /炒青菜 · 失败/);
  assert.match(html, /模型超时/);
  assert.equal(renderToStaticMarkup(React.createElement(GenerationDishes, { item: {} })), "");
});

test("uncertain original frames remain labeled for manual approval", () => {
  const source = { status: "needs_review", url: "/api/admin/v1/media/ai", timestamp: 187.5, candidate_revision: "review-frame" };
  assert.deepEqual(aiFrameCandidates(source), [{ id: "ai", url: source.url, label: "AI 候选 · 待确认", timestamp: 187.5, candidate_revision: "review-frame" }]);
  assert.equal(aiFrameCandidates({ ...source, status: "ok" })[0].label, "AI 成品特写");
  for (const status of ["not_found", "stale", "fallback"]) assert.deepEqual(aiFrameCandidates({ ...source, status }), []);
  assert.deepEqual(aiFrameCandidates({ ...source, url: null }), []);
  assert.equal(source.status, "needs_review");
});

test("no-match retry carries the quota only for frame selection", () => {
  assert.deepEqual(controlOptions("frames", "retry-not-found", 3, false), { use_current_config: false, run_limit: 3 });
  for (const kind of ["review", "dish-info", "generation"]) {
    assert.deepEqual(controlOptions(kind, "retry-not-found", 3, false), { use_current_config: false });
  }
  assert.equal(matchesTaskFilter({ status: "completed", failed: 0, not_found: 1 }, "attention"), true);
  assert.equal(matchesTaskFilter({ status: "completed", failed: 0, needs_review: 1 }, "attention"), true);
});

test("AI task creation separates the full queue from the first execution batch", () => {
  for (const kind of ["frames", "review", "dish-info"]) {
    assert.deepEqual(queueOptions(kind, 0, 10, false), { limit: 0, run_limit: 10, create_only: false });
    assert.deepEqual(queueOptions(kind, 45, 6, true), { limit: 45, run_limit: 6, create_only: true });
    assert.deepEqual(queueOptions(kind, 0, 0, false), { limit: 0, run_limit: 0, create_only: false });
  }
  assert.deepEqual(queueOptions("generation", 10, 5, false), { limit: 10 });
});

test("only AI resume and retry requests include the chosen next batch size", () => {
  for (const kind of ["frames", "review", "dish-info"]) {
    assert.deepEqual(controlOptions(kind, "resume", 3, false), { use_current_config: false, run_limit: 3 });
    assert.deepEqual(controlOptions(kind, "retry", 0, true), { use_current_config: true, run_limit: 0 });
    assert.deepEqual(controlOptions(kind, "pause", 10, false), { use_current_config: false });
  }
  for (const kind of ["generation", "creators", "settings"]) {
    assert.deepEqual(controlOptions(kind, "resume", 5, false), { use_current_config: false });
  }
});

test("pending task filter retains later batches after an automatic pause", () => {
  const task = { kind: "frames", status: "paused", pause_reason: "batch_limit", pending: 32, failed: 0 };
  assert.equal(matchesTaskFilter(task, "pending"), true);
  assert.equal(matchesTaskFilter(task, "active"), false);
  assert.equal(matchesTaskFilter({ ...task, status: "running" }, "pending"), true);
  assert.equal(matchesTaskFilter({ ...task, status: "pending", pending: 0 }, "pending"), true);
  assert.equal(matchesTaskFilter({ ...task, status: "completed", pending: 0 }, "pending"), false);
});

test("AI batch estimates and retry labels describe pending work accurately", () => {
  for (const kind of ["frames", "review", "dish-info"]) {
    const task = { kind, run_limit: 10, pending: 24, failed: 2 };
    const labels = taskExecutionLabels(task);
    assert.equal(labels.eta, "预计本批剩余");
    assert.equal(labels.retry, "加入失败项并执行下一批（2）");
    assert.match(labels.retryHint, /与原待办共同计入本批执行数量/);
    assert.equal(taskExecutionLabels({ ...task, pending: 0 }).retry, "重试失败项（2）");
    assert.equal(taskExecutionLabels({ ...task, pending: 0 }).retryHint, "");
    assert.equal(taskExecutionLabels({ ...task, run_limit: null }).eta, "预计剩余");
  }
  assert.deepEqual(taskExecutionLabels({ kind: "generation", pending: 24, failed: 2, run_limit: 10 }), {
    eta: "预计剩余", retry: "重试失败项（2）", retryHint: "",
  });
});

test("task form defaults to queueing all recipes and offers separate queue and run actions", t => {
  globalThis.window = { location: { search: "?create=frames" } };
  t.after(() => { delete globalThis.window; });
  const html = renderToStaticMarkup(React.createElement(TasksPage, { navigate() {} }));
  assert.match(html, /加入列表数量（0 表示全部）<input[^>]*value="0"/);
  assert.match(html, /本批执行数量（0 表示全部）<input[^>]*value="10"/);
  assert.match(html, /仅加入待执行列表/);
  assert.match(html, /加入并执行首批/);
  assert.match(html, /达到本批数量后自动暂停/);
});

test("selected recipe scope keeps all selected recipes queued and bounds the first batch", t => {
  globalThis.window = { location: { search: "?create=review&recipe_ids=a,b,c" } };
  t.after(() => { delete globalThis.window; });
  const html = renderToStaticMarkup(React.createElement(TasksPage, { navigate() {} }));
  assert.match(html, /已选择 3 道菜谱/);
  assert.match(html, /加入列表数量（0 表示全部）<input[^>]*value="0"/);
  assert.match(html, /本批执行数量（0 表示全部）<input[^>]*value="3"/);
});

test("admin API sends request protection and uses uncached same-origin requests", async t => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options) => { calls.push({ url, options }); return Response.json({ ok: true }); });
  assert.deepEqual(await api("/overview"), { ok: true });
  await post("/recipes/publication", { ids: ["dish"], published: true });
  for (const { url, options } of calls) {
    assert.ok(url.startsWith("/api/admin/v1/"));
    assert.equal(options.headers.get("X-Admin-Request"), "1");
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.cache, "no-store");
  }
  assert.equal(calls[1].options.method, "POST");
  assert.deepEqual(JSON.parse(calls[1].options.body), { ids: ["dish"], published: true });
});

test("admin API preserves file upload boundaries and server explanations", async t => {
  const form = new FormData(); form.set("file", new Blob(["sample"]), "photo.png");
  t.mock.method(globalThis, "fetch", async (_url, options) => {
    assert.equal(options.headers.has("Content-Type"), false);
    assert.equal(options.body, form);
    return Response.json({ detail: "菜谱内容已变化，请重新加载。" }, { status: 409 });
  });
  await assert.rejects(api("/recipes/dish/cover", { method: "POST", body: form }), error => error instanceof ApiError && error.status === 409 && error.message.includes("已变化"));
});

test("admin API aborts remain aborts and network failures have a useful explanation", async t => {
  const abort = new DOMException("navigation", "AbortError");
  const mocked = t.mock.method(globalThis, "fetch", async () => { throw abort; });
  await assert.rejects(api("/recipes"), error => error === abort);
  mocked.mock.mockImplementation(async () => { throw new TypeError("Failed to fetch"); });
  await assert.rejects(api("/recipes"), /无法连接厨房服务/);
});

test("library requests preserve filtering while bounding pagination to the intended page size", () => {
  const query = libraryQuery("?q=鸡蛋&category=家常菜&visibility=all&published=false&page=2&page_size=99999&unrelated=1");
  assert.equal(query.get("q"), "鸡蛋");
  assert.equal(query.get("category"), "家常菜");
  assert.equal(query.get("visibility"), "all");
  assert.equal(query.get("published"), "false");
  assert.equal(query.get("page"), "2");
  assert.equal(query.get("page_size"), "24");
  assert.equal(query.has("unrelated"), false);
  assert.equal(libraryQuery("?page=-4").get("page"), "1");
  assert.equal(libraryQuery("?page=bad").get("page"), "1");
});

test("detail renders source facts, every ingredient and step without inventing amounts", () => {
  const html = renderToStaticMarkup(React.createElement(RecipeContents, { recipe: { title: "炒蛋", ingredients: [{ name: "鸡蛋", amount: "2个" }, { name: "葱花" }], seasonings: [{ name: "盐" }], tools: ["炒锅"], prep_items: ["把鸡蛋打散"], steps: [{ title: "翻炒", action: "倒入蛋液翻炒", heat: "中火", duration: "30秒", tips: "保持松软" }], summary_tips: ["按喜好调味"] }, images: [{ index: 0, url: "/api/admin/v1/media/step" }] }));
  for (const value of ["主要用料：鸡蛋、葱花", "2个", "未注明", "盐", "炒锅", "把鸡蛋打散", "倒入蛋液翻炒", "中火 · 30秒", "保持松软", "按喜好调味"]) assert.ok(html.includes(value), value);
  assert.match(html, /src="\/api\/admin\/v1\/media\/step"/);
  assert.doesNotMatch(html, /适量|JSON/);
});

test("AI background remains marked and source text cannot execute HTML or URLs", () => {
  const html = renderToStaticMarkup(React.createElement(RecipeContents, { recipe: { title: "<script>wrong</script>" }, info: { summary: "<script>bad</script>", origin: "同名菜历史", warnings: ["同名不代表相同做法"], sources: [{ title: "不安全来源", url: "javascript:alert(1)" }, { title: "外部参考", url: "https://example.com/dish", match_status: "possible_match" }] } }));
  for (const text of ["&lt;script&gt;bad&lt;/script&gt;", "尚未核实与这份菜谱的对应关系", "可能相关 · 尚待核实", "同名不代表相同做法", "暂时没有用料清单", "暂时没有详细步骤"]) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /<script>|javascript:/);
  assert.equal(safeUrl("data:text/html,bad"), undefined);
});

test("cooking portions scale only simple explicit quantities and preserve ambiguous amounts", () => {
  assert.equal(scaledAmount("250克", 2), "500克");
  assert.equal(scaledAmount("1.5 小勺", 0.5), "0.75 小勺");
  assert.equal(scaledAmount("2-3个", 2), "2-3个");
  assert.equal(scaledAmount("1/2杯", 2), "1/2杯");
  assert.equal(scaledAmount("少许", 3), "少许");
  assert.equal(scaledAmount(undefined, 2), "未注明");
});

test("recipe cards expose independent menu and visibility states with direct detail links", () => {
  const html = renderToStaticMarkup(React.createElement(RecipeCard, { recipe: { id: "sample", title: "清蒸鱼", category: "海鲜", creator_name: "家常厨房", hidden: true, published: true }, navigate() {}, selected: true, onSelect() {} }));
  assert.match(html, /已隐藏/);
  assert.match(html, /href="\/admin\/recipes\/sample"/);
  assert.match(html, /aria-label="选择清蒸鱼"/);
  assert.match(html, /checked/);
  assert.doesNotMatch(html, /菜单在售/);
  assert.equal(taskPath({ kind: "frames", id: "a/b" }), "/tasks?kind=frames&id=a%2Fb");
});

const { default: FrameEstimate, estimateFrameTime, frameBenchmarks } = await import(await compiledModule("FrameEstimate.tsx"));
test("frame experience estimate respects queue size, quota and unknown hardware", () => {
  assert.equal(estimateFrameTime('cpu', 500, 10, 24, 8), null);
  assert.equal(estimateFrameTime('3080ti', 500, 10, 24, 8), null);
  assert.equal(estimateFrameTime('a30', 500, 10, 24, 8), null);
  const batch = estimateFrameTime('a100-vllm', 500, 10, 24, 8);
  assert.equal(batch.batch, 3037.3);
  assert.equal(batch.total, 151865);
  assert.equal(estimateFrameTime('a100-vllm', 3, 10, 24, 8).count, 3);
  assert.equal(estimateFrameTime('a100-vllm', 500, 0, 24, 8).count, 500);
  assert.equal(estimateFrameTime('a100-vllm', null, 0, 24, 8).batch, null);
  assert.equal(estimateFrameTime('a100-vllm', null, 10, 24, 8).total, null);
  assert.equal(estimateFrameTime('a100-vllm', 0, 10, 24, 8).batch, 0);
  assert.equal(estimateFrameTime('cpu', 10, 0, 24, 8, 30).batch, 18000);
  assert.equal(estimateFrameTime('cpu', 10, 0, 48, 16, 30).batch, 36000);
  for (const bad of [NaN, Infinity, -1, 0]) assert.equal(estimateFrameTime('cpu', 10, 10, 24, 8, bad), null);
  assert.equal(estimateFrameTime('a100-vllm', 10, -1, 24, 8), null);
  assert.equal(estimateFrameTime('a100-vllm', 10, 1, 1, 8), null);
  assert.equal(frameBenchmarks.find(x => x.id === 'a100-vllm').samples, 44);
});
test("pre-start estimate does not pretend to detect or change actual hardware", () => {
  const html = renderToStaticMarkup(React.createElement(FrameEstimate, { total: 500, runLimit: 10 }));
  assert.match(html, /启动前 · 经验耗时预估/);
  assert.match(html, /暂无可信耗时估计/);
  assert.match(html, /不会切换任务/);
  assert.match(html, /CPU/);
});

test('generated covers are labeled synthetic and have no video timestamp', () => {
  const candidates = aiFrameCandidates({status:'needs_review', source_type:'generated', url:'/image', timestamp:null, candidate_revision:'r'});
  assert.equal(candidates[0].label, 'AI 生成示意图 · 非实拍');
  assert.equal(candidates[0].timestamp, null);
});

test("review queues keep unresolved work separate from all unconfirmed items", () => {
  assert.deepEqual(Object.fromEntries(queueQuery('content', 'pending', '鸡蛋', 2)), {
    visibility: 'all', q: '鸡蛋', page: '2', page_size: '20', review_status: 'pending'
  });
  assert.equal(queueQuery('content', 'reviewed', '', 1).get('review_status'), 'reviewed');
  assert.equal(queueQuery('content', 'unconfirmed', '', 1).get('review_status'), 'unconfirmed');
  assert.equal(queueQuery('cover', 'pending', '', 1).get('visibility'), 'visible');
  assert.equal(queueQuery('cover', 'unconfirmed', '', 1).get('visibility'), 'all');
  assert.equal(queueQuery('cover', 'hidden', '', 1).get('visibility'), 'hidden');
});

test("cooking scope selects the checked edition and cannot claim manual approval", () => {
  for (const topic of ['cook_ready', 'cook_reference']) {
    assert.equal(queueQuery('content', topic, '', 1).get('review_status'), topic);
    assert.equal(queueQuery('content', topic, '', 1).get('visibility'), 'visible');
    assert.equal(queueQuery('cover', topic, '', 1).get('cover_status'), null);
  }
  const render = props => renderToStaticMarkup(React.createElement(CookingAssessment, props));
  assert.equal(render({}), '');
  const assessment = { edition: 'reading', verdict: 'ready', reason: '仅限原书蛋清刷面法。' };
  assert.equal(render({ assessment, reading: false }), '');
  const html = render({ assessment, reading: true });
  assert.match(html, /整理稿.*可按主流程做.*蛋清刷面/);
  assert.doesNotMatch(html, /已核实|已人工确认/);
  assert.match(render({ assessment: { ...assessment, verdict: 'reference', edition: 'original' }, compact: true }),
    /原稿 · 仅供参考/);
});

test("AI cover assessment stays separate from photo provenance and manual approval", () => {
  assert.equal(queueQuery('cover', 'reviewed', '', 1).get('cover_status'), 'reviewed');
  assert.equal(queueQuery('cover', 'flagged', '', 1).get('cover_status'), 'flagged');
  assert.equal(queueQuery('cover', 'flagged', '', 1).get('visibility'), 'visible');
  assert.equal(queueQuery('cover', 'unconfirmed', '', 1).get('cover_status'), 'unconfirmed');
  assert.equal(renderToStaticMarkup(React.createElement(CoverAssessment)), '');
  const assessment = { title: '炒蛋', source_kind: 'ai_generated', reason: '只见食材', verdict: 'needs_review' };
  const html = renderToStaticMarkup(React.createElement(CoverAssessment, { assessment }));
  for (const label of ['AI 建议复核', '炒蛋', '只见食材', '非实拍', '未经人工确认']) assert.match(html, new RegExp(label));
});

test('review topics apply only to content and retain the original item IDs and manual decisions', () => {
  for (const topic of ['invalid', 'classification', 'missing', 'original', 'questions', 'reading']) {
    assert.equal(queueQuery('content', topic, '', 1).get('review_status'), topic);
    assert.equal(queueQuery('cover', topic, '', 1).get('cover_status'), null);
  }
  const data = { recipe: { ingredients: ['蛋', { name: '番茄', amount: '一个' }], steps: [{ action: '炒' }] },
    reading_recipe: { title: '炒蛋', steps: [{ action: '炒熟装盘' }] } };
  const checks = ['ingredients:0', 'ingredients:1', 'steps:0'].map(id => ({ id, verdict: 'needs_review' }));
  const items = reviewItems(data, { ai_review: { item_checks: checks },
    item_decisions: { 'ingredients:0': { verdict: 'supported' } } });
  assert.deepEqual(items.map(i => i.original), ['蛋', '番茄 · 一个', '炒']);
  assert.deepEqual(items.filter(i => i.issue).map(i => i.id), ['ingredients:1', 'steps:0']);
});

test('reading notes are visible before prep and stay at the original scale', () => {
  const recipe = { title: '焗饭', uncertain_points: ['合盘后焗6分钟，炉温不详。'],
    ingredients: [{name: '米饭', amount: '200克'}], steps: [{action: '焗饭'}] };
  const render = (reading, multiplier) => renderToStaticMarkup(React.createElement(RecipeContents, {
    recipe: { ...recipe, reading_suggestion: reading }, multiplier,
  }));
  const html = render(true, 2);
  assert.match(html, /<details open=""[^>]*>.*整理稿说明.*对照原片.*未随份量调整.*合盘后焗6分钟.*准备好这些食材.*400克/);
  assert.doesNotMatch(html, /待核对|待确认/);
  assert.equal(html.match(/合盘后焗6分钟/g)?.length, 1);
  const daily = render(true, 1);
  assert.doesNotMatch(daily, /未随份量调整|<details open=""[^>]*><summary>整理稿说明/);
  assert.match(daily, /整理稿说明.*准备好这些食材.*一步一步.*菜品介绍与做法概览/);
  assert.match(render(false, 1), /做之前再确认一下.*合盘后焗6分钟/);
  assert.doesNotMatch(render(false, 1), /整理稿说明/);
});

test('admin keeps unresolved original item numbers separate from the reading, even for repeated ingredients', () => {
  const recipe = { title: '面包', ingredients: [{ name: '面粉', stage: '酵头', amount: '20克' },
    { name: '面粉', stage: '主面团', amount: '100克', note: '分次' }], steps: [{ action: '拌匀' }] };
  const pendingIds = ['ingredients:1', 'steps:0'];
  const render = doc => renderToStaticMarkup(React.createElement(RecipeContents, { recipe: doc, pendingIds }));
  const html = render(recipe);
  assert.equal(html.match(/待核对/g)?.length, 2);
  assert.match(html, /面粉<small>酵头/);
  assert.match(html, /主面团 · 分次/);
  assert.doesNotMatch(render({ ...recipe, reading_suggestion: true }), /待核对/);
  const items = reviewItems({ recipe }, {});
  assert.equal(items[1].original, '主面团 · 面粉 · 100克 · 分次');
});

test('book notes link only the verified excerpt of the right page and step', () => {
  const recipe = { title: '面包', source_url: 'pdf://book#page=11' };
  const frameNotes = [{ text: '见用量表。', items: ['ingredients:0'],
    frames: [{ step: 1, page: 12, sha256: 'current', caption: '面粉100g' }] }];
  const match = { index: 1, page: 12, sha256: 'current', url: '/book' };
  const data = { recipe, frame_notes: frameNotes, step_images: [{ index: 1, url: '/video' }],
    supplemental_images: [{ ...match, index: 0, url: '/step' }, { ...match, page: 11, url: '/page' },
      { ...match, sha256: 'old', url: '/old' }, match] };
  const render = search => renderToStaticMarkup(React.createElement(ReadingSources, { data, search }));
  assert.match(render('12'), /PDF 第 12 页 · 原稿第 2 步 · 面粉100g/);
  assert.match(render('面粉'), /href="\/book"/);
  assert.doesNotMatch(render('11'), /面粉/);
  data.supplemental_images.pop();
  assert.doesNotMatch(render(''), /<img|href=|原片/);
  const scaled = renderToStaticMarkup(React.createElement(RecipeContents, { recipe, frameNotes, multiplier: 2 }));
  assert.match(scaled, /原书份量/);
  assert.doesNotMatch(scaled, /原片/);
  const gap = renderToStaticMarkup(React.createElement(RecipeContents, { recipe: { ...recipe, reading_suggestion: true } }));
  assert.match(gap, /书页内容待核对/);
  assert.doesNotMatch(gap, /视频|字幕/);
});

test('read-only evidence separates transcript, book pages, verified frames and matching archives', () => {
  const data = { recipe: { source_url: 'https://example.com/video?p=1&t=200#play' },
    reading_recipe: { title: '面包' }, reading_sources: [
      { kind: 'page', text: '100g', page: 17, used_by: ['面粉'], url: '/media/page' },
      { kind: 'archive', text: '炒至金黄', used_by: ['翻炒'], start: 0 },
      { kind: 'frame', text: '生抽一勺', start: 19.5, used_by: ['生抽'], url: '/media/sauce' },
      { kind: 'frame', archived: true, text: '韭黄', start: 22, used_by: ['配菜'], url: '/media/archive' },
      { kind: 'observation', archived: true, text: '锅里已有韭黄', start: 22, used_by: ['配菜'], url: '/media/archive' },
      { kind: 'observation', text: '碗里已有葱花', start: 25, used_by: ['盛汤'], url: '/media/bowl' },
    ] };
  const panel = renderToStaticMarkup(React.createElement(EvidencePanel, { data }));
  for (const label of ['原书第 17 页', '书页摘图', '同源存档字幕', '画面字幕', '原始字幕', '人工核对仍针对原稿']) assert.ok(panel.includes(label));
  assert.match(panel, /p=1&amp;t=0#play/);
  assert.match(panel, /p=1&amp;t=19#play/);
  assert.doesNotMatch(panel, /t=200/);
  const search = renderToStaticMarkup(React.createElement(ReadingSources, { data, search: '面粉' }));
  assert.match(search, /100g/);
  assert.doesNotMatch(search, /生抽|翻炒/);
  const visual = renderToStaticMarkup(React.createElement(ReadingSources, { data, search: '盛汤' }));
  assert.match(visual, /画面观察.*碗里已有葱花/);
  assert.doesNotMatch(visual, /画面字幕|同源存档字幕/);
  const archived = renderToStaticMarkup(React.createElement(ReadingSources, { data, search: '配菜' }));
  assert.match(archived, /同源存档画面字幕.*href="\/media\/archive".*韭黄/);
  assert.match(archived, /同源存档画面观察.*锅里已有韭黄/);
  assert.doesNotMatch(archived, /生抽|炒至金黄/);
  const withText = renderToStaticMarkup(React.createElement(EvidencePanel, { data: { ...data,
    transcript: [{ text: '独立原始字幕' }] }, quotes: [{ text: '用于判定' }] }));
  assert.match(withText, /分类引文/);
  assert.match(withText, /独立原始字幕/);
  assert.doesNotMatch(withText, /生抽一勺/);
});

test("admin keeps transcript quantities unscaled and shows only linked notes for a selected item", async () => {
  const { TranscriptNotes } = await import(await compiledModule("../RecipeContent.tsx"));
  const recipe = { title: "炒蛋", ingredients: [{ name: "鸡蛋", amount: "2个" }] };
  const transcriptNotes = [
    { items: ["ingredients:0"], text: "原片提到2个。", quotes: [{ index: 1, text: "鸡蛋2个" }] },
    { items: ["steps:0"], text: "时长待核对。", quotes: [{ index: 9, start: 3.4, text: "炒匀" }] }
  ];
  const render = doc => renderToStaticMarkup(React.createElement(RecipeContents, { recipe: doc, transcriptNotes, multiplier: 2 }));
  assert.match(render(recipe), /原片份量.*原片提到2个。.*时长待核对。.*4个/);
  assert.doesNotMatch(render({ ...recipe, reading_suggestion: true }), /原片提到|时长待核对/);
  const selected = item => renderToStaticMarkup(React.createElement(TranscriptNotes, {
    item, notes: transcriptNotes, source: "https://www.bilibili.com/video/test"
  }));
  assert.match(selected("steps:0"), /时长待核对.*第9行.*test\?t=3/);
  assert.doesNotMatch(selected("steps:0"), /原片提到/);
  assert.equal(selected("steps:1"), "");
});

const correction = {
  correction: '主面团用面粉 120 克', reason: '画面字卡与后续称量一致。',
  reviewed_at: '2026-12-30T07:04:30Z',
  sources: ['https://example.org/recipe', 'javascript:alert(1)', 'http://example.org/insecure'],
  evidence: [
    { kind: 'transcript', line: 0, text: '倒入面粉', start: 0 },
    { kind: 'caption', line: 10, text: '<b>面粉120克</b>', start: 10.5, sha256: 'current' },
    { kind: 'observation', line: 11, text: '称量面粉', start: 11, sha256: 'stale' },
  ]
};
const verification = {
  correction: '盐 3 克', reason: '书页用量表与原稿一致。',
  reviewed_at: '2026-12-30T07:04:30Z', sources: [],
  evidence: [{ kind: 'page', page: 31, line: 1, text: '食盐3g', sha256: 'excerpt' }]
};
const correctionData = {
  recipe: { title: '面包', source_url: 'https://example.org/video?p=2',
    ingredients: [{name: '面粉', amount: '20克'}, {name: '面粉', stage: '主面团', amount: '100克'}],
    seasonings: [{name: '盐', amount: '3克'}], steps: [{action: '拌入面粉'}] },
  reading_recipe: { title: '面包', ingredients: [{name: '主面团用面粉', amount: '120克'}], steps: [{action: '和面'}] },
  reading_sources: [{sha256: 'current', url: '/frame'}, {sha256: 'stale', url: '//example.org/frame'}],
  step_images: [{index: 1, sha256: 'old', url: '/old'}],
  supplemental_images: [{sha256: 'excerpt', page: 30, url: '/other-page'}, {sha256: 'excerpt', page: 31, url: '/page'}],
};
const correctionReview = {
  ai_valid: true, classification: 'recipe', needs_confirmation: true,
  ai_review: { item_checks: [
    { id: 'ingredients:0', verdict: 'supported', reason: '酵头面粉有记录。' },
    { id: 'ingredients:1', verdict: 'needs_review', reason: '转写未说明主面团面粉用量。' },
    { id: 'seasonings:0', verdict: 'needs_review', reason: '字幕缺失。' },
    { id: 'steps:0', verdict: 'needs_review', reason: '顺序不详。' },
  ] },
  ai_corrections: { 'ingredients:1': correction }, ai_corrected_count: 1,
  ai_verifications: { 'seasonings:0': verification },
};
const reviewRowHtml = row => renderToStaticMarkup(React.createElement(ItemCheck, {
  ...row, data: correctionData, disabled: false, save: async () => {},
}));

test('corrected queue includes partial corrections and keeps cooking and pending judgments separate', () => {
  for (const tab of ['content', 'history']) {
    const query = queueQuery(tab, 'corrected', '面包', 2);
    assert.equal(query.get('review_status'), 'corrected');
    assert.equal(query.get('visibility'), 'all');
  }
  assert.equal(queueQuery('cover', 'corrected', '', 1).has('cover_status'), false);
  const recipe = { title: '面包', id: 'bread', review_status: 'needs_review', ai_corrected_count: 3,
    review_focus: 'questions', review_issues: 1, cooking_review: {edition: 'reading', verdict: 'reference'} };
  const status = item => renderToStaticMarkup(React.createElement(QueueStatus, {item}));
  assert.match(status(recipe), /AI 已纠正 3 项.*待核实 1 项.*整理稿有附注.*整理稿 · 仅供参考/);
  assert.doesNotMatch(status({...recipe, review_status: 'ai_corrected'}), /待核实|已人工确认|AI 已核实/);
  assert.doesNotMatch(status({...recipe, review_status: 'confirmed'}), /AI 已纠正|待核实/);
  const card = renderToStaticMarkup(React.createElement(RecipeCard, {recipe, navigate() {}}));
  assert.match(card, /AI 已纠正 3 项 · 仍有待核实内容/);
  const counts = review_corrected => renderToStaticMarkup(React.createElement(OverviewStats, {
    counts: {review_corrected, review_pending: 9}, navigate() {},
  }));
  assert.match(counts(1), /待核实内容.*<strong>9<\/strong>.*AI 已纠正.*<strong>1<\/strong>.*含部分纠正/);
  assert.match(counts(null), /AI 已纠正.*<strong>—<\/strong>/);
  assert.match(counts(0), /AI 已纠正.*<strong>0<\/strong>/);
  assert.match(reviewStatus(correctionReview, 1, 1), /AI 已纠正 1 项 · AI 已核实 1 项 · 仍有内容待核实/);
  assert.equal(reviewStatus({manual_completed: true}, 1, 1), '已人工确认');
});

test('current review state is separate from the unmodified initial assessment', () => {
  const ai_review = { ...correctionReview.ai_review, classification: 'recipe', confidence: .97,
    reason: '调料有分歧；存在待核对的菜谱条目' };
  const show = (changes, issues) => renderToStaticMarkup(React.createElement(ReviewAssessment, {
    review: { ...correctionReview, ai_review, ...changes }, issues,
  }));
  assert.match(show({ needs_confirmation: false }, 0),
    /当前分类 · 菜谱 · 当前无待核实内容.*<details><summary>原稿初审 · 菜谱 · 97%<\/summary><p>调料有分歧；存在待核对的菜谱条目<\/p>/);
  assert.match(show({}, 2), /待核实 2 项.*<details>/);
  assert.match(show({ classification: 'uncertain' }, 0), /待确认 · 分类或来源依据待核实.*<details open=""/);
  assert.match(show({ manual_completed: true, classification: 'technique' }, 0), /烹饪技巧 · 已人工确认.*<details>/);
  assert.equal(show({ ai_valid: false }, 0), '');
});

test('pending positions come from the current API and point to the original recording', () => {
  const recipe = { ...correctionData.recipe, ingredients: [{name: '面粉', source_time: 0}],
    steps: [{action: '拌入面粉', start_time: 14.85}] };
  const rows = ids => reviewItems({ ...correctionData, recipe, pending_item_ids: ids }, correctionReview);
  assert.equal(rows([]).some(row => row.issue), false);
  assert.equal(reviewItems(correctionData, { ...correctionReview, needs_confirmation: false }).some(row => row.issue), false);
  const pending = rows(['ingredients:0', 'steps:0']).filter(row => row.issue);
  assert.equal(pending.length, 2);
  assert.match(reviewRowHtml(pending[0]), /原稿标注时间.*video\?p=2&amp;t=0.*>0 秒/);
  assert.match(reviewRowHtml(pending[1]), /原稿标注时间.*video\?p=2&amp;t=14.*>14.85 秒/);
  assert.doesNotMatch(reviewRowHtml(rows([])[2]), /原稿标注时间/);
  assert.doesNotMatch(reviewRowHtml({...pending[0], start: -1}), /原稿标注时间/);
});

test('each original row has its own outcome even when the reading merges or moves ingredients', () => {
  const rows = reviewItems(correctionData, correctionReview);
  assert.deepEqual(rows.map(row => row.id), ['ingredients:0', 'ingredients:1', 'seasonings:0', 'steps:0']);
  assert.deepEqual(rows.filter(row => row.issue).map(row => row.id), ['steps:0']);
  assert.deepEqual(rows.filter(row => row.correction).map(row => row.id), ['ingredients:1']);
  assert.equal(rows[1].verdict, 'needs_review');
  assert.match(reviewRowHtml(rows[0]), />原稿有依据</);
  assert.match(reviewRowHtml(rows[1]), />AI 已纠正<.*主面团用面粉 120 克.*画面字卡.*主面团 · 面粉 · 100克.*转写未说明.*不同意纠正，标记待核实/);
  assert.match(reviewRowHtml(rows[2]), />AI 已核实<.*查看核实依据.*原书摘录.*不同意核实结果/);
  assert.doesNotMatch(reviewRowHtml(rows[2]), /已纠正|人工已核实/);
  assert.match(reviewRowHtml(rows[3]), />待核实</);
  assert.equal(itemFilter('pending', null, 1, 1, 1), 'pending');
  assert.equal(itemFilter('questions', null, 0, 1, 1), 'pending');
  assert.equal(itemFilter('corrected', null, 1, 1, 1), 'corrected');
  assert.equal(itemFilter('corrected', 'all', 1, 1, 1), 'all');
  assert.equal(itemFilter('pending', 'verified', 1, 1, 1), 'verified');
  assert.equal(itemFilter('pending', null, 0, 0, 0), 'all');
});

test('human decisions override both types of AI findings and expired records never become live', () => {
  const rows = reviewItems(correctionData, { ...correctionReview, item_decisions: {
    'ingredients:1': {verdict: 'needs_review', comment: '反对这次纠正'},
    'seasonings:0': {verdict: 'supported', comment: '已查看原书'},
  }});
  assert.deepEqual(rows.filter(row => row.issue).map(row => row.id), ['ingredients:1', 'steps:0']);
  assert.match(reviewRowHtml(rows[1]), />待核实<.*人工意见 · 反对这次纠正/);
  assert.match(reviewRowHtml(rows[2]), />人工已核实<.*已查看原书/);
  assert.doesNotMatch(reviewRowHtml(rows[1]) + reviewRowHtml(rows[2]), /AI 已纠正|AI 已核实/);
  for (const review of [{...correctionReview, ai_valid: false}, {...correctionReview, manual_completed: true},
    {ai_valid: true, record: correctionReview, ai_review: correctionReview}]) {
    assert.equal(reviewItems(correctionData, review).some(row => row.correction || row.verification), false);
  }
});

test('correction evidence shows original zero-based lines and fractional seconds, with digest and PDF page checks', () => {
  const show = (correction, data = correctionData) => renderToStaticMarkup(React.createElement(CorrectionDetails, {correction, data}));
  const html = show(correction);
  assert.match(html, /原始字幕 · 第0行.*p=2&amp;t=0.*倒入面粉.*画面字幕 · 第10行.*p=2&amp;t=10.*10\.5 秒/);
  assert.match(html, /&lt;b&gt;面粉120克&lt;\/b&gt;.*src="\/frame".*画面观察/);
  assert.match(html, /href="https:\/\/example.org\/recipe".*AI 纠正时间.*2026-12-30/);
  assert.doesNotMatch(html, /javascript:|insecure|<b>|\/old|example.org\/frame/);
  assert.match(show(verification), /PDF 第 31 页.*食盐3g.*src="\/page"/);
  assert.doesNotMatch(show(verification), /\/other-page|秒/);
  assert.doesNotMatch(show(correction, { ...correctionData, reading_sources: [] }), /<img/);
  assert.match(show({...correction, evidence: [{kind: 'transcript', archive: true, text: '档案', line: 6}]}), /同源存档.*第6行.*档案/);
  const playback = show({...correction, evidence: [
    {kind: 'playback', line: 12, text: '油温5成热之后加入拍散的大蒜爆香', start: 34, sha256: 'current'}
  ]});
  assert.match(playback, /原片回看字幕 · 第12行.*p=2&amp;t=34.*油温5成热/);
  assert.doesNotMatch(playback, /<img/);
});

test('author excerpts use a separate label and only link to matching safe sources', () => {
  const author = { uploader: '原作者', bvid: 'BV1abcdefghJ', url: 'https://www.youtube.com/watch?v=abcdefghijk',
    quote: '材料<鸡蛋>两个', description_sha256: 'a'.repeat(64) };
  const show = (source, sources) => renderToStaticMarkup(React.createElement(CorrectionDetails,
    { verified: true, correction: {...verification, author: source, sources} }));
  const html = show(author, [author.url]);
  assert.match(html, /查看核实依据（2）.*同版作者说明 · 原作者 · 原片 BV1abcdefghJ.*材料&lt;鸡蛋&gt;两个.*查看同版原文/);
  assert.equal(html.split(author.url).length, 2);
  assert.doesNotMatch(show(author, []), /同版作者说明|查看同版原文/);
  assert.doesNotMatch(show({...author, url: 'javascript:bad'}, ['javascript:bad']), /javascript:|查看同版原文/);
  assert.doesNotMatch(show({...author, quote: {}}, [author.url]), /同版作者说明/);
});

test('history preserves before-change evidence without reusing current images or broken old fields', () => {
  const entries = [
    {history_id: 'one', event: 'manual_item', archived_at: '2026-12-31', review: correctionReview},
    {history_id: 'two', event: 'ai_corrections', archived_at: '2026-12-30', review: {
      ai_corrections: { 'ingredients:0': {...correction, evidence: [null]} },
    }},
    {history_id: 'three', event: 'ai_verifications', archived_at: '2026-12-29', review: {}},
  ];
  const html = renderToStaticMarkup(React.createElement(ReviewHistory, {entries}));
  assert.match(html, /人工逐项核对前.*1 条 AI 纠正记录.*1 条 AI 核实记录.*原稿食材 2 · AI 已纠正.*120 克/);
  assert.match(html, /原稿调料 1 · AI 已核实.*书页用量表.*查看完整快照/);
  assert.match(html, /AI 纠正前.*AI 核实前/s);
  assert.doesNotMatch(html, /<img|原稿食材 1 · AI 已纠正/);
});

test('original details do not scale incorrect quantities or project evidence onto a reordered reading', () => {
  const show = recipe => renderToStaticMarkup(React.createElement(RecipeContents, {
    recipe, multiplier: 2, review: correctionReview, pendingIds: ['ingredients:1', 'seasonings:0', 'steps:0'],
  }));
  const html = show(correctionData.recipe);
  assert.match(html, /40克.*AI 已纠正（按原份量）.*120 克.*原稿 · 主面团 · 面粉 · 100克/);
  assert.doesNotMatch(html, /200克/);
  assert.equal(html.match(/待核对/g)?.length, 1);
  const reading = show({...correctionData.reading_recipe, reading_suggestion: true});
  assert.match(reading, /240克/);
  assert.doesNotMatch(reading, /AI 已纠正|待核对|100克/);
});

test('an incorrect duration stays in the original step, away from cooking instructions', () => {
  const recipe = { title: '烙饼', steps: [{ action: '烙熟', duration: '15分钟', heat: '大火' }] };
  const review = { ai_valid: true, ai_corrections: { 'steps:0': { ...correction, correction: '烙至两面金黄' } } };
  const html = renderToStaticMarkup(React.createElement(RecipeContents, { recipe, review }));
  assert.match(html, /AI 已纠正.*烙至两面金黄.*<details[^>]*><summary>查看原稿步骤<\/summary><p>烙熟 · 大火 · 15分钟<\/p><\/details>/);
  assert.doesNotMatch(html, /class="adm-badge">大火/);
});

test("kitchen cards distinguish personal ratings, meal wishes, and base review warnings", () => {
  const recipe = { title: "蒸蛋", id: "demo", preference: { rating: 5, wanted: true, version: 1 },
    kitchen_edition: 1, cooking_review: { verdict: "ready" } };
  const card = item => renderToStaticMarkup(React.createElement(RecipeCard, { recipe: item, navigate() {} }));
  const html = card(recipe);
  assert.match(html, /aria-label="蒸蛋 5 星" aria-pressed="true"/);
  assert.match(html, /aria-label="蒸蛋 想做" aria-pressed="true"/);
  assert.match(html, /家用版.*底稿可照做/);
  const stale = card({ ...recipe, kitchen_conflicts: ["steps"] });
  assert.match(stale, /底稿已更新/);
  assert.doesNotMatch(stale, /可照做/);
  assert.doesNotMatch(card({ ...recipe, hidden: true }), /蒸蛋 想做|蒸蛋 5 星|可照做/);
});

test("library links retain independent kitchen criteria and unresolved tasks exclude later successes", () => {
  const query = libraryQuery("?rating=4%2B&sort=rating&wanted=true&changes=conflict&review_status=cook_ready");
  assert.deepEqual([...query].slice(0, 5), [
    ["rating","4+"], ["wanted","true"], ["review_status","cook_ready"], ["sort","rating"], ["changes","conflict"],
  ]);
  const task = { failed: 1, pending: 1, status: "paused", superseded: true };
  assert.equal(matchesTaskFilter(task, "attention"), false);
  assert.equal(matchesTaskFilter(task, "pending"), false);
  assert.equal(matchesTaskFilter(task, "superseded"), true);
  assert.equal(matchesTaskFilter({ ...task, superseded: false }, "attention"), true);
});

const { default: CreatorGuide, matchingVideos } = await import(await compiledModule("CreatorGuide.tsx"));
const guideVideos = [
  { title: "虾仁炒饭", url: "https://www.douyin.com/video/789", episode: null, chapter: { start: 0, duration: 156 } },
  { title: "煎鱼", url: "https://www.douyin.com/video/456", episode: 2, chapter: { start: 62, duration: 223 } },
  { title: "煲仔饭与蒸鱼", url: "https://www.douyin.com/video/123", episode: 1 },
];
const guide = { profile_url: "https://www.douyin.com/user/MS4cook",
  collection: { name: "周末家宴", url: "https://www.douyin.com/collection/123/1", total: 2 }, videos: guideVideos };

test("Douyin selection keeps episode order separate from latest uploads and matches individual dishes", () => {
  const find = (query, group, missing) => matchingVideos(guide, query, group, missing).map(v => v.episode);
  assert.deepEqual(find("", "series"), [1, 2]);
  assert.deepEqual(find("", "all"), [null, 2, 1]);
  assert.deepEqual(find("煲仔饭 蒸鱼", "all"), [1]);
  assert.deepEqual(find("第 2 集", "all"), [2]);
  assert.deepEqual(find("1", "all"), [1]);
  assert.deepEqual(find("鱼", "extra"), []);
  assert.deepEqual(find("炒饭", "extra"), [null]);
  assert.deepEqual(find("鱼", "missing", new Set([guideVideos[1].url])), [2]);
  assert.deepEqual(find("", "missing", new Set()), []);
});

test("Douyin picker has full video links and separate chapter cues without auto-submitting any links", () => {
  const render = data => renderToStaticMarkup(React.createElement(CreatorGuide, {
    guide: data, name: "厨房", additions: [guideVideos[1].url], checking: false, busy: false,
    load: () => assert.fail("automatic submission"), check() {}, close() {},
  }));
  const html = render(guide);
  assert.match(html, /合集 2/);
  assert.match(html, /主页补充 1/);
  const text = html.replace(/<[^>]+>/g, "");
  assert.match(text, /从 00:00 看起 · 全长 02:36/);
  assert.match(text, /从 01:02 看起 · 全长 03:43/);
  assert.match(html, /待整理 1/);
  assert.ok(html.includes('href="/?owner=1&amp;view=menu&amp;q=' + encodeURIComponent('厨房') + '"'));
  assert.match(html, /看已上架菜谱/);
  assert.match(html, /href="https:\/\/www.douyin.com\/video\/123"/);
  assert.match(html, /disabled="">载入已选 0 条/);
  assert.equal(html.match(/type="checkbox"/g).length, 3);
  const old = render({ videos: [{ title: "汤", url: "javascript:alert(1)" }], profile_url: guide.profile_url });
  assert.doesNotMatch(old, /原合集|主页补充|从 00:00|javascript:/);
});
