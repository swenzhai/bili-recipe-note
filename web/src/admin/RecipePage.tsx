import { useEffect, useState } from "react";
import { EvidenceText, FrameNotes, originalIssues, readingAmount, ReadingNotes, TranscriptNotes } from "../RecipeContent";
import { api, errorMessage, safeUrl } from "./api";
import { CookingAssessment } from "./CookingAssessment";
import { currentEvidence } from "./ReviewCorrections";
import type { AiCorrection, DishInfo, PageProps, RecipeDetail, RecipeDocument, RecipeIngredient, RecipeStep } from "./types";

export function scaledAmount(amount: string | null | undefined, multiplier: number): string {
  if (!amount) return "未注明";
  if (multiplier === 1) return amount;
  const match = amount.match(/^\s*(\d+(?:\.\d+)?)(\s*(?:g|kg|ml|l|克|千克|毫升|升|斤|两|个|只|枚|根|片|颗|勺|小勺|大勺|汤匙|茶匙|杯))\s*$/i);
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
  const info = Boolean(recipe.reading_suggestion) === Boolean(introduction?.based_on_reading || introduction?.checked_for_reading) ? introduction : null;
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
    {recipe.reading_suggestion && <ReadingNotes className="adm-panel adm-notice" points={recipe.uncertain_points}
      book={recipe.source_url?.startsWith("pdf:")} scaled={multiplier !== 1}/>}
    <section className="adm-panel adm-introduction"><span className="adm-eyebrow">ABOUT THIS DISH</span><h2>这一道菜</h2><p>{description}</p>{info?.method && <div className="adm-method"><strong>做法概览</strong><p>{info.method}</p></div>}{info?.summary && <small className="adm-muted">{info.checked_for_reading ? "AI 已对照当前整理稿核对这份介绍。" : info.source_note || "AI 根据本菜谱整理，用量与详细步骤以原菜谱为准。"}</small>}</section>
    <section className="adm-panel"><div className="adm-section-head"><h2>准备好这些食材</h2>{recipe.servings && <span className="adm-badge">原份量 · {recipe.servings}</span>}</div><div className="adm-ingredient-columns"><IngredientList title="主要食材" section="ingredients" corrections={corrections} pending={issues.items} items={recipe.ingredients || []} multiplier={multiplier} reading={!!recipe.reading_suggestion}/><IngredientList title="调味配料" section="seasonings" corrections={corrections} pending={issues.items} items={recipe.seasonings || []} multiplier={multiplier} reading={!!recipe.reading_suggestion}/></div>{!recipe.ingredients?.length && !recipe.seasonings?.length && <p className="adm-muted">这道菜暂时没有用料清单。</p>}{multiplier !== 1 && <p className="adm-notice">显示 {multiplier} 倍用量，仅换算明确数字和单位；范围、分数与不明确用量保留原文。请结合实际食材调整。</p>}{Boolean(recipe.tools?.length) && <p className="adm-tools-note"><strong>用到的工具</strong> {recipe.tools!.join("、")}</p>}{Boolean(recipe.prep_items?.length) && <div className="adm-prep"><h3>动手之前</h3><ul>{recipe.prep_items!.map((item, index) => <li key={index}>{item}</li>)}</ul></div>}</section>
    <section className="adm-panel"><div className="adm-section-head"><h2>一步一步，做出好味道</h2><span className="adm-muted">{recipe.steps?.length || 0} 个步骤</span></div>{recipe.steps?.length ? <ol className="adm-recipe-steps">{recipe.steps.map((step, index) => <li key={index}><span className="adm-step-number">{String(index + 1).padStart(2, "0")}</span><div><h3>{step.title || `第 ${index + 1} 步`} {issues.items.has(`steps:${index}`) && <span className="adm-badge warning">待核对</span>}</h3>
      {corrections[`steps:${index}`]
        ? <CorrectedStep step={step} correction={corrections[`steps:${index}`]} multiplier={multiplier}/>
        : <><p>{step.action}</p>{(step.heat || step.duration) && <div className="adm-actions"><span className="adm-badge">{[step.heat, step.duration].filter(Boolean).join(" · ")}</span></div>}{step.tips && <p className="adm-step-tip">小提示：{step.tips}</p>}</>}
      {Boolean(recipe.reading_suggestion) && step.evidence && <details className="adm-muted"><summary>{recipe.source_url?.startsWith("pdf:") ? "核对书页" : "核对字幕"}{step.start_time != null && ` · ${Math.floor(step.start_time / 60)}:${String(Math.floor(step.start_time % 60)).padStart(2, "0")}`}</summary><p><EvidenceText text={step.evidence}/></p></details>}
      <StepImages recipe={recipe} images={images} index={index}/>
    </div></li>)}</ol> : <p className="adm-muted">这道菜暂时没有详细步骤。</p>}</section>
    {Boolean(recipe.summary_tips?.length) && <section className="adm-panel adm-tips"><h2>厨房小贴士</h2><ul>{recipe.summary_tips!.map((tip, index) => <li key={index}>{tip}</li>)}</ul></section>}
    {!recipe.reading_suggestion && Boolean(recipe.uncertain_points?.length) && <section className="adm-panel"><h2>做之前再确认一下</h2><ul>{recipe.uncertain_points!.map((point, index) => <li key={index}>{point}</li>)}</ul></section>}
    {(info?.background || info?.origin || info?.sources?.length || info?.warnings?.length || info?.search_status === "failed" || info?.search_status === "no_results") && <section className="adm-panel"><details className="adm-background"><summary>菜品背景与起源参考</summary><p className="adm-notice">外部资料可能对应同名菜或其他做法，尚未核实与这份菜谱的对应关系。</p>{info?.background && <p>{info.background}</p>}{info?.origin && <p>{info.origin}</p>}{info?.search_status === "failed" && <p className="adm-muted">本次背景检索未完成，已有菜谱内容仍可查看。</p>}{info?.search_status === "no_results" && <p className="adm-muted">暂未找到可供参考的背景资料。</p>}{info?.sources?.map((source, index) => <div className="adm-source-reference" key={index}>{safeUrl(source.url) ? <a href={safeUrl(source.url)} target="_blank" rel="noreferrer">{source.title || "参考来源"} ↗</a> : <strong>{source.title || "参考信息"}</strong>}<small>{source.match_status === "possible_match" ? "可能相关 · 尚待核实" : "匹配关系未确认，不作为本菜谱事实"}</small>{source.excerpt && <p>{source.excerpt}</p>}</div>)}{info?.warnings?.map((warning, index) => <p className="adm-muted" key={index}>{warning}</p>)}</details></section>}
  </>;
}

