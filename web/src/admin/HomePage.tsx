import { useEffect, useState } from "react";
import Housekeeping from "./Housekeeping";
import QuestionPanel from "../QuestionPanel";
import { OwnerPreference } from "../RecipeControls";
import { api, errorMessage, taskPath } from "./api";
import type { PageProps, RecipeSummary, TaskSummary } from "./types";

type Overview = { counts: { total: number; published: number; hidden: number; cover_pending: number; review_pending: number | null; review_corrected?: number | null }; recent: RecipeSummary[]; indexing?: { status?: string; last_error?: string; last_success?: string } };

export function RecipeCard({ recipe, navigate, selected, onSelect, onPreference }: { onPreference?: () => void; recipe: RecipeSummary; navigate: PageProps["navigate"]; selected?: boolean; onSelect?: () => void }) {
  const [imageFailed, setImageFailed] = useState(false);
  useEffect(() => setImageFailed(false), [recipe.cover_url]);
  return <article className={`adm-recipe-card ${selected ? "is-selected" : ""}`}>
    <div className="adm-recipe-photo"><a href={`/admin/recipes/${encodeURIComponent(recipe.id)}`} aria-label={`查看${recipe.title}详情`} onClick={event => { if (!event.ctrlKey && !event.metaKey) { event.preventDefault(); navigate(`/recipes/${encodeURIComponent(recipe.id)}`); } }}>
      {recipe.cover_url && !imageFailed ? <img src={recipe.cover_url} alt={recipe.title} loading="lazy" onError={() => setImageFailed(true)}/> : <div className="adm-photo-placeholder"><svg viewBox="0 0 80 80" width="64" height="64" fill="none" aria-hidden="true"><circle cx="40" cy="40" r="24" stroke="currentColor" strokeWidth="1.2"/><circle cx="40" cy="40" r="17" stroke="currentColor" strokeWidth="1.2"/><path d="M8 17v16m5-16v16M3 17v16c0 8 10 8 10 0M8 39v24m61-45v45m0-45c-8 6-9 20 0 20" stroke="currentColor" strokeWidth="2" strokeLinecap="round"/></svg><span>等待一道好味道</span></div>}
    </a><span className={`adm-photo-status ${recipe.hidden ? "hidden" : recipe.published ? "published" : ""}`}>{recipe.hidden ? "已隐藏" : recipe.published ? "已上架" : "未上架"}</span>{onSelect && <label className="adm-card-select"><input type="checkbox" checked={Boolean(selected)} onChange={onSelect} aria-label={`选择${recipe.title}`}/></label>}</div>
    <div className="adm-recipe-card-body"><span className="adm-recipe-category">{recipe.category || "未分类"}</span><h3><a href={`/admin/recipes/${encodeURIComponent(recipe.id)}`} onClick={event => { if (!event.ctrlKey && !event.metaKey) { event.preventDefault(); navigate(`/recipes/${encodeURIComponent(recipe.id)}`); } }}>{recipe.title}</a></h3>
      {!recipe.hidden && <div className="adm-recipe-labels">
        {recipe.kitchen_edition && <small className="adm-badge">家用版</small>}
        {recipe.kitchen_conflicts?.length ? <small className="adm-badge warning">底稿已更新</small> :
          recipe.cooking_review && <small className={"adm-badge " + (recipe.cooking_review.verdict === "ready" ? "success" : "warning")}>
            {recipe.kitchen_edition ? "底稿" : ""}{recipe.cooking_review.verdict === "ready" ? "可照做" : "仅供参考"}
          </small>}
      </div>}
      {recipe.review_status !== "confirmed" && !!recipe.ai_corrected_count && <small className="adm-corrected-label">
        AI 已纠正 {recipe.ai_corrected_count} 项{recipe.review_status === "needs_review" && " · 仍有待核实内容"}
      </small>}
      <div className="adm-recipe-card-meta"><span>{recipe.creator_name || "我的收藏"}</span></div>
      {!recipe.hidden && <OwnerPreference id={recipe.id} title={recipe.title} initial={recipe.preference} refresh={onPreference}/>}
    </div>
  </article>;
}

