import { useEffect, useState } from 'react';
import { api, ApiError, post, taskPath } from './api';
import type { PageProps, TaskSummary } from './types';
import './admin-tasks.css';
import FrameEstimate from './FrameEstimate';

const kinds: Record<string, string> = { 'full-refresh': '完整数据库更新', generation: '采集与生成', review: 'AI 审核', frames: 'AI 选图', 'dish-info': '菜品介绍', creators: 'UP 主更新', settings: '数据与知识库' };
const statuses: Record<string, string> = { pending: '待开始', queued: '排队中', running: '进行中', pausing: '完成当前条后暂停', paused: '已暂停', interrupted: '运行中断', completed: '已完成', completed_with_errors: '部分失败', failed: '失败', skipped: '已跳过', not_found: '无匹配画面', needs_review: '候选待确认', done: '已完成', raw_ready: '原始资料就绪' };
Object.assign(statuses, { non_recipe: '其他内容（已归出）', technique: '烹饪技巧', uncertain: '菜品归属待确认' });
const activeStates = new Set(['running', 'queued', 'pausing', 'starting', 'stopping']);
const aiKinds = new Set(['frames', 'review', 'dish-info']);
const removableStatuses = new Set(['completed', 'completed_with_errors', 'failed', 'interrupted']);
type Task = TaskSummary & {
  target_stage?: string;
  can_generate_recipe?: boolean;
  result?: { url?: string; name?: string };
  steps?: { name: string; status: string; key?: string }[];
  children?: Record<string, string>;
};
type ConsolidationResult = { groups: number; removed_tasks: number; recovered_items: number; removed_files: number; skipped_groups: number };

type SourceReview = {
  index: number; revision: string; hidden: boolean; override?: string | null;
  classification: string; reason?: string; evidence: {text: string; start?: number}[];
};

function SourceDecision({ task, review }: {task: string; review: SourceReview}) {
  const [saved, setSaved] = useState<SourceReview>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const current = saved || review;
  const change = async (visibility: string | null) => {
    setBusy(true); setError('');
    try {
      setSaved(await post<SourceReview>(`/tasks/review/${encodeURIComponent(task)}/sources/${review.index}`, {
        visibility, revision: current.revision,
      }));
    } catch (err) { setError(err instanceof Error ? err.message : '无法修改展示决定'); }
    finally { setBusy(false); }
  };
  const label: Record<string, string> = {recipe: '菜谱', technique: '烹饪技巧', non_recipe: '非菜谱', uncertain: '待核实'};
  return <details>
    <summary>{label[current.classification]} · {current.hidden ? '已排除' : '保留来源'} · 查看审核依据</summary>
    <p>{current.reason || '来源或审核规则已变化，需重新审核。'}</p>
    {current.evidence.map((row, i) => <p key={i}>{row.start != null && `${row.start.toFixed(1)} 秒 `}“{row.text}”</p>)}
    {current.hidden && <button className="adm-btn secondary" disabled={busy} onClick={() => change('visible')}>恢复此来源</button>}
    {current.override && <button className="adm-btn secondary" disabled={busy} onClick={() => change(null)}>清除人工展示决定</button>}
    <p className="adm-muted">恢复后可重新处理此来源，已有菜谱的上下架状态保持不变。</p>
    {error && <p role="alert">{error}</p>}
  </details>;
}

function duration(value: number | null | undefined) {
  if (value == null) return '待估算';
  if (value < 60) return '不到 1 分钟';
  const minutes = Math.round(value / 60);
  return minutes < 60 ? `${minutes} 分钟` : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}
function errorText(error: unknown) { return error instanceof Error ? error.message : String(error); }

export function queueOptions(kind: string, limit: number, runLimit: number, createOnly: boolean) {
  return { limit, ...(aiKinds.has(kind) ? { run_limit: runLimit, create_only: createOnly } : {}) };
}

export function controlOptions(kind: string, action: string, runLimit: number, useCurrent: boolean) {
  const execution = (aiKinds.has(kind) && ['resume', 'retry'].includes(action)) || (kind === 'frames' && action === 'retry-not-found');
  return { use_current_config: useCurrent, ...(execution ? { run_limit: runLimit } : {}) };
}

export function matchesTaskFilter(task: TaskSummary, filter: string) {
  return filter === 'all' || (filter === 'active' && activeStates.has(task.status)) ||
    (filter === 'superseded' && !!task.superseded) ||
    (filter === 'attention' && !task.superseded && (task.failed > 0 || (task.needs_review || 0) > 0 || (task.not_found || 0) > 0 || ['paused', 'interrupted', 'failed'].includes(task.status))) ||
    (filter === 'completed' && task.status === 'completed') ||
    (filter === 'pending' && !task.superseded && (task.status === 'pending' || (task.pending || 0) > 0));
}

export function taskExecutionLabels(task: TaskSummary) {
  const aiTask = aiKinds.has(task.kind);
  const joinsPending = aiTask && (task.pending || 0) > 0;
  return {
    eta: aiTask && task.run_limit != null ? '预计本批剩余' : '预计剩余',
    retry: task.kind === 'full-refresh' ? '从失败阶段重试' : `${joinsPending ? '加入失败项并执行下一批' : '重试失败项'}（${task.failed}）`,
    retryHint: joinsPending ? '失败项会重新加入待执行列表，与原待办共同计入本批执行数量。' : '',
  };
}