export default function RecipePage({ navigate }: PageProps) {
  const id = decodeURIComponent(window.location.pathname.split("/")[3] || "");
  const [detail, setDetail] = useState<RecipeDetail | null>(null);
  const [error, setError] = useState("");
  const [revision, refresh] = useState(0);
  const [multiplier, setMultiplier] = useState(1);
  const [cooking, setCooking] = useState(false);
  const [original, setOriginal] = useState(false);
  const [stepIndex, setStepIndex] = useState(0);
  useEffect(() => {
    const controller = new AbortController(); setDetail(null); setError(""); setStepIndex(0);
    setOriginal(false); setCooking(false); setMultiplier(1);
    api<RecipeDetail>(`/recipes/${encodeURIComponent(id)}`, { signal: controller.signal }).then(setDetail).catch(error => { if (!controller.signal.aborted) setError(errorMessage(error)); });
    return () => controller.abort();
  }, [id, revision]);
  if (error) return <div className="adm-empty" role="alert"><h2>这道菜暂时无法打开</h2><p>{error}</p><div className="adm-actions"><button className="adm-btn" onClick={() => navigate("/library")}>回到菜谱库</button><button className="adm-btn primary" onClick={() => refresh(value => value + 1)}>重试</button></div></div>;
  if (!detail) return <div className="adm-loading" role="status"><span className="adm-spinner"/>正在准备菜谱…</div>;
  const reading = !original && detail.reading_recipe;
  const recipe = reading || detail.recipe;
  const corrections = currentEvidence(detail.review, "ai_corrections");
  const correctedCount = Object.keys(corrections).length;
  const verifications = currentEvidence(detail.review, "ai_verifications");
  const verifiedCount = Object.keys(verifications).length;
  const stepCorrection = !reading && corrections[`steps:${stepIndex}`];
  const originalImages = reading ? (recipe.steps || []).flatMap((item, index) => {
    const image = detail.step_images?.find(candidate => candidate.index === item.original_step_index);
    return image ? [{ ...image, index }] : [];
  }) : detail.step_images;
  const images = [...(originalImages || []), ...(original ? [] : detail.supplemental_images || [])];
  const sourceUrl = safeUrl(recipe.source_url);
  const fromBook = recipe.source_url?.startsWith("pdf:");
  const step = recipe.steps?.[stepIndex];
  const task = (kind: string) => navigate(`/tasks?create=${kind}&recipe_ids=${encodeURIComponent(id)}`);
  const returnToLibrary = () => {
    let target = "/library";
    try { const previous = sessionStorage.getItem("admin-library-location"); if (previous && /^\/library(?:\?|$)/.test(previous)) target = previous; } catch { /* Use the default library. */ }
    navigate(target);
  };
  return <div className="adm-page adm-recipe-detail">
    <CookingAssessment assessment={detail.cooking_review} reading={!!reading}/>
    {(correctedCount > 0 || verifiedCount > 0) && <div className="adm-actions">
      {correctedCount > 0 && <strong className="adm-corrected-label">原稿 · AI 已纠正 {correctedCount} 项</strong>}
      {verifiedCount > 0 && <strong className="adm-badge verified">原稿 · AI 已核实 {verifiedCount} 项</strong>}
      {detail.review?.needs_confirmation && <span className="adm-badge warning">仍有待核实内容</span>}
      <button className="adm-text-button" onClick={() => navigate(`/review?scope=${correctedCount ? "corrected" : "all"}&id=${encodeURIComponent(id)}`)}>{correctedCount ? "查看纠正内容和依据" : "查看核实依据"} →</button>
    </div>}
    {detail.reading_recipe && <section className="adm-panel adm-section-head">
      <div><strong>{reading ? "AI 整理稿" : "原始生成稿"}</strong>
        <p className="adm-muted">{reading ? (fromBook ? "已按书页整理，用量与步骤可对照原书摘图。编辑和审核仍以原稿为准。" : "已按字幕提炼。用量与步骤请对照原视频，编辑和审核仍以原稿为准。") : "这里保留了最初生成的内容。"}</p>
      </div>
      <button type="button" className="adm-btn secondary" onClick={() => { setOriginal(!original); setStepIndex(0); setCooking(false); setMultiplier(1); }}>{reading ? "查看原稿" : "查看整理稿"}</button>
    </section>}
    {!detail.reading_recipe && detail.recipe.extraction_method === 'rule' && <section className="adm-notice">这份口播稿尚未整理。 <button className="adm-text-button" onClick={() => navigate(`/tasks?create=review&mode=reading&recipe_ids=${encodeURIComponent(id)}`)}>整理标题、用料与步骤</button></section>}
    {detail.quality && <details className="adm-panel"><summary>原稿质量 {detail.quality.score} 分 · {detail.quality.summary}</summary>
      <p className="adm-muted">{fromBook ? "用量、温度和时长请以原书为准。" : "检查字幕可读性、用量、步骤与配图等。用量、时长和火候请以原视频为准。"}</p>
      <ul>{detail.quality.issues.map((issue, index) => <li key={index}>{issue.message}</li>)}</ul></details>}
    {sourceUrl && <button className="adm-text-button" onClick={() => navigate(`/settings?link_only=${encodeURIComponent(sourceUrl)}`)}>将此视频标记为仅保留链接</button>}
    <div className="adm-detail-topline"><button className="adm-text-button" onClick={returnToLibrary}>← 返回菜谱库</button><div className="adm-actions"><button className="adm-btn" onClick={() => navigate(`/recipes/${encodeURIComponent(id)}/edit`)}>编辑菜谱</button><button className="adm-btn primary" disabled={!recipe.steps?.length} onClick={() => setCooking(!cooking)}>{cooking ? "退出烹饪模式" : "开始烹饪"}</button></div></div>
    <section className="adm-detail-hero"><div className="adm-detail-hero-copy"><span className="adm-eyebrow">{recipe.category || "MY RECIPE"}{recipe.cuisine && recipe.cuisine !== "未分类" ? ` / ${recipe.cuisine}` : ""}</span><h1>{recipe.title}</h1><p className="adm-muted">来自 {recipe.creator_name || recipe.uploader || "我的厨房收藏"}</p><div className="adm-actions">{recipe.total_time && <span className="adm-badge">◷ {recipe.total_time}</span>}{recipe.servings && <span className="adm-badge">{recipe.servings}</span>}{recipe.difficulty && <span className="adm-badge">{recipe.difficulty}</span>}{detail.visibility?.hidden && <span className="adm-badge warning">已隐藏</span>}</div><div className="adm-tags">{recipe.tags?.map(tag => <span key={tag}>#{tag}</span>)}</div>{sourceUrl && <a className="adm-text-button" href={sourceUrl} target="_blank" rel="noreferrer">查看原视频 ↗</a>}</div>{detail.cover_url && <img className="adm-detail-cover" src={detail.cover_url} alt={`${recipe.title}成品图`}/>}</section>
    {cooking && step && <section className="adm-cooking-focus" aria-label="烹饪模式"><div className="adm-section-head"><span className="adm-eyebrow">现在做到第 {stepIndex + 1} / {recipe.steps?.length} 步</span><button className="adm-text-button" onClick={() => setCooking(false)}>退出聚焦</button></div><h2>{step.title || `第 ${stepIndex + 1} 步`}</h2>
      {!reading && !stepCorrection && !verifications[`steps:${stepIndex}`] && detail.pending_item_ids?.includes(`steps:${stepIndex}`) && <p className="adm-notice">原稿中的这一步仍待核对。</p>}
      <FrameNotes className="adm-notice" scaled={multiplier !== 1} notes={reading ? [] :
        detail.frame_notes?.filter(note => note.items.includes(`steps:${stepIndex}`))}/>
      {!reading && <TranscriptNotes notes={detail.transcript_notes} item={`steps:${stepIndex}`} source={recipe.source_url}
        className="adm-notice" scaled={multiplier !== 1}/>}
      {stepCorrection ? <CorrectedStep step={step} correction={stepCorrection} multiplier={multiplier}/> : <>
        <p>{step.action}</p>{(step.heat || step.duration) && <p className="adm-muted">{[step.heat, step.duration].filter(Boolean).join(" · ")}</p>}{step.tips && <p className="adm-step-tip">{step.tips}</p>}</>}
      <StepImages recipe={recipe} images={images.filter(item => item.index === stepIndex)} index={stepIndex}/><div className="adm-actions"><button className="adm-btn" disabled={stepIndex === 0} onClick={() => setStepIndex(value => value - 1)}>← 上一步</button><button className="adm-btn primary" disabled={stepIndex === recipe.steps!.length - 1} onClick={() => setStepIndex(value => value + 1)}>下一步 →</button></div></section>}
    <div className="adm-detail-layout"><div className="adm-detail-main"><RecipeContents key={reading ? "reading" : "original"} recipe={recipe} info={original ? detail.original_dish_info : detail.dish_info} images={images} multiplier={multiplier} frameNotes={detail.frame_notes} transcriptNotes={detail.transcript_notes} pendingIds={detail.pending_item_ids} review={detail.review}/></div><aside className="adm-detail-aside"><section className="adm-panel"><h2>这次做多少</h2><label className="adm-field">用量倍率<select value={multiplier} onChange={event => setMultiplier(Number(event.target.value))}>{[0.5, 1, 1.5, 2, 3, 4].map(value => <option key={value} value={value}>{value} 倍{value === 1 ? " · 原菜谱" : ""}</option>)}</select></label><p className="adm-muted">勾选已准备好的食材，再从第一步慢慢开始。</p></section><section className="adm-panel"><h2>完善这道菜</h2><div className="adm-detail-tools"><button onClick={() => navigate(`/review?id=${encodeURIComponent(id)}`)}>核对菜谱与来源 <span>→</span></button><button onClick={() => navigate(`/review?id=${encodeURIComponent(id)}&tab=cover`)}>确认或手工选择封面 <span>→</span></button><button onClick={() => task("frames")}>AI 挑选成品特写 <span>↗</span></button><button onClick={() => navigate(`/tasks?create=frames&mode=generate&recipe_ids=${encodeURIComponent(id)}`)}>AI 生成示意封面 <span>↗</span></button><button onClick={() => task("dish-info")}>AI 补充菜品介绍 <span>↗</span></button><button onClick={() => task("review")}>AI 审核这道菜 <span>↗</span></button><button onClick={() => navigate(`/recipes/${encodeURIComponent(id)}/tools`)}>AI 优化、二次分析与步骤图片 <span>→</span></button></div>{detail.frame_candidate?.status === "ok" && <p className="adm-notice">已有 AI 候选特写，可到封面审核查看与裁剪。</p>}</section><div className="adm-recipe-aside-note">每一道好菜，<br/>都是值得保留的日常。</div></aside></div>
  </div>;
}