export function OverviewStats({ counts, navigate }: PageProps & { counts?: Overview["counts"] }) {
  return <div className="adm-stat-grid" aria-label="厨房概况">{[
      { label: "珍藏菜谱", value: counts?.total, caption: "一道一道，慢慢积累", path: "/library", icon: "▤" },
      { label: "已上架菜单", value: counts?.published, caption: "今天可以点的好味道", path: "/library?published=true", icon: "✳" },
      { label: "待核实内容", value: counts?.review_pending ?? undefined, caption: "核对来源，让做法更安心", path: "/review", icon: "✓" },
      { label: "AI 已纠正", value: counts?.review_corrected ?? undefined, caption: "至少纠正一项，含部分纠正", path: "/review?scope=corrected", icon: "✎" },
      { label: "待确认封面", value: counts?.cover_pending, caption: "为菜品挑一张好看的照片", path: "/review?tab=cover", icon: "▧" },
    ].map(stat => <button className="adm-stat-card" key={stat.label} onClick={() => navigate(stat.path)}><div className="adm-stat-top"><span>{stat.label}</span><i aria-hidden="true">{stat.icon}</i></div><strong>{stat.value === undefined ? "—" : stat.value.toLocaleString()}</strong><small>{stat.caption}</small></button>)}</div>;
}

type KitchenOverview = {
  counts: Record<"visible" | "ready" | "reference" | "favorites" | "wanted" | "edited" | "conflicts", number>;
  recent: { recipe_id: string; title: string; notes: string; cooked_on: string }[];
  free_bytes: number;
};

