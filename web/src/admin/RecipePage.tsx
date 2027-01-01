import { useEffect, useState, useRef } from "react";
import { EvidenceText, FrameNotes, originalIssues, readingAmount, ReadingNotes, TranscriptNotes } from "../RecipeContent";
import { api, errorMessage, post, safeUrl } from "./api";
import CookMode from "../CookMode";
import FinalEditor from "../FinalEditor";
import KitchenTimers, { type ShowTimers } from "../KitchenTimers";
import { OwnerPreference } from "../RecipeControls";
import { localDate, newUuid, type Progress } from "../kitchen";
import type { Recipe } from "../sync";
import "../planning.css";
import { CookingAssessment } from "./CookingAssessment";
import { currentEvidence } from "./ReviewCorrections";
import type { AiCorrection, DishInfo, PageProps, RecipeDetail, RecipeDocument, RecipeIngredient, RecipeStep } from "./types";

export function scaledAmount(amount: string | null | undefined, multiplier: number): string {
  if (!amount) return "未注明";
  if (multiplier === 1) return amount;
  const match = amount.match(/^\s*(\d+(?:\.\d+)?)(\s*(?:g|kg|ml|l|克|千克|毫升|升|斤|两|个|只|枚|根|片|颗|勺|小勺|大勺|茶勺|瓣|汤匙|茶匙|杯))\s*$/i);
  if (!match) return amount;
  return `${Math.round(Number(match[1]) * multiplier * 100) / 100}${match[2]}`;
}

function displayIngredient(item: RecipeIngredient | string): RecipeIngredient {
  return typeof item === "string" ? { name: item } : item;
}

function CorrectionNote({ correction, multiplier }: { correction: AiCorrection; multiplier: number }) {
  return <span className="adm-correction-note">
    <strong>AI 已纠正{multiplier !== 1 && "（按原份量）"} · </strong><EvidenceText text={correction.correction}/>
  </span>;
}

function CorrectedStep({ step, correction, multiplier }: { step: RecipeStep; correction: AiCorrection; multiplier: number }) {
  return <>
    <CorrectionNote correction={correction} multiplier={multiplier}/>
    <details className="adm-muted">
      <summary>查看原稿步骤</summary>
      <p>{[step.action, step.heat, step.duration, step.tips].filter(Boolean).join(" · ")}</p>
    </details>
  </>;
}

function IngredientList({ title, section, items, multiplier, reading, pending, corrections }: {
  corrections: Record<string, AiCorrection>;
  title: string; section: "ingredients" | "seasonings"; items: RecipeIngredient[];
  multiplier: number; reading: boolean; pending: Set<string>;
}) {
  if (!items.length) return null;
  return <div className="adm-ingredient-group"><h3>{title}</h3><ul>{items.map(displayIngredient).map((item, index) => {
    const correction = corrections[`${section}:${index}`];
    if (correction) return <li key={index}><label><input type="checkbox"/><span>
      <CorrectionNote correction={correction} multiplier={multiplier}/>
      <small>原稿 · {[item.stage, item.name, item.amount, item.note].filter(Boolean).join(" · ")}</small>
    </span></label></li>;
    const amount = reading && item.amount ? readingAmount(item.amount) : item.amount;
    return <li key={index}><label><input type="checkbox"/><span>{item.name}
      {pending.has(`${section}:${index}`) && <> <span className="adm-badge warning">待核对</span></>}
      {(item.stage || item.note) && <small>{[item.stage, item.note].filter(Boolean).join(" · ")}</small>}
    </span></label>
      <b title={amount !== item.amount ? item.amount || undefined : undefined}>{scaledAmount(amount, multiplier)}</b></li>;
  })}</ul></div>;
}

