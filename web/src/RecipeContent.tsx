import type { ReactNode, Ref } from "react";
import type { FrameNote, Recipe, TranscriptNote } from "./sync";
import { RecipeSupplies } from "./RecipeSupplies";
import { Icon } from "./RecipeControls";
export { readingAmount } from "./RecipeSupplies";

export function noteReference(note: FrameNote) {
  const pages = [...new Set(note.frames.map(frame => frame.page).filter(page => page != null))];
  return pages.length ? `PDF 第 ${pages.join("、")} 页` : `第 ${note.frames.map(f => f.step + 1).join("、")} 步截图`;
}

// Keep review IDs tied to the original arrays. Show a single notice if every row needs checking.
export function originalIssues(recipe: {
  ingredients?: unknown[]; seasonings?: unknown[]; steps?: unknown[]; reading_suggestion?: unknown;
}, ids?: string[]) {
  const pending = new Set<string>(!recipe.reading_suggestion && Array.isArray(ids) ? ids : []);
  const sections = ["ingredients", "seasonings", "steps"] as const;
  const all = pending.size > 0 && sections.some(key => recipe[key]?.length) && sections.every(key =>
    (recipe[key] || []).every((_, index) => pending.has(`${key}:${index}`)));
  return { all, items: all ? new Set<string>() : pending };
}

export function FrameNotes({ notes, className, scaled = false }: {
  notes?: FrameNote[]; className: string; scaled?: boolean;
}) {
  if (!notes?.length) return null;
  const book = notes[0].frames[0]?.page != null;
  return <section className={className} aria-label={book ? "书页核对提示" : "步骤截图核对提示"}>
    <h2>{book ? "对照原书" : "对照原片"}</h2>
    <small>AI 根据{book ? "原书摘图" : "步骤截图"}整理，原稿保留。{scaled && (book ? "这里的用量仍为原书份量。" : "这里的用量仍为原片份量。")}</small>
    <ul>{notes.map((note, index) => <li key={index}>
      <p>{note.text}</p>
      <details>
        <summary>查看{noteReference(note)}{book ? "摘录" : "文字"}</summary>
        {note.frames.map((frame, pos) => <p key={pos}>
          {frame.page != null && `PDF 第 ${frame.page} 页 · `}第 {frame.step + 1} 步 · {frame.caption}
        </p>)}
      </details>
    </li>)}</ul>
  </section>;
}

export function safeSourceUrl(value?: string): string | undefined {
  if (!value) return undefined;
  try { const url = new URL(value); return ["https:", "http:"].includes(url.protocol) ? url.href : undefined; }
  catch { return undefined; }
}

export function TimeLink({ source, start, precise = false }: { source?: string; start?: number | null; precise?: boolean }) {
  if (typeof start !== "number" || !Number.isFinite(start) || start < 0) return null;
  const seconds = Math.floor(start);
  const url = safeSourceUrl(source);
  if (!url) return <small>{precise ? start : seconds} 秒</small>;
  const link = new URL(url);
  link.searchParams.set("t", String(seconds));
  return <a href={link.href} target="_blank" rel="noreferrer">{precise ? start : seconds} 秒 ↗</a>;
}

// Source text is untrusted. Only turn complete video references into links.
const referenceSeparator = /([\s，。；、（）【】“”]+)/u;
const playbackUrl = /^https:\/\/www\.bilibili\.com\/video\/BV[a-zA-Z0-9]{10}\/?\?t=(0|[1-9]\d{0,6})$/;

export function hasPlaybackLink(text: string) {
  return text.split(referenceSeparator).some(token => playbackUrl.test(token));
}