export default function HomePage({ navigate }: PageProps) {
  const [overview, setOverview] = useState<Overview>();
  const [kitchen, setKitchen] = useState<KitchenOverview>();
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [error, setError] = useState("");
  const [taskError, setTaskError] = useState("");
  const [warnings, setWarnings] = useState<string[]>([]);
  const [revision, refresh] = useState(0);
  const reload = () => refresh(v => v + 1);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void api<{ warnings?: string[]; error?: string }>("/settings/automation", { signal })
      .then(state => setWarnings([...(state.warnings || []), ...(state.error ? [state.error] : [])]))
      .catch(reason => { if (!signal.aborted) setWarnings([errorMessage(reason)]); });
    let busy = false, nextOverview = 0, running = false;
    async function load(force = false) {
      if (busy || document.hidden) return;
      busy = true;
      const dashboard = async () => {
        if (!force && Date.now() < nextOverview) return;
        try {
          const [library, data] = await Promise.all([
            api<Overview>("/overview", { signal }), api<KitchenOverview>("/kitchen/overview", { signal }),
          ]);
          if (signal.aborted) return;
          setOverview(library); setKitchen(data); setError("");
          nextOverview = Date.now() + (library.indexing?.status === "starting" ? 4000 : 30000);
        } catch (reason) { if (!signal.aborted) setError(errorMessage(reason)); }
      };
      const active = async () => {
        try {
          const data = await api<{ items: TaskSummary[] }>("/tasks?active_only=true", { signal });
          if (signal.aborted) return;
          if (running && !data.items.length) nextOverview = 0;
          running = !!data.items.length;
          setTasks(data.items); setTaskError("");
        } catch (reason) { if (!signal.aborted) setTaskError(errorMessage(reason)); }
      };
      await Promise.all([dashboard(), active()]);
      busy = false;
    }
    void load(true);
    const timer = window.setInterval(() => void load(), 12000);
    const focus = () => void load(true);
    window.addEventListener("focus", focus);
    return () => { controller.abort(); window.clearInterval(timer); window.removeEventListener("focus", focus); };
  }, [revision]);

  const totals = kitchen?.counts;
  const stats = [
    ["可照做", totals?.ready, "/library?review_status=cook_ready", "AI 判断底稿可用"],
    ["4 星以上", totals?.favorites, "/library?rating=4%2B&sort=rating", "我的偏爱"],
    ["想做", totals?.wanted, "/library?wanted=true", "下一餐备选"],
    ["仅供参考", totals?.reference, "/library?review_status=cook_reference", "开做前先看缺口"],
  ] as const;
  return <div className="adm-page adm-home">
    <div className="adm-page-head">
      <div><h1>我的厨房</h1><p className="adm-muted">{totals &&
        <>可见 {totals.visible.toLocaleString()} 道 · 家用版 {totals.edited} 道 · 磁盘可用 {(kitchen!.free_bytes / 1073741824).toFixed(1)} GiB</>}
      </p></div>
      <div className="adm-actions"><button className="adm-text-button" onClick={() => navigate("/menu?tab=pairing")}>手机接入</button>
        <button className="adm-btn" onClick={() => navigate("/import")}>＋ 添加菜谱</button>
        <a className="adm-btn primary" href="/?owner=1">去下厨 ↗</a></div>
    </div>
    {error && <div className="adm-error" role="alert">{error}<button className="adm-btn small" onClick={reload}>重试</button></div>}
    {overview?.indexing?.status === "starting" && <p className="adm-notice" role="status">菜谱正在更新，可以继续浏览。</p>}
    {overview?.indexing?.status === "degraded" && <p className="adm-error" role="status">当前显示上次成功读取的菜谱。{overview.indexing.last_error || ""}</p>}
    {warnings.map(message => <p className="adm-error" key={message}>{message}</p>)}
    {!!totals?.conflicts && <p className="adm-notice">有 {totals.conflicts} 道家用版的底稿已变化，已保留你的修改。 <button className="adm-text-button" onClick={() => navigate("/library?changes=conflict")}>查看并对照</button></p>}
    <div className="adm-favorite-stats">{stats.map(([title, count, target, hint]) =>
      <button key={title} onClick={() => navigate(target)}>
        <span>{title}<span aria-hidden="true">↗</span></span>
        <strong>{count?.toLocaleString() ?? "—"}</strong><small>{hint}</small>
      </button>)}</div>
    <section>
      <div className="adm-section-head"><h2>最近更新</h2>
        <button className="adm-text-button" onClick={() => navigate("/library?sort=updated")}>全部菜谱 →</button>
      </div>
      {!overview && !error ? <div className="adm-recipe-grid" aria-label="正在加载菜谱">{Array.from({length: 4}, (_, i) =>
        <div className="adm-skeleton-card" key={i}/>)}</div> : overview?.recent.length ?
        <div className="adm-recipe-grid adm-latest">{overview.recent.slice(0,4).map(recipe =>
          <RecipeCard key={recipe.id} recipe={recipe} navigate={navigate} onPreference={reload}/>)}</div> :
        !error && <div className="adm-empty"><h3>还没有可用菜谱</h3>
          <button className="adm-btn" onClick={() => navigate("/import")}>从视频添加</button></div>}
    </section>
    <QuestionPanel refresh={reload} show={id => navigate("/recipes/" + encodeURIComponent(id))}/>
    <div className="adm-home-columns">
      <section className="adm-panel"><div className="adm-section-head"><h2>下厨心得</h2>
        <button className="adm-text-button" onClick={() => navigate("/menu?tab=practice")}>管理记录 →</button></div>
        {kitchen?.recent.length ? kitchen.recent.map((entry,i) =>
          <button key={i} className="adm-note-row" onClick={() => navigate("/recipes/" + encodeURIComponent(entry.recipe_id))}>
            <strong>{entry.title}</strong><small>{entry.cooked_on}</small><span>{entry.notes}</span>
          </button>) : <p className="adm-muted">做完菜记一句心得，下次打开就能看到。也可以把试过的用量存进最终版。</p>}
      </section>
      <section className="adm-panel">
        <div className="adm-section-head"><h2>交给 AI 整理</h2>
          <button className="adm-text-button" onClick={() => navigate("/tasks")}>任务中心 →</button></div>
        {taskError && <p className="adm-error">{taskError}</p>}
        {tasks.slice(0,3).map(task =>
          <button className="adm-home-task" key={task.kind+task.id} onClick={() => navigate(taskPath(task))}>
            <div><strong>{task.title}</strong><span>{task.processed} / {task.total}</span></div>
            <div className="adm-progress"><i style={{ width: Math.max(0, Math.min(100, task.progress * 100)) + "%" }}/></div>
            <small>{task.current || "正在处理"}</small>
          </button>)}
        <p className="adm-muted">AI 核对来源和用量，整理步骤并判断能否照做。改最终版时，原稿和依据都会保留。</p>
        <div className="adm-actions">
          <button className="adm-btn small primary" onClick={() => navigate("/tasks?create=review&mode=final")}>整理缺失的做法</button>
          <button className="adm-text-button" onClick={() => navigate("/review?scope=pending")}>原稿待核实 {overview?.counts.review_pending ?? "—"} 道 →</button>
        </div>
      </section>
    </div>
    <Housekeeping navigate={navigate} free={kitchen?.free_bytes}/>
    <details className="adm-panel"><summary>原稿审核、封面和上架统计</summary>
      <OverviewStats counts={overview?.counts} navigate={navigate}/>
      <div className="adm-actions">
        <button className="adm-text-button" onClick={() => navigate("/tasks?filter=attention")}>检查历史任务</button>
        <button className="adm-text-button" onClick={() => navigate("/tasks?create=frames")}>挑选特写</button>
        <button className="adm-text-button" onClick={() => navigate("/tasks?create=dish-info")}>补充介绍</button>
      </div>
    </details>
  </div>;
}