function StepImages({ recipe, images, index }: { recipe: RecipeDocument; images: NonNullable<RecipeDetail["supplemental_images"]>; index: number }) {
  return <>
      {images.filter(image => image.index === index).map(image => {
        const earlier = image.sha256 && images.find(item => item.index < index && item.sha256 === image.sha256);
        const picture = <img className="adm-step-image" src={image.url} alt={`${recipe.title} · ${recipe.steps?.[index]?.title || `第 ${index + 1} 步`}`} loading="lazy"/>;
        return <div key={image.url}>
          {earlier ? <details className="adm-muted"><summary>与第 {earlier.index + 1} 步共用配图</summary>{picture}</details> : picture}
          {image.page && <small>原书摘图 · PDF 第 {image.page} 页</small>}
        </div>;
      })}
  </>;
}

export function RecipeContents({ recipe, info: introduction, images = [], multiplier = 1, frameNotes, transcriptNotes, pendingIds, review }: {
  review?: RecipeDetail["review"];
  recipe: RecipeDocument; info?: DishInfo | null; images?: RecipeDetail["supplemental_images"];
  multiplier?: number; frameNotes?: RecipeDetail["frame_notes"]; pendingIds?: string[];
  transcriptNotes?: RecipeDetail["transcript_notes"];
}) {
  const corrections = recipe.reading_suggestion ? {} : currentEvidence(review, "ai_corrections");
  const verifications = recipe.reading_suggestion ? {} : currentEvidence(review, "ai_verifications");
  const issues = originalIssues(recipe, pendingIds?.filter(id => !corrections[id] && !verifications[id]));
  const info = !recipe.kitchen_edition && Boolean(recipe.reading_suggestion) === Boolean(introduction?.based_on_reading || introduction?.checked_for_reading) ? introduction : null;
  if (recipe.reading_suggestion && !recipe.steps?.length) return <section className="adm-panel">
    {recipe.source_url?.startsWith("pdf:")
      ? <><h2>书页内容待核对</h2><p>现有书页不足以整理出完整做法，已保留原稿供对照。</p></>
      : <><h2>视频内容待核对</h2><p>字幕不足以整理出完整做法，已保留原稿供对照。</p></>}
    {recipe.uncertain_points?.map((point, index) => <p key={index}><EvidenceText text={point}/></p>)}
  </section>;
  const description = info?.summary || (recipe.ingredients?.length ? `主要用料：${recipe.ingredients.map(item => displayIngredient(item).name).join("、")}。` : "暂未补充介绍，可以先查看下方用料与做法。");
  return <>
    {!recipe.reading_suggestion && <FrameNotes notes={frameNotes} className="adm-panel adm-notice" scaled={multiplier !== 1}/>}
    {!recipe.reading_suggestion && <TranscriptNotes notes={transcriptNotes} source={recipe.source_url} className="adm-panel adm-notice" scaled={multiplier !== 1}/>}
    {issues.all && <p className="adm-notice">原稿的用料和步骤均待核对，请以{recipe.source_url?.startsWith("pdf:") ? "原书" : "原视频"}为准。</p>}
    {recipe.reading_suggestion && <ReadingNotes collapsed={multiplier === 1} className="adm-panel adm-notice" points={recipe.uncertain_points}
      book={recipe.source_url?.startsWith("pdf:")} scaled={multiplier !== 1}/>}
    <section className="adm-panel"><div className="adm-section-head"><h2>准备好这些食材</h2>{recipe.servings && <span className="adm-badge">原份量 · {recipe.servings}</span>}</div><div className="adm-ingredient-columns"><IngredientList title="主要食材" section="ingredients" corrections={corrections} pending={issues.items} items={recipe.ingredients || []} multiplier={multiplier} reading={!!recipe.reading_suggestion}/><IngredientList title="调味配料" section="seasonings" corrections={corrections} pending={issues.items} items={recipe.seasonings || []} multiplier={multiplier} reading={!!recipe.reading_suggestion}/></div>{!recipe.ingredients?.length && !recipe.seasonings?.length && <p className="adm-muted">这道菜暂时没有用料清单。</p>}{multiplier !== 1 && <p className="adm-notice">显示 {multiplier} 倍用量，仅换算明确数字和单位；范围、分数与不明确用量保留原文。请结合实际食材调整。</p>}{Boolean(recipe.tools?.length) && <p className="adm-tools-note"><strong>用到的工具</strong> {recipe.tools!.join("、")}</p>}{Boolean(recipe.prep_items?.length) && <div className="adm-prep"><h3>动手之前</h3><ul>{recipe.prep_items!.map((item, index) => <li key={index}>{item}</li>)}</ul></div>}</section>
    <section className="adm-panel"><div className="adm-section-head"><h2>一步一步，做出好味道</h2><span className="adm-muted">{recipe.steps?.length || 0} 个步骤</span></div>{recipe.steps?.length ? <ol className="adm-recipe-steps">{recipe.steps.map((step, index) => <li key={index}><span className="adm-step-number">{String(index + 1).padStart(2, "0")}</span><div><h3>{step.title || `第 ${index + 1} 步`} {issues.items.has(`steps:${index}`) && <span className="adm-badge warning">待核对</span>}</h3>
      {corrections[`steps:${index}`]
        ? <CorrectedStep step={step} correction={corrections[`steps:${index}`]} multiplier={multiplier}/>
        : <><p>{step.action}</p>{(step.heat || step.duration) && <div className="adm-actions"><span className="adm-badge">{[step.heat, step.duration].filter(Boolean).join(" · ")}</span></div>}{step.tips && <p className="adm-step-tip">小提示：{step.tips}</p>}</>}
      {!recipe.kitchen_edition && Boolean(recipe.reading_suggestion) && step.evidence && <details className="adm-muted"><summary>{recipe.source_url?.startsWith("pdf:") ? "核对书页" : "核对字幕"}{step.start_time != null && ` · ${Math.floor(step.start_time / 60)}:${String(Math.floor(step.start_time % 60)).padStart(2, "0")}`}</summary><p><EvidenceText text={step.evidence}/></p></details>}
      <StepImages recipe={recipe} images={images} index={index}/>
    </div></li>)}</ol> : <p className="adm-muted">这道菜暂时没有详细步骤。</p>}</section>
    {Boolean(recipe.summary_tips?.length) && <section className="adm-panel adm-tips"><h2>厨房小贴士</h2><ul>{recipe.summary_tips!.map((tip, index) => <li key={index}>{tip}</li>)}</ul></section>}
    {!recipe.reading_suggestion && Boolean(recipe.uncertain_points?.length) && <section className="adm-panel"><h2>做之前再确认一下</h2><ul>{recipe.uncertain_points!.map((point, index) => <li key={index}>{point}</li>)}</ul></section>}
    <details className="adm-panel adm-evidence-fold adm-introduction">
      <summary>菜品介绍与做法概览</summary>
      <p>{description}</p>
      {info?.method && <div className="adm-method"><strong>做法概览</strong><p>{info.method}</p></div>}
      {info?.summary && <small className="adm-muted">{info.checked_for_reading ? "AI 已对照当前整理稿核对这份介绍。" :
        info.source_note || "AI 根据本菜谱整理，用量与详细步骤以原菜谱为准。"}</small>}
    </details>
    {(info?.background || info?.origin || info?.sources?.length || info?.warnings?.length || info?.search_status === "failed" || info?.search_status === "no_results") && <section className="adm-panel"><details className="adm-background"><summary>菜品背景与起源参考</summary><p className="adm-notice">外部资料可能对应同名菜或其他做法，尚未核实与这份菜谱的对应关系。</p>{info?.background && <p>{info.background}</p>}{info?.origin && <p>{info.origin}</p>}{info?.search_status === "failed" && <p className="adm-muted">本次背景检索未完成，已有菜谱内容仍可查看。</p>}{info?.search_status === "no_results" && <p className="adm-muted">暂未找到可供参考的背景资料。</p>}{info?.sources?.map((source, index) => <div className="adm-source-reference" key={index}>{safeUrl(source.url) ? <a href={safeUrl(source.url)} target="_blank" rel="noreferrer">{source.title || "参考来源"} ↗</a> : <strong>{source.title || "参考信息"}</strong>}<small>{source.match_status === "possible_match" ? "可能相关 · 尚待核实" : "匹配关系未确认，不作为本菜谱事实"}</small>{source.excerpt && <p>{source.excerpt}</p>}</div>)}{info?.warnings?.map((warning, index) => <p className="adm-muted" key={index}>{warning}</p>)}</details></section>}
  </>;
}