function referenceLabel(token: string) {
  const match = playbackUrl.exec(token);
  if (match) {
    const seconds = Number(match[1]);
    return "回看 " + Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }
  if (/^https:\/\/www\.bilibili\.com\/video\/BV[a-zA-Z0-9]{10}\/?#reply[1-9]\d*$/.test(token)) return "B站评论";
  if (/^https:\/\/www\.bilibili\.com\/video\/BV[a-zA-Z0-9]{10}\/?$/.test(token)) return "B站视频";
  if (/^https:\/\/www\.youtube\.com\/watch\?v=[a-zA-Z0-9_-]{11}$/.test(token)) return "YouTube 视频";
}

export function EvidenceText({ text }: { text: string }) {
  if (!text.includes("https://")) return <>{text}</>;
  return <>{text.split(referenceSeparator).map((token, index) => {
    const label = referenceLabel(token);
    return label ? <a key={index} href={token} title={token} style={{whiteSpace: "nowrap", textDecoration: "underline"}}
      target="_blank" rel="noreferrer">{label} ↗</a> : token;
  })}</>;
}

function originalLocation(item: string) {
  const [section, index] = item.split(":");
  const number = Number(index) + 1;
  return section === "steps" ? `第 ${number} 步` : `${section === "ingredients" ? "食材" : "调料"} ${number}`;
}

export function TranscriptNotes({ notes, source, className, scaled = false, item }: {
  notes?: TranscriptNote[]; source?: string; className: string; scaled?: boolean; item?: string;
}) {
  const rows = item ? notes?.filter(note => note.items.includes(item)) : notes;
  if (!rows?.length) return null;
  return <section className={className} aria-label="原稿字幕核对提示">
    {item ? <strong>对照字幕</strong> : <h2>对照字幕</h2>}
    <small>AI 整理，原稿仍待核对。{scaled && "这里的用量仍为原片份量。"}</small>
    {rows.map((note, i) => <div key={i}>
      <p>{note.text}</p>
      <details><summary>{note.items.map(originalLocation).join("、")} · 查看原句</summary>
        {note.quotes.map(quote => <p key={quote.index}><small>第{quote.index}行 </small>
          <TimeLink source={source} start={quote.start}/> {quote.text}</p>)}
      </details>
    </div>)}
  </section>;
}

export function ReadingNotes({ points, book, scaled, className, collapsed }: {
  collapsed?: boolean;
  points?: string[]; book?: boolean; scaled?: boolean; className?: string;
}) {
  if (!points?.length) return null;
  return <details open={!collapsed} className={className}>
    <summary>整理稿说明（{points.length}） · 对照{book ? "原书" : "原片"}</summary>
    {scaled && <small>这里的用量仍按原配方列出，未随份量调整。</small>}
    <ul>{points.map((point, index) => <li key={index}><EvidenceText text={point}/></li>)}</ul>
  </details>;
}

export function RecipeContent({ recipe, renderImage, compact, editAmount, editStep, stepsHeading }: {
  compact?: boolean; editAmount?: (field: string) => void; editStep?: (index: number) => void; recipe: Recipe;
  stepsHeading?: Ref<HTMLHeadingElement>; renderImage?: (digest: string, alt: string) => ReactNode }) {
  const issues = originalIssues(recipe, recipe.pending_item_ids);
  const info = !recipe.kitchen_edition && Boolean(recipe.reading_suggestion) === Boolean(recipe.dish_info?.based_on_reading || recipe.dish_info?.checked_for_reading) ? recipe.dish_info : undefined;
  const names = (recipe.ingredients || []).map(item => item.name).filter(Boolean);
  const summary = info?.summary || (!recipe.kitchen_edition && !recipe.reading_suggestion && recipe.summary) || (names.length ? `主要用料：${names.join("、")}。` : "这道菜暂时没有单独的介绍。");
  const method = info?.method || (recipe.steps || []).map(step => step.title || step.action).filter(Boolean).slice(0, 4).join(" → ");
  const source = safeSourceUrl(recipe.source_url);
  const images = (recipe.steps || []).map((step, index) => {
    if (!step.image_sha256) return [];
    const extra = recipe.assets?.filter(asset => asset.kind === 'recipe_image' && asset.step_index === index)
      .map(asset => asset.sha256) || [];
    return [...new Set([step.image_sha256, ...extra])];
  });
  const cover = recipe.cover_image_sha256 || recipe.assets?.find(asset => asset.kind === "recipe_cover")?.sha256;
  const firstUse = new Map<string, number>();
  images.forEach((group, index) => group.forEach(digest => {
    if (!firstUse.has(digest)) firstUse.set(digest, index);
  }));
  function illustrations(index: number, alt: string) {
    return images[index].map((digest, pos) => {
      const first = firstUse.get(digest)!;
      const picture = renderImage?.(digest, images[index].length > 1 ? `${alt}（图 ${pos + 1}）` : alt);
      if (!picture) return null;
      return first < index
        ? <details key={digest}><summary>与第 {first + 1} 步共用配图</summary>{picture}</details>
        : <div key={digest}>{picture}</div>;
    });
  }
  const sourceLink = (source || recipe.creator_name || recipe.uploader) && <p className="recipeSource">{(recipe.creator_name || recipe.uploader) && <span>菜谱来源：{recipe.creator_name || recipe.uploader}</span>}{source && <a href={source} target="_blank" rel="noreferrer">查看原视频 ↗</a>}</p>;
  if (recipe.reading_suggestion && !recipe.steps?.length && !names.length && !recipe.seasonings?.length) {
    return <>
      <section className="dishTips">
        <h2>{recipe.source_url?.startsWith("pdf:") ? "书页内容待核对" : "视频内容待核对"}</h2>
        <p>AI 整理稿 · 暂无完整做法</p>
        {recipe.uncertain_points?.map((point, index) => <p key={index}><EvidenceText text={point}/></p>)}
      </section>
      {sourceLink}
    </>;
  }
  const introduction = <details className="dishAbout" open={!compact}>
    <summary>简介和做法概览</summary>
    <section className="dishIntroduction" aria-labelledby="dish-introduction-heading">
      <h2 id="dish-introduction-heading">菜品简介</h2>
      {compact && cover && renderImage && <div className="aboutCover">
        {renderImage(cover, recipe.title)}
        {recipe.cover_source_kind === "ai_generated" && <small>AI 生成示意图 · 非实拍</small>}
      </div>}
      <p>{summary}</p>
      {method && <><h3>做法概览</h3><p>{method}</p></>}
      {(info?.summary || info?.method) && <small className="informationSource">{info.checked_for_reading ? "AI 已对照当前整理稿核对这份介绍。" : info.source_note || "AI 根据本菜谱整理。"}</small>}
    </section>
  </details>;
  return <>
    {!recipe.reading_suggestion && <FrameNotes notes={recipe.frame_notes} className="dishTips"/>}
    {!recipe.reading_suggestion && <TranscriptNotes notes={recipe.transcript_notes} source={source} className="dishTips"/>}
    {issues.all && <p className="dishTips">原稿的用料和步骤均待核对，请以{recipe.source_url?.startsWith("pdf:") ? "原书" : "原视频"}为准。</p>}
    {recipe.reading_suggestion && <section className="dishTips">
      <strong>{recipe.kitchen_edition ? "底稿说明" : "AI 整理稿"}</strong>
      <ReadingNotes collapsed={compact} key={recipe.id} points={recipe.uncertain_points} book={recipe.source_url?.startsWith("pdf:")}/>
    </section>}
    {!compact && introduction}
    <section className="dishIngredients" aria-label="用料">
      <RecipeSupplies recipe={recipe} pending={issues.items} editAmount={editAmount}/>
      {!recipe.ingredients?.length && !recipe.seasonings?.length && <p className="hint">这道菜暂时没有用料清单。</p>}
      {Boolean(recipe.tools?.length) && <p className="dishTools">工具：{recipe.tools!.join("、")}</p>}
    </section>
    {Boolean(recipe.prep_items?.length) && <section><h2>动手之前</h2><ul>{recipe.prep_items!.map((item, index) => <li key={index}>{item}</li>)}</ul></section>}
    <section className="dishMethod" aria-labelledby="dish-steps-heading">
      <h2 id="dish-steps-heading" ref={stepsHeading} tabIndex={-1}>详细做法{compact && !!recipe.steps?.length && <small>共 {recipe.steps.length} 步</small>}</h2>
      {recipe.steps?.length ? <ol className="recipeSteps">{recipe.steps.map((step, index) => {
        const pictures = illustrations(index, `${recipe.title}：${step.title || `第 ${index + 1} 步`}`);
        const beside = compact && renderImage && !step.screenshot_page && pictures.length === 1
          && firstUse.get(images[index][0]) === index;
        return <li key={index}>
          <span className="stepNumber" aria-hidden="true">{index + 1}</span>
          <div>
            <h3>{step.title || `第 ${index + 1} 步`}
              {issues.items.has(`steps:${index}`) && <small className="needsCheck">待核对</small>}
              {editStep && <button type="button" className="editStep" aria-label={"修改第 " + (index + 1) + " 步"}
                onClick={() => editStep(index)}><Icon name="edit" size={14}/></button>}</h3>
            {beside && <div className="stepPhoto">{pictures}</div>}
            {step.action && <p>{step.action}</p>}
            {(step.heat || step.duration) && <p className="stepTiming">{[step.heat, step.duration].filter(Boolean).join(" · ")}</p>}
            {step.tips && <p className="stepTip">提示：{step.tips}</p>}
            {!beside && pictures}
            {step.image_sha256 && renderImage && step.screenshot_page && <small>原书摘图 · PDF 第 {step.screenshot_page} 页</small>}
          </div>
        </li>;
      })}</ol> : <p className="hint">这道菜暂时没有详细步骤。</p>}
    </section>
    {Boolean(recipe.summary_tips?.length) && <section className="dishTips"><h2>烹饪小贴士</h2><ul>{recipe.summary_tips!.map((tip, index) => <li key={index}>{tip}</li>)}</ul></section>}
    {compact && introduction}
    {(info?.background || info?.origin || info?.sources?.length || info?.warnings?.length || ["failed", "no_results"].includes(info?.search_status || "")) && <details className="dishBackground"><summary>延伸了解</summary><p className="informationSource">以下是外部参考，尚未核实与这份菜谱的对应关系。</p>{info?.search_status === "failed" && <p className="informationSource">这次未能查询外部资料，菜谱用料与做法仍可查看。</p>}{info?.search_status === "no_results" && <p className="informationSource">暂时没有找到可供参考的外部资料。</p>}{info?.background && <p>{info.background}</p>}{info?.origin && <p>{info.origin}</p>}{info?.sources?.map((item, index) => {
      const url = safeSourceUrl(item.url);
      return <div className="referenceSource" key={index}>{url ? <a href={url} target="_blank" rel="noreferrer">{item.title || "查看参考来源"} ↗</a> : <b>{item.title || "参考信息"}</b>}<small className="informationSource">{item.match_status === "possible_match" ? "可能相关，尚待核实" : "可能不是同一道菜，未采用其历史内容"}</small>{item.excerpt && <p>{item.excerpt}</p>}</div>;
    })}{info?.warnings?.map((warning, index) => <p className="informationSource" key={index}>{warning}</p>)}</details>}
    {sourceLink}
  </>;
}