export function GenerationDishes({ item }: { item: Record<string, unknown> }) {
  const dishes = Array.isArray(item.dishes) ? item.dishes as Record<string, unknown>[] : [];
  if (!dishes.length) return item.dish_plan_error ? <p className="adm-error">{String(item.dish_plan_error)}</p> : null;
  return <div><p>本视频 {dishes.length} 道菜，已完成 {Number(item.completed_dish_count || 0)} 道</p><ul>{dishes.map(dish => <li key={String(dish.dish_id)}>{String(dish.title || '未命名菜谱')} · {statuses[String(dish.status)] || String(dish.status || 'pending')}{Boolean(dish.error) && <span className="adm-error"> · {String(dish.error)}</span>}</li>)}</ul></div>;
}

export default function TasksPage({ navigate, search = window.location.search }: PageProps & { search?: string }) {
  const query = new URLSearchParams(search);
  const selectedKey = query.get('kind') && query.get('id') ? `${query.get('kind')}/${query.get('id')}` : '';
  const [tasks, setTasks] = useState<Task[]>([]);
  const [page, setPage] = useState(0);
  const [total, setTotal] = useState(0);
  const [allTasks, setAllTasks] = useState(0);
  const pageSize = 40;
  const changePage = (next: number) => {
    setSelectedTasks(new Set()); setLoading(true); setTasks([]); setPage(next);
  };
  const [selectedTasks, setSelectedTasks] = useState<Set<string>>(new Set());
  const [detail, setDetail] = useState<Task | null>(null);
  const [filter, setFilter] = useState(query.get('filter') || 'all');
  const [kindFilter, setKindFilter] = useState('all');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState(query.get('reused') === 'completed' ? '这批视频已有完整结果，已打开原任务。' : query.get('reused') === 'pending' ? '已复用原任务，继续处理未完成视频。' : query.get('existing') === '1' ? '已有同类任务正在运行，本次没有创建新任务。' : '');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [consolidating, setConsolidating] = useState(false);
  const [revision, setRevision] = useState(0);
  const [showCreate, setShowCreate] = useState(Boolean(query.get('create')));
  const [kind, setKind] = useState(query.get('create') || 'frames');
  const [limit, setLimit] = useState(0);
  const [runLimit, setRunLimit] = useState(Math.min(10, (query.get('recipe_ids') || query.get('ids') || '').split(',').filter(Boolean).length || 10));
  const [nextRun, setNextRun] = useState<{ key: string; value: number } | null>(null);
  const [itemFilter, setItemFilter] = useState('all');
  const [onlyPending, setOnlyPending] = useState(true);
  const [reviewMode, setReviewMode] = useState(query.get("mode") || "final");
  const [checkImages, setCheckImages] = useState(true);
  const [workers, setWorkers] = useState(2);
  const [webSearch, setWebSearch] = useState(false);
  const [provider, setProvider] = useState('');
  const [model, setModel] = useState('');
  const [requirement, setRequirement] = useState('找到一张制作完成的菜品特写，主体清晰；优先选择无遮挡、构图完整的画面，手、餐具或字幕仅在遮挡菜品主体时影响评价。');
  const [generateCover, setGenerateCover] = useState(query.get('mode') === 'generate');
  const [generationPrompt, setGenerationPrompt] = useState('Natural light, appetizing food photography, plain plate, no text.');
  const [generationReference, setGenerationReference] = useState(true);
  const [frameModel, setFrameModel] = useState('');
  const [python, setPython] = useState('');
  const [device, setDevice] = useState('cpu');
  const [threads, setThreads] = useState(16);
  const [coarse, setCoarse] = useState(24);
  const [fine, setFine] = useState(8);
  const [keepVideo, setKeepVideo] = useState(false);
  const [skipConfirmed, setSkipConfirmed] = useState(true);
  const [useCurrent, setUseCurrent] = useState(false);
  const recipeIds = (query.get('recipe_ids') || query.get('ids') || '').split(',').filter(Boolean);
  const nextRunLimit = nextRun?.key === selectedKey ? nextRun.value : detail?.run_limit === undefined ? 10 : detail.run_limit || 0;
  const invalidRunLimit = detail && aiKinds.has(detail.kind) && (!Number.isInteger(nextRunLimit) || nextRunLimit < 0 || nextRunLimit > 10000);
  const executionLabels = detail ? taskExecutionLabels(detail) : null;

  useEffect(() => {
    const create = new URLSearchParams(window.location.search).get('create');
    if (create) {
      if (create === 'review') setReviewMode(new URLSearchParams(window.location.search).get('mode') || "final");
      setShowCreate(true); setKind(create); setGenerateCover(new URLSearchParams(window.location.search).get('mode') === 'generate');
      const ids = (new URLSearchParams(window.location.search).get('recipe_ids') || new URLSearchParams(window.location.search).get('ids') || '').split(',').filter(Boolean);
      setLimit(0); setRunLimit(Math.min(10, ids.length || 10));
    }
  }, [window.location.search]);

  useEffect(() => {
    let cancelled = false;
    let inFlight = false;
    let nextPoll = 0;
    const controller = new AbortController();
    const refresh = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        if (selectedKey) {
          const selected = await api<Task>(`/tasks/${selectedKey}`, { signal: controller.signal });
          if (!cancelled) setDetail(selected);
          nextPoll = Date.now() + (activeStates.has(selected.status) ? 0 : 29000);
        } else {
          const params = new URLSearchParams({ scope: filter, kind: kindFilter, limit: String(pageSize), offset: String(page * pageSize) });
          const listing = await api<{ items: Task[]; total: number; all: number; active: number }>('/tasks?' + params, { signal: controller.signal });
          if (!cancelled) {
            if (page > 0 && !listing.items.length) changePage(Math.max(0, Math.ceil(listing.total / pageSize) - 1));
            setTasks(listing.items); setTotal(listing.total); setAllTasks(listing.all);
          }
          nextPoll = Date.now() + (listing.active || filter === 'active' ? 0 : 29000);
        }
        if (!cancelled) setError('');
      } catch (err) {
        if (cancelled) return;
        if (selectedKey && err instanceof ApiError && err.status === 404) {
          setNotice('原任务记录已整理或移除，请从列表查看保留的最终结果。'); navigate('/tasks');
        } else setError(errorText(err));
      }
      finally { inFlight = false; if (!cancelled) setLoading(false); }
    };
    void refresh();
    const timer = window.setInterval(() => { if (!document.hidden && Date.now() > nextPoll) void refresh(); }, 5000);
    const visible = () => { if (!document.hidden) void refresh(); };
    document.addEventListener('visibilitychange', visible);
    return () => { cancelled = true; controller.abort(); window.clearInterval(timer); document.removeEventListener('visibilitychange', visible); };
  }, [selectedKey, revision, page, filter, kindFilter]);

  async function control(task: Task, action: string, extra: Record<string, unknown> = {}) {
    setBusy(true); setError(''); setNotice('');
    try {
      const updated = await post<Task>(`/tasks/${task.kind}/${task.id}/${action}`, { ...controlOptions(task.kind, action, nextRunLimit, useCurrent), ...extra });
      setDetail(updated); setRevision(value => value + 1);
      setNotice(updated.already_running ? '已有同类任务正在运行，已打开现有任务。' : action === 'pause' && task.kind !== 'generation' ? '已请求暂停；当前菜品处理完成后生效。' : '任务状态已更新。');
      navigate(`/tasks?kind=${updated.kind}&id=${encodeURIComponent(updated.id)}`);
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function consolidate() {
    setBusy(true); setConsolidating(true); setError(''); setNotice('');
    try {
      const result = await api<ConsolidationResult>('/tasks/consolidate', { method: 'POST' });
      setDetail(null); setRevision(value => value + 1);
      setNotice(`${result.groups ? `已整理 ${result.groups} 组任务，清理 ${result.removed_tasks} 条重复记录，补回 ${result.recovered_items} 个已成功的视频结果。` : '没有需要整理的重复生成任务。'}${result.skipped_groups ? `另有 ${result.skipped_groups} 组暂时保留，可稍后再整理。` : ''}`);
      navigate('/tasks');
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); setConsolidating(false); }
  }
  async function removeHistory(task: Task) {
    if (!window.confirm(`从任务历史中删除“${task.title}”记录？菜谱和生成结果会保留。`)) return;
    setBusy(true); setError('');
    try {
      await api(`/tasks/${encodeURIComponent(task.kind)}/${encodeURIComponent(task.id)}`, { method: 'DELETE' });
      setTasks(current => current.filter(item => item.kind !== task.kind || item.id !== task.id));
      setDetail(null); setNotice('任务记录已删除。'); navigate('/tasks'); setRevision(value => value + 1);
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function removeSelectedHistory() {
    const chosen = visible.filter(task => selectedTasks.has(`${task.kind}/${task.id}`) && removableStatuses.has(task.status));
    if (!chosen.length || !window.confirm(`从任务历史中删除选中的 ${chosen.length} 条记录？菜谱和生成结果会保留。`)) return;
    setBusy(true); setError('');
    let removed = 0;
    const failures: string[] = [];
    const failedKeys = new Set<string>();
    for (const task of chosen) {
      try {
        await api(`/tasks/${encodeURIComponent(task.kind)}/${encodeURIComponent(task.id)}`, { method: 'DELETE' });
        removed += 1;
      } catch (err) {
        failures.push(`${task.title}：${errorText(err)}`);
        failedKeys.add(`${task.kind}/${task.id}`);
      }
    }
    setSelectedTasks(new Set());
    setTasks(current => current.filter(task => !chosen.some(item => item.kind === task.kind && item.id === task.id) || failedKeys.has(`${task.kind}/${task.id}`)));
    setNotice(failures.length ? `已删除 ${removed} 条，${failures.length} 条未能删除。` : `已删除 ${removed} 条任务记录。`);
    if (failures.length) setError(failures.slice(0, 3).join('；'));
    setRevision(value => value + 1);
    setBusy(false);
  }
  async function create(createOnly = false) {
    setBusy(true); setError(''); setNotice('');
    try {
      const options: Record<string, unknown> = kind === 'frames'
        ? generateCover ? { backend: 'flux', generation_prompt: generationPrompt, generation_reference: generationReference, generation_auto_reference: generationReference, skip_confirmed: false, published_only: false } : { requirement, device, threads, coarse_limit: coarse, fine_limit: fine, keep_video: keepVideo, skip_confirmed: skipConfirmed,
            ...(frameModel.trim() ? { model: frameModel.trim() } : {}), ...(python.trim() ? { python_executable: python.trim() } : {}) }
        : { ...(provider ? { provider } : {}), ...(kind === 'dish-info' ? { web_search: webSearch } : {}),
            ...(kind === 'review' && reviewMode === 'reading' ? { reading: true } : {}),
            ...(kind === 'review' && reviewMode === 'final' ? { kitchen_finalize: true, check_images: checkImages, workers } : {}),
            ...(model.trim() && ['codex', 'openai'].includes(provider) ? { [provider === 'codex' ? 'codex_model' : 'openai_model']: model.trim() } : {}) };
      const task = await post<Task>('/tasks', { kind, ...queueOptions(kind, limit, runLimit, createOnly), only_pending: onlyPending, options, ...(recipeIds.length ? { recipe_ids: recipeIds } : {}) });
      setShowCreate(false); setDetail(task); setRevision(value => value + 1);
      setNotice(task.already_running ? '已有同类任务正在运行，本次没有创建新任务。' : task.total === 0 ? '当前范围没有需要处理的菜谱。可以调整范围或取消跳过有效结果。' : createOnly ? `已将 ${task.total} 条加入待执行列表，稍后可执行首批。` : `已将 ${task.total} 条加入列表并在后台执行首批，关闭页面后继续运行。`);
      navigate(`/tasks?kind=${task.kind}&id=${encodeURIComponent(task.id)}`);
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }
  const pages = Math.ceil(total / pageSize);
  const paging = <div className="adm-actions adm-history-pages">
    <span>共 {total.toLocaleString()} 条{pages > 1 && ` · 第 ${page + 1} / ${pages} 页`}</span>
    {pages > 1 && <><button disabled={page === 0 || busy} className="adm-btn small" onClick={() => changePage(page - 1)}>上一页</button>
      <button disabled={page + 1 >= pages || busy} className="adm-btn small" onClick={() => changePage(page + 1)}>下一页</button></>}
    <button disabled={busy} className="adm-text-button" onClick={() => setRevision(n => n + 1)}>刷新</button>
  </div>;
  const visible = tasks.filter(task => (kindFilter === 'all' || task.kind === kindFilter) && matchesTaskFilter(task, filter));
  const deletableVisible = visible.filter(task => removableStatuses.has(task.status));
  const selectedVisibleCount = deletableVisible.filter(task => selectedTasks.has(`${task.kind}/${task.id}`)).length;
  const visibleItems = detail?.items?.filter(item => itemFilter === 'all' || item.status === itemFilter || (itemFilter === 'unresolved' && item.needs_confirmation)) || [];

  return <div className="adm-page">
    <header className="adm-page-head"><div><p className="adm-eyebrow">有条不紊地准备每一道菜</p><h1>任务中心</h1><p className="adm-muted">运行中的任务每 5 秒更新，离开页面也会继续处理。</p></div>
      <div className="adm-actions"><button className="adm-btn secondary" onClick={() => navigate('/import')}>采集视频</button><button className="adm-btn primary" onClick={() => setShowCreate(value => !value)}>新建 AI 任务</button></div></header>
    {error && <div className="adm-error" role="alert">{error}<button className="adm-btn small" onClick={() => setRevision(value => value + 1)}>重试加载</button></div>}
    {notice && <div className="adm-notice" role="status">{notice}</div>}

    {showCreate && <form className="adm-panel adm-task-create" onSubmit={event => { event.preventDefault(); void create((event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'queue'); }}>
      <div className="adm-task-card-head"><h2>安排一项 AI 任务</h2><button type="button" className="adm-btn small" onClick={() => setShowCreate(false)}>收起</button></div>
      <p className="adm-muted">{recipeIds.length ? `已选择 ${recipeIds.length} 道菜谱。` : '审核覆盖菜谱库；选图与介绍默认处理可展示且已上架的菜谱。'}</p>
      <div className="adm-form-grid"><label className="adm-field">任务类型<select value={kind} onChange={event => setKind(event.target.value)}><option value="frames">AI 选取成品特写</option><option value="review">AI 审核与归类</option><option value="dish-info">补充菜品介绍</option></select></label>
        <label className="adm-field">加入列表数量（0 表示全部）<input type="number" min="0" max="10000" value={limit} onChange={event => setLimit(Number(event.target.value))} /></label>
        <label className="adm-field">本批执行数量（0 表示全部）<input type="number" min="0" max="10000" value={runLimit} onChange={event => setRunLimit(Number(event.target.value))} /></label></div>
      <p className="adm-muted">默认将当前范围全部加入列表，先执行 10 条；达到本批数量后自动暂停，其余条目保留待执行。可在任务详情调整下一批数量并继续。</p>
      <label className="adm-task-check"><input type="checkbox" checked={onlyPending} onChange={event => setOnlyPending(event.target.checked)} />跳过已有有效结果</label>
      {kind === 'review' && <>
        <label className="adm-field">处理方式<select value={reviewMode} onChange={e => setReviewMode(e.target.value)}>
          <option value="final">整理做法并检查能否照做</option><option value="audit">仅审核原稿</option><option value="reading">仅整理口播稿</option>
        </select></label>
        {reviewMode === "final" && <>
          <p className="adm-muted">逐道核对食材、调料和步骤，整理缺失的做法，证据充分的错误标记为 AI 已纠正。保留已有的有效结果、人工意见和家用版。</p>
          {!onlyPending && <p className="adm-notice">会再次检查仍有疑问的整理稿，已有有效的原稿审核和做菜判断保持不变。</p>}
          <label className="adm-task-check"><input type="checkbox" checked={checkImages} onChange={e => setCheckImages(e.target.checked)}/>用已配置的 Codex 核对步骤截图上的字幕</label>
          <small>只在需要整理新稿时附上本菜最多 6 张已有截图。其他服务按文字核对。没有依据的用量保留为空。</small>
          <label className="adm-field">同时处理<select value={workers} onChange={e => setWorkers(Number(e.target.value))}>
            {[1,2,3].map(n => <option key={n} value={n}>{n} 道</option>)}
          </select></label>
          <small>按菜谱分组，每道菜一次核对全部用料和步骤。实际同时调用模型的数量受设置中的“文本模型并发”限制。</small>
        </>}
        {reviewMode === 'reading' && <p className="adm-muted">从字幕提炼标题、用料与步骤，保留原稿和已有审核。{recipeIds.length ? '处理已选的菜谱。' : '自动筛选可见的口播稿和沿用视频标题的待确认内容。'}需先完成基础审核。</p>}</>}
      {kind === 'frames' ? <><label className="adm-field">封面任务模式<select value={generateCover ? 'generate' : 'select'} onChange={event => setGenerateCover(event.target.value === 'generate')}><option value="select">从视频或 PDF 选图</option><option value="generate">AI 生成示意封面</option></select></label>{generateCover ? <><label className="adm-field">画面风格与补充要求<textarea value={generationPrompt} maxLength={2000} required onChange={event => setGenerationPrompt(event.target.value)} /></label><label className="adm-task-check"><input type="checkbox" checked={generationReference} onChange={event => setGenerationReference(event.target.checked)} />优先使用当前封面作为参考图，无图时按提示词生成</label><p className="adm-notice">每道菜生成 1 张 1024×1024 示意图，自动结合菜名、食材和做法；为所有可展示菜品生成独立候选，保留人工确认的封面。结果需在封面审核中确认，不是实拍照片。</p><p className="adm-muted">A30 单次实测约 40–90 秒/道（含加载，仅供参考）。预计本批：{duration((runLimit || limit || recipeIds.length) * 90 || null)}；启动后按实际完成耗时更新剩余时间。</p></> : <><label className="adm-field">想选取什么画面<textarea value={requirement} required rows={2} onChange={event => setRequirement(event.target.value)} /></label>
        <label className="adm-task-check"><input type="checkbox" checked={skipConfirmed} onChange={event => setSkipConfirmed(event.target.checked)} />保留已人工确认的封面</label>
        <p className="adm-muted">生成的候选图会等待人工裁剪与确认；“无匹配画面”会单独记录。</p>
        <details><summary>视觉模型与采样设置</summary><div className="adm-form-grid"><label className="adm-field">本地视觉模型目录<input value={frameModel} placeholder="留空使用已配置模型" onChange={event => setFrameModel(event.target.value)} /></label><label className="adm-field">选帧 Python 解释器<input value={python} placeholder="留空使用独立选帧环境" onChange={event => setPython(event.target.value)} /></label><label className="adm-field">运行设备<select value={device} onChange={event => setDevice(event.target.value)}><option value="cpu">CPU</option><option value="cuda">CUDA</option></select></label><label className="adm-field">线程数<input type="number" min="1" value={threads} onChange={event => setThreads(Number(event.target.value))} /></label><label className="adm-field">粗筛候选帧数<input type="number" min="2" value={coarse} onChange={event => setCoarse(Number(event.target.value))} /></label><label className="adm-field">精筛候选帧数<input type="number" min="1" value={fine} onChange={event => setFine(Number(event.target.value))} /></label></div><label className="adm-task-check"><input type="checkbox" checked={keepVideo} onChange={event => setKeepVideo(event.target.checked)} />保留本次下载的视频，便于后续手工选图</label></details></>}</>
        : <><div className="adm-form-grid"><label className="adm-field">模型服务<select value={provider} onChange={event => setProvider(event.target.value)}><option value="">使用设置中的服务</option><option value="codex">Codex CLI</option><option value="opencode">OpenCode</option><option value="openai">OpenAI API</option><option value="local">本地命令</option></select></label>{['codex', 'openai'].includes(provider) && <label className="adm-field">模型名称<input value={model} placeholder="留空沿用设置" onChange={event => setModel(event.target.value)} /></label>}</div>
          {kind === 'dish-info' && <><label className="adm-task-check"><input type="checkbox" checked={webSearch} onChange={event => setWebSearch(event.target.checked)} />联网查找背景与起源</label><p className="adm-muted">联网结果保留出处和匹配提示；无法对应本菜时不补写背景。搜索失败仍会生成本菜简介。</p></>}</>}
      {kind === 'frames' && !generateCover && <FrameEstimate total={recipeIds.length ? (limit > 0 ? Math.min(limit, recipeIds.length) : recipeIds.length) : limit > 0 ? limit : null} runLimit={runLimit} coarse={coarse} fine={fine} />}
      <div className="adm-actions"><button type="submit" value="run" className="adm-btn primary" disabled={busy}>{busy ? '正在安排…' : '加入并执行首批'}</button><button type="submit" value="queue" className="adm-btn secondary" disabled={busy}>仅加入待执行列表</button></div>
    </form>}

    <div>{!selectedKey && <section aria-label="任务列表">
      <div className="adm-task-filters"><label className="adm-field">任务状态<select value={filter} onChange={event => { if (event.target.value !== filter) { setFilter(event.target.value); changePage(0); } }}><option value="all">全部任务</option><option value="active">进行中</option><option value="attention">需要处理</option><option value="pending">有待执行条目</option><option value="completed">已完成</option><option value="superseded">后续已解决</option></select></label><label className="adm-field">任务类型<select value={kindFilter} onChange={event => { if (event.target.value !== kindFilter) { setKindFilter(event.target.value); changePage(0); } }}><option value="all">所有类型</option>{Object.entries(kinds).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label><button className="adm-btn small" onClick={() => setRevision(value => value + 1)}>刷新</button><button className="adm-btn small" disabled={busy} onClick={() => void consolidate()}>{consolidating ? '正在整理…' : '整理重复任务'}</button></div>
      {paging}
      {deletableVisible.length > 0 && <div className="adm-actions adm-task-bulk"><label className="adm-task-check"><input type="checkbox" aria-label="全选当前可删除任务" checked={selectedVisibleCount === deletableVisible.length} onChange={event => setSelectedTasks(current => {
        const next = new Set(current);
        for (const task of deletableVisible) event.target.checked ? next.add(`${task.kind}/${task.id}`) : next.delete(`${task.kind}/${task.id}`);
        return next;
      })} />选择本页已结束任务（{selectedVisibleCount}/{deletableVisible.length}）</label><button className="adm-btn small" disabled={busy || selectedVisibleCount === 0} onClick={() => void removeSelectedHistory()}>删除选中记录</button></div>}
      <p className="adm-muted">“需要处理”跳过已有后续有效结果的旧任务。历史记录保留当时的失败原因。</p>
      {loading && !tasks.length ? <div className="adm-empty" role="status">正在读取任务…</div> : !visible.length ? <div className="adm-empty"><h3>{allTasks || filter !== 'all' ? '没有符合筛选的任务' : '厨房已经准备就绪'}</h3><p>{allTasks || filter !== 'all' ? '试试切换任务类型或状态。' : '导入一段烹饪视频，或给已有菜谱安排 AI 选图与审核。'}</p></div> :
        <div className="adm-task-list">{visible.map(task => <div className={`adm-task-row ${removableStatuses.has(task.status) ? 'selectable' : ''}`} key={`${task.kind}/${task.id}`}>{removableStatuses.has(task.status) && <input type="checkbox" aria-label={`选择任务 ${task.title}`} checked={selectedTasks.has(`${task.kind}/${task.id}`)} onChange={event => setSelectedTasks(current => {
          const next = new Set(current); const key = `${task.kind}/${task.id}`;
          if (event.target.checked) next.add(key); else next.delete(key);
          return next;
        })} />}<button key={`${task.kind}/${task.id}`} className={`adm-panel adm-task-card ${selectedKey === `${task.kind}/${task.id}` ? 'selected' : ''}`} onClick={() => navigate(`/tasks?kind=${task.kind}&id=${encodeURIComponent(task.id)}`)}>
          <div className="adm-task-card-head"><strong>{task.title}</strong><span className={`adm-badge ${task.failed ? 'danger' : task.status === 'completed' ? 'success' : activeStates.has(task.status) ? 'warning' : ''}`}>{statuses[task.status] || task.status}</span></div>
          <progress className="adm-progress" value={task.processed} max={task.total || 1} aria-label={`${task.title}进度`} />
          <div className="adm-task-card-head"><span>{task.processed} / {task.total} 条</span><span className="adm-muted">{Math.round(task.progress * 100)}%</span></div>
          {aiKinds.has(task.kind) && <p className="adm-muted">待执行 {task.pending ?? Math.max(0, task.total - task.processed)} · 本批已处理 {task.run_processed || 0}{task.run_limit ? ` / ${task.run_limit}` : ''}</p>}
          {!!task.resolved_later && <p className="adm-badge success">{task.superseded ? '后续已解决' : '部分已有后续成果'} · {task.resolved_later} 项</p>}
          {task.current && <p className="adm-task-current">正在处理：{task.current}</p>}
          <p className="adm-muted adm-task-counts">成功 {task.completed} · 失败 {task.failed} · 跳过 {task.skipped}{task.not_found ? ` · 无匹配 ${task.not_found}` : ''}{task.needs_review ? ` · 待确认 ${task.needs_review}` : ''}</p>
          <small className="adm-muted">{task.updated_at ? new Date(task.updated_at).toLocaleString('zh-CN') : task.id}</small>
        </button></div>)}</div>}
      {pages > 1 && paging}
    </section>}
      {selectedKey && <section className="adm-panel" aria-label="任务详情">
        <button className="adm-btn small" onClick={() => navigate('/tasks')}>返回任务列表</button>
        {detail && selectedKey === `${detail.kind}/${detail.id}` ? <>
        <div className="adm-task-card-head"><h2>{detail.title}</h2><span className="adm-badge">{statuses[detail.status] || detail.status}</span></div><p className="adm-muted">{detail.id}</p>
        {!!detail.resolved_later && <p className="adm-notice">有 {detail.resolved_later} 项已由后续任务完成。这里保留的是当时的结果。</p>}
        {['completed', 'completed_with_errors', 'failed', 'interrupted'].includes(detail.status) && <button className="adm-btn small" disabled={busy} onClick={() => void removeHistory(detail)}>删除任务记录</button>}
        <progress className="adm-progress" max={detail.total || 1} value={detail.processed} aria-label="所选任务进度" /><p>已处理 {detail.processed} / {detail.total} 条</p>
        {aiKinds.has(detail.kind) && <p>列表总量 {detail.total} · 待执行 {detail.pending ?? Math.max(0, detail.total - detail.processed)} · 本批已处理 {detail.run_processed || 0}{detail.run_limit ? ` / ${detail.run_limit}` : ''}</p>}
        {detail.pause_reason === 'retry_scope_completed' && <p className="adm-notice">本轮无匹配重试已结束，原待执行条目已保留。点击“执行下一批待办”可继续原列表。</p>}
        {detail.run_scope === 'not_found' && <p className="adm-muted">本轮仅重试无匹配项，不处理原待执行列表。</p>}
        {detail.kitchen && <div className="adm-notice">
          <strong>可照做 {detail.kitchen.ready} 道 · 仅供参考 {detail.kitchen.reference} 道</strong>
          <p>新增 AI 纠正 {detail.kitchen.corrected} 项 · 仍需核实 {detail.kitchen.pending} 道</p>
          <small>做菜判断与原稿审核分别统计，同一道菜可能同时有可用的整理稿和原稿疑问。</small>
          {!!detail.kitchen.pending && <button className="adm-text-button" onClick={() => navigate("/review?scope=pending")}>查看疑问 →</button>}
        </div>}
        {Boolean(detail.needs_review) && <p className="adm-notice">有 {detail.needs_review} 张 AI 候选待确认，请在对应菜谱的“审核工作台 → 成品图”查看原帧并决定是否裁剪使用。</p>}
        {detail.kind === 'full-refresh' && detail.steps && <ol className="adm-full-refresh-steps">{detail.steps.map((step, index) => {
          const key = step.key || ['generation', 'review', 'frames'][index];
          const kind = key === 'illustrations' ? 'frames' : key;
          const id = detail.children?.[key];
          return <li key={step.name}>{step.name} · {statuses[step.status] || step.status} {id && <button className="adm-btn small" onClick={() => navigate(taskPath({ kind, id }))}>查看{step.name}详情</button>}</li>;
        })}</ol>}
        {detail.kind === 'full-refresh' && <p className="adm-muted">封面候选生成后需要在审核工作台人工确认，确认后重新索引会更新点餐数据库。</p>}
        {detail.pause_reason === 'batch_limit' && <p className="adm-notice">本批数量已完成，其余条目保留待执行。调整下批执行数量后，可继续处理。</p>}
        <div className="adm-task-time"><div><span className="adm-muted">已用时间</span><strong>{duration(detail.elapsed_seconds)}</strong></div><div><span className="adm-muted">{executionLabels?.eta}</span><strong>{duration(detail.eta_seconds)}</strong></div></div>
        {detail.current && <p className="adm-task-current">当前：{detail.current}</p>}
        {detail.current_progress && <div className="adm-notice">{Object.entries(detail.current_progress).filter(([, value]) => ['string', 'number'].includes(typeof value)).map(([key, value]) => <span key={key} className="adm-task-stage">{({ stage: '阶段', phase: '阶段', completed: '已完成', total: '总数', current: '当前', message: '状态', coarse: '粗筛', fine: '精筛' } as Record<string, string>)[key] || key}：{String(value)} </span>)}</div>}
        {detail.error && <p className="adm-error">{detail.error}</p>}
        {aiKinds.has(detail.kind) && (detail.can_resume || detail.can_retry || detail.can_retry_not_found) && <label className="adm-field">下批执行数量（0 表示全部）<input type="number" min="0" max="10000" step="1" value={nextRunLimit} onChange={event => setNextRun({ key: selectedKey, value: Number(event.target.value) })} /></label>}
        {(detail.can_pause || detail.can_resume || detail.can_retry || detail.can_retry_not_found || detail.can_generate_recipe) && <div className="adm-actions">
          {detail.can_pause && <button className="adm-btn secondary" disabled={busy} onClick={() => void control(detail, 'pause')}>{detail.kind === 'generation' ? '立即暂停' : '完成当前条后暂停'}</button>}
          {detail.can_resume && <button className="adm-btn primary" disabled={busy || Boolean(invalidRunLimit)} onClick={() => void control(detail, 'resume')}>{aiKinds.has(detail.kind) ? '执行下一批待办' : '继续未完成'}</button>}
          {detail.can_retry && <button className="adm-btn secondary" disabled={busy || Boolean(invalidRunLimit)} onClick={() => void control(detail, 'retry')}>{executionLabels?.retry}</button>}
          {detail.kind === 'frames' && detail.can_retry_not_found && <button className="adm-btn secondary" disabled={busy || Boolean(invalidRunLimit)} onClick={() => void control(detail, 'retry-not-found')}>重试无匹配（{detail.not_found || 0}）</button>}
          {detail.can_generate_recipe && <button className="adm-btn primary" disabled={busy} onClick={() => void control(detail, 'resume', { target_stage: 'recipe' })}>继续生成完整菜谱</button>}
        </div>}
        {detail.kind === 'frames' && detail.can_retry_not_found && <p className="adm-muted">“重试无匹配”仅重选没有候选的条目，按下批数量执行；原待执行条目和待人工确认的图片保持不动。</p>}
        {detail.can_retry && executionLabels?.retryHint && <p className="adm-muted">{executionLabels.retryHint}</p>}
        {(detail.can_resume || detail.can_retry || detail.can_retry_not_found) && !['creators', 'settings'].includes(detail.kind) && <label className="adm-task-check"><input type="checkbox" checked={useCurrent} onChange={event => setUseCurrent(event.target.checked)} />续跑使用当前设置（默认沿用原任务）</label>}
        {detail.result?.url && <a className="adm-btn primary" href={detail.result.url} download>下载{detail.result.name || '结果'}</a>}
        <details open={Boolean(detail.failed)}><summary>{detail.kind === 'generation' ? '视频最终结果' : '逐条结果与错误'}（{detail.items?.length || 0}）</summary>{aiKinds.has(detail.kind) && <label className="adm-field">条目状态<select value={itemFilter} onChange={event => setItemFilter(event.target.value)}><option value="all">全部条目</option><option value="pending">待执行</option><option value="failed">失败</option>{detail.kitchen && <option value="unresolved">仍需核实</option>}{detail.kind === 'frames' && <><option value="not_found">无匹配</option><option value="needs_review">候选待确认</option></>}</select></label>}<div className="adm-task-results">{(aiKinds.has(detail.kind) ? visibleItems : detail.items)?.map((item, index) => <div key={index} className="adm-task-result"><strong>{String(item.folder || item.url || item.id || `条目 ${index + 1}`)}</strong><span className="adm-badge">{statuses[String(item.status)] || String(item.status)}</span>{detail.kitchen && item.status === "completed" && <p>
            {item.cooking_verdict === "ready" ? "可照做" : item.cooking_verdict === "reference" ? "仅供参考" : "未评估做法"}
            {Boolean(item.has_reading) && " · 已有整理稿"}
            {Boolean(item.source_captions) && " · 附 " + String(item.source_captions) + " 条画面字幕"}
            {Array.isArray(item.corrected_items) && item.corrected_items.length > 0 && " · AI 已纠正 " + item.corrected_items.length + " 项"}
            {Boolean(item.needs_confirmation) && " · 仍需核实"} {String(item.cooking_reason || "")}
          </p>}{Boolean(item.error) && <p className="adm-error">{String(item.error)}</p>}{detail.kind === 'generation' && <GenerationDishes item={item} />}{detail.kind === 'review' && Boolean(item.source_review) && <SourceDecision key={detail.id + String(item.folder) + String((item.source_review as SourceReview).revision)} task={detail.id} review={item.source_review as SourceReview} />}{Array.isArray(item.warnings) && item.warnings.length > 0 && <p className="adm-notice">{item.warnings.join('；')}</p>}{item.complete === false && <p className="adm-notice">该 UP 主链接可能未抓取完整，请检查日志后重新更新。</p>}</div>)}</div></details>
        {(detail.log?.trim() || detail.status !== 'completed') && <details><summary>运行日志</summary><pre className="adm-task-log">{detail.log || '暂无日志。任务执行后会在这里显示。'}</pre></details>}
        <details><summary>本次参数</summary><pre className="adm-task-log">{JSON.stringify(detail.options || {}, null, 2)}</pre></details>
      </> : !error && <p role="status">正在读取任务详情…</p>}</section>}
    </div>
  </div>;
}