export function cookingDocument(id: string, doc: RecipeDocument): Recipe {
  const materials = (items: RecipeIngredient[] = []) => items.map(displayIngredient).map(item => ({
    name: item.name, amount: item.amount || "", stage: item.stage, note: item.note || "",
  }));
  return { id, title: doc.title, source_url: doc.source_url, ingredients: materials(doc.ingredients),
    seasonings: materials(doc.seasonings), prep_items: doc.prep_items, uncertain_points: doc.uncertain_points,
    steps: doc.steps?.map(({ title, action, heat, duration, tips, start_time }) => ({
      title, action, heat: heat || "", duration: duration || "", tips: tips || "", start_time,
    })) };
}

function PracticePanel({ detail, seed, saved, edit }: {
  detail: RecipeDetail; seed?: string; saved: () => void; edit: (note: string) => void;
}) {
  const [note, setNote] = useState(seed || "");
  const [open, setOpen] = useState(seed !== undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const form = useRef<HTMLFormElement>(null);
  useEffect(() => {
    if (open) form.current?.scrollIntoView({ block: "center" });
  }, [open]);
  async function submit(data: FormData) {
    if (!note.trim() || busy) return;
    setBusy(true); setError("");
    try {
      await post("/recipes/" + encodeURIComponent(detail.id) + "/practice", {
        cooked_on: data.get("date"), rating: Number(data.get("rating")) || null, notes: note.trim(),
      });
      saved();
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setBusy(false); }
  }
  return <section className="adm-panel adm-practice-entry">
    <div className="adm-section-head"><h2>下厨心得</h2>
      <button className="adm-text-button" onClick={() => setOpen(v => !v)}>{open ? "收起" : "＋ 记一下"}</button></div>
    {open && <form ref={form} onSubmit={e => { e.preventDefault(); void submit(new FormData(e.currentTarget)); }}>
      <label className="adm-field">下厨日期<input name="date" type="date" defaultValue={localDate()} required/></label>
      <label className="adm-field">这次效果<select name="rating" defaultValue="">
        <option value="">先不打分</option>{[5,4,3,2,1].map(n => <option key={n} value={n}>{n} 星</option>)}
      </select></label>
      <label className="adm-field">心得<textarea required maxLength={5000} placeholder="实际放了多少？下次想怎么改？"
        value={note} onChange={e => setNote(e.target.value)}/></label>
      <small>心得与这次效果会分享给家人，不影响个人喜爱星级。</small>
      {error && <p className="adm-error" role="alert">{error}</p>}
      <button className="adm-btn primary" disabled={busy || !note.trim()}>{busy ? "保存中…" : "保存心得"}</button>
    </form>}
    {(detail.practices || []).map(item => <article key={item.id}>
      <small className="adm-muted">{item.cooked_on}{item.rating && " · 这次效果 " + item.rating + " 星"}</small>
      <p>{item.notes}</p>
      {!detail.visibility?.hidden && <button className="adm-text-button" onClick={() => edit(item.notes)}>调整最终版用量 →</button>}
    </article>)}
    {!detail.practices?.length && !open && <small className="adm-muted">记录用量和口味，下次做菜时就能看到。</small>}
  </section>;
}

type View = "final" | "reading" | "original";

export default function RecipePage({ navigate }: PageProps) {
  const id = decodeURIComponent(window.location.pathname.split("/")[3] || "");
  const path = encodeURIComponent(id);
  const [detail, setDetail] = useState<RecipeDetail | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [revision, refresh] = useState(0);
  const [multiplier, setMultiplier] = useState(1);
  const [cooking, setCooking] = useState(false);
  const [version, setVersion] = useState<View>();
  const [editing, setEditing] = useState<string>();
  const [practice, setPractice] = useState<{ seed: string; at: number }>();
  const [progress, setProgress] = useState<Progress>();
  const showTimers = useRef<ShowTimers>(() => {});
  const progressKey = "admin-cook:" + id;
  useEffect(() => {
    const controller = new AbortController();
    setDetail(null); setError(""); setVersion(undefined); setCooking(false); setMultiplier(1);
    setEditing(undefined); setPractice(undefined);
    try { setProgress(JSON.parse(sessionStorage.getItem(progressKey) || "null") || undefined); }
    catch { setProgress(undefined); }
    api<RecipeDetail>("/recipes/" + path, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setDetail(result); })
      .catch(error => { if (!controller.signal.aborted) setError(errorMessage(error)); });
    return () => controller.abort();
  }, [path, revision, progressKey]);
  if (error) return <div className="adm-empty" role="alert"><h2>这道菜暂时无法打开</h2><p>{error}</p>
    <div className="adm-actions"><button className="adm-btn" onClick={() => navigate("/library")}>回到菜谱库</button>
      <button className="adm-btn primary" onClick={() => refresh(value => value + 1)}>重试</button></div></div>;
  if (!detail || detail.id !== id) return <div className="adm-loading" role="status"><span className="adm-spinner"/>正在准备菜谱…</div>;
  const preferred = detail.final_recipe ? "final" : detail.reading_recipe ? "reading" : "original";
  const view = version || preferred;
  const original = view === "original", final = view === "final" && detail.final_recipe;
  const recipe = final || (view === "reading" && detail.reading_recipe) || detail.recipe;
  const reading = !!recipe.reading_suggestion;
  const corrections = currentEvidence(detail.review, "ai_corrections");
  const correctedCount = Object.keys(corrections).length;
  const verifiedCount = Object.keys(currentEvidence(detail.review, "ai_verifications")).length;
  const remap = !original && detail.reading_recipe;
  const originalImages = remap ? (remap.steps || []).flatMap((item, index) => {
    const image = detail.step_images?.find(candidate => candidate.index === item.original_step_index);
    return image ? [{ ...image, index }] : [];
  }) : detail.step_images;
  const conflicts = final && final.kitchen_conflicts?.length;
  const sourceSteps = (detail.reading_recipe || detail.recipe).steps || [];
  const detached = final && (final.kitchen_conflicts?.includes("steps") || sourceSteps.length !== final.steps?.length
    || sourceSteps.some((step, i) => (step.title || "").trim() !== (final.steps?.[i].title || "").trim()));
  const images = detached ? [] :
    [...(originalImages || []), ...(original ? [] : detail.supplemental_images || [])];
  const sourceUrl = safeUrl(recipe.source_url);
  const hidden = !!detail.visibility?.hidden;
  const review = () => navigate("/review?scope=all&id=" + path);
  const task = (kind: string) => navigate("/tasks?create=" + kind + "&recipe_ids=" + path);
  const assessment = detail.cooking_review;
  const reference = assessment?.verdict === "reference";
  const warning = conflicts ? "底稿有变动，已保留你的修改，请核对。" : reference ?
    assessment.reason ? "底稿提示　" + assessment.reason : "底稿仅供参考，请核对用量和做法。" : detail.review?.needs_confirmation ? "原稿仍有待核实内容，开做前请查看整理说明。" : "";
  const returnToLibrary = () => {
    let target = "/library";
    try { const previous = sessionStorage.getItem("admin-library-location"); if (previous && /^\/library(?:\?|$)/.test(previous)) target = previous; } catch { /* Default library */ }
    navigate(target);
  };
  const saved = (text: string) => { setMessage(text); refresh(v => v + 1); };
  const versions: [View, string][] = [["final", "家用版"], ["reading", "AI 整理稿"], ["original", "原始生成稿"]];
  return <div className="adm-page adm-recipe-detail">
    <div className="adm-detail-topline">
      <button className="adm-text-button" onClick={returnToLibrary}>← 返回菜谱库</button>
      <div className="adm-actions">
        <KitchenTimers deviceId="admin" newId={newUuid} register={showTimers}/>
        {!hidden && <button className="adm-btn" onClick={() => setEditing("")}>修改最终版</button>}
        {view === preferred && <button className="adm-btn primary" disabled={!recipe.steps?.length || hidden}
          onClick={() => setCooking(true)}>{progress ? "继续烹饪" : "开始烹饪"}</button>}
      </div>
    </div>
    {message && <div className="adm-notice" role="status">{message}</div>}
    <section className={"adm-detail-hero" + (detail.cover_url ? "" : " adm-without-cover")}>
      <div className="adm-detail-hero-copy">
        <span className="adm-eyebrow">{[recipe.category, recipe.cuisine && recipe.cuisine !== "未分类" && recipe.cuisine].filter(Boolean).join(" · ")}</span>
        <h1>{recipe.title}</h1>
        <p className="adm-muted">{recipe.creator_name || recipe.uploader || "我的厨房收藏"}{sourceUrl && <>　<a className="adm-text-button" href={sourceUrl} target="_blank" rel="noreferrer">查看原视频 ↗</a></>}</p>
        <div className="adm-actions">
          {recipe.total_time && <span className="adm-badge">◷ {recipe.total_time}</span>}
          {recipe.servings && <span className="adm-badge">{recipe.servings}</span>}
          {recipe.difficulty && <span className="adm-badge">{recipe.difficulty}</span>}
          {hidden && <span className="adm-badge warning">已隐藏</span>}
          {view === preferred && !conflicts && assessment && <span className={"adm-badge " + (reference ? "warning" : "success")}>
            {final ? "底稿" : ""}{reference ? "仅供参考" : "可照做"}</span>}
          {conflicts ? <span className="adm-badge warning">底稿有更新</span> : null}
          {final && <span className="adm-badge">我的修改 · 第 {final.kitchen_edition} 版</span>}
        </div>
        {!hidden && <OwnerPreference large id={id} title={recipe.title} initial={detail.preference}/>}
        {Boolean(recipe.tags?.length) && <div className="adm-tags">{recipe.tags?.map(tag => <span key={tag}>#{tag}</span>)}</div>}
      </div>
      {detail.cover_url && <img className="adm-detail-cover" src={detail.cover_url} alt={recipe.title + "成品图"}/>}
    </section>
    {view !== preferred && <div className="adm-notice">正在对照{view === "original" ? "原始生成稿" : "AI 整理稿"}。修改和烹饪以{detail.final_recipe ? "家用版" : "整理稿"}为准。{" "}
      <button className="adm-text-button" onClick={() => { setVersion(undefined); setMultiplier(1); }}>返回最终版 →</button>
    </div>}
    {warning && view === preferred && <div className="adm-notice">{warning} <button className="adm-text-button" onClick={review}>核对来源 →</button></div>}
    <div className="adm-detail-layout">
      <div className="adm-detail-main">
        <RecipeContents key={view} recipe={recipe} info={original ? detail.original_dish_info : detail.dish_info}
          images={images} multiplier={multiplier} frameNotes={final ? [] : detail.frame_notes} transcriptNotes={final ? [] : detail.transcript_notes}
          pendingIds={final ? [] : detail.pending_item_ids} review={final ? undefined : detail.review}/>
      </div>
      <aside className="adm-detail-aside">
        <section className="adm-panel"><h2>这次做多少</h2>
          <label className="adm-field">用量倍率<select value={multiplier} onChange={event => setMultiplier(Number(event.target.value))}>
            {[0.5,1,1.5,2,3,4].map(value => <option key={value} value={value}>{value} 倍{value === 1 && " · 原菜谱"}</option>)}
          </select></label>
        </section>
        <PracticePanel key={practice?.at} detail={detail} seed={practice?.seed} saved={() => saved("心得已保存")} edit={setEditing}/>
        <details className="adm-panel adm-evidence-fold">
          <summary>版本对照与来源记录{correctedCount > 0 && " · AI 已纠正 " + correctedCount + " 项"}{verifiedCount > 0 && " · AI 已核实 " + verifiedCount + " 项"}{detail.review?.needs_confirmation && " · 仍有待核实内容"}</summary>
          {(detail.reading_recipe || detail.final_recipe) && <div className="adm-actions" aria-label="切换菜谱版本">
            {versions.map(([key, name]) => (key === "original" || (key === "final" ? detail.final_recipe : detail.reading_recipe)) &&
              <button key={key} className="adm-btn small" aria-pressed={view === key} onClick={() => { setVersion(key); setMultiplier(1); }}>{name}</button>)}
          </div>}
          <CookingAssessment assessment={assessment} reading={reading}/>
          <div className="adm-actions">
            <button className="adm-text-button" onClick={review}>核对原稿、纠正内容和依据 →</button>
            <button className="adm-text-button" onClick={() => navigate("/recipes/" + path + "/edit")}>编辑原稿</button>
            {sourceUrl && <button className="adm-text-button" onClick={() => navigate("/settings?link_only=" + encodeURIComponent(sourceUrl))}>将此视频标记为仅保留链接</button>}
          </div>
          {detail.quality && <details><summary>原稿质量 {detail.quality.score} 分 · {detail.quality.summary}</summary>
            <ul>{detail.quality.issues.map((issue,i) => <li key={i}>{issue.message}</li>)}</ul></details>}
        </details>
        <details className="adm-panel adm-evidence-fold"><summary>更多整理工具</summary>
          <div className="adm-detail-tools">
            <button onClick={() => navigate("/tasks?create=review&mode=final&recipe_ids=" + path)}>AI 整理做法并检查 <span>↗</span></button>
            <button onClick={() => navigate("/review?id=" + path + "&tab=cover")}>确认或手工选择封面 <span>→</span></button>
            <button onClick={() => task("frames")}>AI 挑选成品特写 <span>↗</span></button>
            <button onClick={() => navigate("/tasks?create=frames&mode=generate&recipe_ids=" + path)}>AI 生成示意封面 <span>↗</span></button>
            <button onClick={() => task("dish-info")}>AI 补充菜品介绍 <span>↗</span></button>
            <button onClick={() => navigate("/recipes/" + path + "/tools")}>AI 优化、二次分析与步骤图片 <span>→</span></button>
          </div>
          {detail.frame_candidate?.status === "ok" && <p className="adm-notice">已有 AI 候选特写，可到封面审核查看与裁剪。</p>}
        </details>
      </aside>
    </div>
    {editing !== undefined && <FinalEditor id={id} seed={editing} close={() => setEditing(undefined)}
      saved={() => { setEditing(undefined); saved("最终版已保存，已同步到菜单。"); }}/>}
    {cooking && !!recipe.steps?.length && <CookMode recipe={cookingDocument(id, recipe)} initial={progress} multiplier={multiplier}
      timers={preset => showTimers.current(preset)} warning={warning}
      image={index => <StepImages recipe={recipe} images={images} index={index}/>}
      remember={next => {
        setProgress(next);
        try { if (next) sessionStorage.setItem(progressKey, JSON.stringify(next)); else sessionStorage.removeItem(progressKey); }
        catch { /* In-memory progress still works. */ }
      }} log={detail.practices?.[0]?.notes} close={() => setCooking(false)}
      finish={seed => { setCooking(false); setPractice({ seed, at: Date.now() }); }}/>}
  </div>;
}
