import { useEffect, useRef, useState } from 'react';
import { api, errorMessage, post, safeUrl, taskPath } from './api';
import type { PageProps, RecipeDetail, RecipeSummary, ReviewState, TaskSummary } from './types';
import { EvidencePanel } from './ReviewEvidence';
import { CorrectionDetails, currentEvidence, ReviewHistory, sections, type HistoryEntry } from './ReviewCorrections';
import { EvidenceText, hasPlaybackLink, noteReference, TimeLink, TranscriptNotes } from '../RecipeContent';
import { CookingAssessment, cookingScopes } from './CookingAssessment';
import './review.css';

type Candidate = { id: string; url: string; label: string; timestamp?: number | null; candidate_revision?: string };
const classes = { recipe: '菜谱', technique: '烹饪技巧', non_recipe: '非菜谱', uncertain: '待确认' };
const attention = new Map([
  ['invalid', '缺少有效审核'],
  ['classification', '分类待核'],
  ['missing', '菜谱缺同目录字幕'],
  ['original', '仅有原稿步骤'],
  ['questions', '整理稿有附注'],
  ['reading', '整理稿无附注'],
]);

const contentScope = (scope: string) => scope === 'corrected' || attention.has(scope) || cookingScopes.has(scope);

export function queueQuery(tab: string, scope: string, search: string, page: number) {
  const cover = tab === 'cover';
  const visibleOnly = cover ? ['pending', 'reviewed', 'flagged'].includes(scope) : cookingScopes.has(scope);
  const visibility = scope === 'hidden' ? 'hidden' : visibleOnly ? 'visible' : 'all';
  const query = new URLSearchParams({ visibility, q: search, page: String(page), page_size: '20' });
  if (['pending', 'confirmed', 'reviewed', 'unconfirmed'].includes(scope) || (cover ? scope === 'flagged' : contentScope(scope))) {
    query.set(cover ? 'cover_status' : 'review_status', scope);
  }
  return query;
}

export function CoverAssessment({ assessment }: { assessment?: ReviewState['cover_review'] }) {
  if (!assessment) return null;
  return <div className="adm-notice">
    <strong>{assessment.verdict === 'matched' ? 'AI 已核图' : 'AI 建议复核'} · {assessment.title}</strong>
    <p>{assessment.reason}</p>
    <span>{assessment.source_kind === 'ai_generated' ? 'AI 生成示意图，非实拍' : '自动选帧'} · 未经人工确认</span>
  </div>;
}

export function reviewStatus(review: ReviewState, corrected: number, verified = 0) {
  if (review.manual_completed) return '已人工确认';
  const status = [corrected && `AI 已纠正 ${corrected} 项`, verified && `AI 已核实 ${verified} 项`].filter(Boolean);
  if (status.length) return [...status, review.needs_confirmation ? '仍有内容待核实' : '未人工确认'].join(' · ');
  return review.needs_confirmation || !review.ai_valid ? '待核实内容' : 'AI 审核无未决项 · 未人工确认';
}

export function ReviewAssessment({ review, issues, points }: { review: ReviewState; issues: number; points?: string[] }) {
  const initial = review.ai_review;
  if (!initial || !review.ai_valid) return null;
  const classification = (value?: string) => classes[value as keyof typeof classes] || classes.uncertain;
  const pending = !review.manual_completed && review.needs_confirmation;
  const clips = pending ? points?.filter(hasPlaybackLink) : undefined;
  const status = review.manual_completed ? '已人工确认' : !pending ? '当前无待核实内容'
    : issues ? `待核实 ${issues} 项` : '分类或来源依据待核实';
  return <div className="adm-ai-reason adm-review-assessment">
    <strong>当前分类 · {classification(review.classification)} · {status}</strong>
    {!!clips?.length && <details open>
      <summary>整理稿中的原片片段（{clips.length} 条说明）</summary>
      {clips.map((text, index) => <p key={index}><EvidenceText text={text}/></p>)}
    </details>}
    <details open={!!pending && !issues}>
      <summary>原稿初审 · {classification(initial.classification)}{initial.confidence != null && ` · ${Math.round(initial.confidence * 100)}%`}</summary>
      {initial.reason && <p><EvidenceText text={initial.reason}/></p>}
    </details>
  </div>;
}

export function QueueStatus({ item }: { item: RecipeSummary }) {
  const confirmed = item.review_status === 'confirmed';
  const pending = item.review_status === 'needs_review';
  const corrected = !confirmed && (item.review_status === 'ai_corrected' || !!item.ai_corrected_count);
  return <>
    {confirmed && <small>已人工确认</small>}
    {corrected && <small className="adm-corrected-label">AI 已纠正{!!item.ai_corrected_count && ` ${item.ai_corrected_count} 项`}</small>}
    {!corrected && item.review_status === 'reviewed' && <small>AI 审核无未决项</small>}
    {pending && <small className="adm-pending-label">
      待核实{item.review_issues ? ` ${item.review_issues} 项` : ''}{item.review_focus && ` · ${attention.get(item.review_focus) || '核对来源'}`}
    </small>}
    <CookingAssessment assessment={item.cooking_review} compact/>
  </>;
}

export function aiFrameCandidates(frame: RecipeDetail['frame_candidate']): Candidate[] {
  if (!frame || !['ok', 'needs_review'].includes(String(frame.status)) || !frame.url) return [];
  return [{ id: 'ai', url: String(frame.url), label: frame.source_type === 'generated' ? 'AI 生成示意图 · 非实拍' : frame.status === 'needs_review' ? 'AI 候选 · 待确认' : 'AI 成品特写',
    timestamp: frame.timestamp == null ? null : Number(frame.timestamp), candidate_revision: String(frame.candidate_revision) }];
}

export function reviewItems(data: RecipeDetail, review: ReviewState) {
  const checks = new Map(review.ai_review?.item_checks?.map(item => [item.id, item]));
  const pending = data.pending_item_ids && new Set(data.pending_item_ids);
  const corrections = currentEvidence(review, 'ai_corrections');
  const verifications = currentEvidence(review, 'ai_verifications');
  return Object.entries(sections).flatMap(([section, label]) => {
    const items = data.recipe[section];
    if (!Array.isArray(items)) return [];
    return items.map((item, index) => {
      const id = `${section}:${index}`;
      const decision = review.item_decisions?.[id];
      const ai = review.ai_valid === false ? undefined : checks.get(id);
      const correction = corrections[id];
      const verification = verifications[id];
      const step = section === 'steps';
      const original = typeof item === 'string' ? item : (step
        ? [item?.action, item?.heat, item?.duration, item?.tips]
        : [item?.stage, item?.name, item?.amount, item?.note]).filter(Boolean).join(' · ');
      return {
        section, id, original, title: `${label} ${index + 1}${step && item?.title ? ' · ' + item.title : ''}`,
        start: step ? item?.start_time : item?.source_time,
        issue: !review.manual_completed && review.needs_confirmation !== false && !correction && !verification &&
          (pending ? pending.has(id) : (decision?.verdict || ai?.verdict) === 'needs_review'),
        reason: ai?.reason, verdict: ai?.verdict, decision, correction, verification,
      };
    });
  });
}

type ItemRow = ReturnType<typeof reviewItems>[number];
type RowFilter = 'all' | 'pending' | 'corrected' | 'verified';

export function itemFilter(scope: string, preference: RowFilter | null, issues: number, corrected: number, verified = 0): RowFilter {
  const filter = preference ?? (attention.has(scope) ? 'pending' : scope);
  if (filter === 'pending' && (issues || corrected || verified)) return 'pending';
  if (filter === 'corrected' && corrected) return 'corrected';
  if (filter === 'verified' && verified) return 'verified';
  return 'all';
}

export function ItemCheck({ id, title, original, start, reason, verdict, decision, correction, verification, issue, data, save, disabled }: ItemRow & {
  data: RecipeDetail; save: (body: Record<string, unknown>) => Promise<void>; disabled: boolean;
}) {
  const [comment, setComment] = useState(decision?.comment || '');
  const [quote, setQuote] = useState(decision?.evidence?.map(item => item.text).join('\n') || '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function confirm(verdict: string) {
    setBusy(true); setError('');
    try { await save({ action: 'item', item_id: id, verdict, comment, evidence: quote.trim() ? [{ text: quote.trim() }] : [] }); }
    catch (error) { setError(errorMessage(error)); } finally { setBusy(false); }
  }
  const confirmed = decision?.verdict === 'supported';
  const label = confirmed ? '人工已核实' : issue ? '待核实' : correction ? 'AI 已纠正' : verification ? 'AI 已核实'
    : verdict === 'supported' ? '原稿有依据' : '尚未审核';
  return <article className="adm-check-item">
    <div className="adm-check-title">
      <strong>{title}</strong>
      <span className={`adm-badge ${confirmed ? 'success' : issue ? 'warning' : correction ? 'corrected' : verification ? 'verified' : ''}`}>{label}</span>
    </div>
    {correction && <CorrectionDetails correction={correction} data={data}/>}
    {verification && <CorrectionDetails correction={verification} data={data} verified/>}
    {issue && typeof start === 'number' && Number.isFinite(start) && start >= 0 &&
      <p className="adm-muted">原稿标注时间 · <TimeLink source={data.recipe.source_url} start={start} precise/></p>}
    <p>{(correction || verification) && <strong>原稿 · </strong>}{original}</p>
    {reason && <p className={`adm-ai-reason ${issue ? 'adm-ai-question' : ''}`}>
      <strong>原稿初审 · {verdict === 'supported' ? '有依据' : '建议复核'}</strong> · <EvidenceText text={reason}/>
    </p>}
    {decision?.comment && <p className="adm-muted">人工意见 · {decision.comment}</p>}
    <details>
      <summary>填写人工核对依据</summary>
      <label className="adm-field">字幕原文引用<textarea value={quote} onChange={event => setQuote(event.target.value)}
        placeholder="从原始字幕复制连续原文，保存时会核查引用" rows={2}/></label>
      <label className="adm-field">人工核对说明<textarea value={comment} onChange={event => setComment(event.target.value)}
        placeholder="记录对照原片核实的用量或仍有疑问的地方" rows={2}/></label>
    </details>
    {error && <div className="adm-error" role="alert">{error}</div>}
    <div className="adm-actions">
      <button className="adm-btn small" disabled={disabled || busy || (!quote.trim() && !comment.trim())}
        onClick={() => void confirm('supported')}>确认原稿有依据</button>
      <button className="adm-btn small secondary" disabled={disabled || busy}
        onClick={() => void confirm('needs_review')}>{correction ? '不同意纠正，标记待核实' : verification ? '不同意核实结果，标记待核实' : '标记待核实'}</button>
    </div>
  </article>;
}

function CropEditor({ candidate, busy, save }: { candidate: Candidate; busy: boolean; save: (crop: Record<string, number>) => void }) {
  const [size, setSize] = useState({ width: 0, height: 0 });
  const [zoom, setZoom] = useState(1); const [x, setX] = useState(50); const [y, setY] = useState(50);
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  useEffect(() => { setSize({ width: 0, height: 0 }); setZoom(1); setX(50); setY(50); }, [candidate.id]);
  const width = Math.floor(Math.min(size.width, size.height * 4 / 3) / zoom);
  const height = Math.floor(width * 3 / 4);
  const left = Math.round((size.width - width) * x / 100), top = Math.round((size.height - height) * y / 100);
  return <div className="adm-crop-editor"><div className="adm-crop-source" onPointerDown={event => { if (!size.width) return; event.currentTarget.setPointerCapture(event.pointerId); drag.current = { x: event.clientX, y: event.clientY, left: x, top: y }; }} onPointerUp={() => { drag.current = null; }} onPointerCancel={() => { drag.current = null; }} onPointerMove={event => {
    if (!drag.current) return; const rect = event.currentTarget.getBoundingClientRect();
    const dx = (event.clientX - drag.current.x) * size.width / rect.width;
    const dy = (event.clientY - drag.current.y) * size.height / rect.height;
    if (size.width > width) setX(Math.max(0, Math.min(100, drag.current.left + dx / (size.width - width) * 100)));
    if (size.height > height) setY(Math.max(0, Math.min(100, drag.current.top + dy / (size.height - height) * 100)));
  }}><img src={candidate.url} alt={`裁剪${candidate.label}`} draggable={false} onLoad={event => setSize({ width: event.currentTarget.naturalWidth, height: event.currentTarget.naturalHeight })}/>{size.width > 0 && <div className="adm-crop-box" style={{ left: `${left / size.width * 100}%`, top: `${top / size.height * 100}%`, width: `${width / size.width * 100}%`, height: `${height / size.height * 100}%` }}><span>拖动调整位置 · 4:3</span></div>}</div><div className="adm-form-grid"><label className="adm-field">裁剪缩放<input type="range" min="1" max="4" step="0.05" value={zoom} onChange={event => setZoom(Number(event.target.value))}/></label><label className="adm-field">水平位置<input type="range" min="0" max="100" value={x} onChange={event => setX(Number(event.target.value))}/></label><label className="adm-field">垂直位置<input type="range" min="0" max="100" value={y} onChange={event => setY(Number(event.target.value))}/></label></div><p className="adm-muted">{size.width ? `${size.width} × ${size.height} 原图 · 裁剪后 ${width} × ${height}` : '正在加载原图…'} · 确认后更新点餐封面。</p><button className="adm-btn primary" disabled={busy || !size.width || !height} onClick={() => save({ left, top, width, height })}>{busy ? '正在保存…' : '确认裁剪并设为封面'}</button></div>;
}

export default function ReviewPage({ navigate }: PageProps) {
  const params = new URLSearchParams(window.location.search), selectedId = params.get('id') || '';
  const [scope, setScope] = useState(params.get('scope') || 'pending'); const [search, setSearch] = useState(params.get('q') || ''); const [page, setPage] = useState(Math.max(1, Number(params.get('page')) || 1));
  const currentId = useRef(selectedId); currentId.current = selectedId;
  useEffect(() => { const restore = () => { setRowFilter(null); const query = new URLSearchParams(window.location.search); setScope(query.get('scope') || 'pending'); setSearch(query.get('q') || ''); setPage(Math.max(1, Number(query.get('page')) || 1)); }; window.addEventListener('popstate', restore); return () => window.removeEventListener('popstate', restore); }, []);
  const [queue, setQueue] = useState<{ items: RecipeSummary[]; total: number }>({ items: [], total: 0 });
  const [data, setData] = useState<RecipeDetail | null>(null); const tab = params.get('tab') || 'content';
  const [error, setError] = useState(''); const [notice, setNotice] = useState(''); const [busy, setBusy] = useState(false);
  const [syncWarning, setSyncWarning] = useState('');
  const [loading, setLoading] = useState(false); const [revisionKey, setRevisionKey] = useState(0);
  const [classification, setClassification] = useState('uncertain'); const [comment, setComment] = useState(''); const [rowFilter, setRowFilter] = useState<RowFilter | null>(null);
  const [extras, setExtras] = useState<Candidate[]>([]); const [candidate, setCandidate] = useState<Candidate | null>(null); const [timestamp, setTimestamp] = useState(0);
  const [history, setHistory] = useState<HistoryEntry[]>([]);
  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    query.set('scope', scope); if (search) query.set('q', search); else query.delete('q');
    query.set('page', String(page));
    window.history.replaceState({}, '', `/admin/review?${query}`);
  }, [scope, search, page]);
  useEffect(() => {
    const controller = new AbortController(); const timer = window.setTimeout(() => {
      const query = queueQuery(tab, scope, search, page);
      api<typeof queue>(`/recipes?${query}`, { signal: controller.signal }).then(setQueue).catch(error => { if (error.name !== 'AbortError') setError(errorMessage(error)); });
    }, 180); return () => { clearTimeout(timer); controller.abort(); };
  }, [scope, search, page, revisionKey, tab]);
  useEffect(() => {
    if (!selectedId) { setData(null); return; }
    const controller = new AbortController(); setLoading(true); setError(''); setSyncWarning(''); setData(null); setCandidate(null); setExtras([]); setHistory([]); setComment(''); setRowFilter(null);
    api<RecipeDetail>(`/recipes/${encodeURIComponent(selectedId)}`, { signal: controller.signal }).then(value => {
      setData(value); setClassification(String(value.review?.classification || 'uncertain'));
      setComment(value.review?.record?.classification_override_comment || '');
    }).catch(error => { if (error.name !== 'AbortError') setError(errorMessage(error)); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [selectedId]);
  useEffect(() => {
    if (!selectedId) return;
    const controller = new AbortController();
    if (tab === 'cover') api<{ items: (Candidate & { source_kind?: string })[] }>(`/recipes/${encodeURIComponent(selectedId)}/cover-candidates`, { signal: controller.signal }).then(result => setExtras(result.items.map(item => ({ ...item, id: `candidate-${item.id}` })))) .catch(error => { if (error.name !== 'AbortError') setError(errorMessage(error)); });
    if (tab === 'history') api<{ items: HistoryEntry[] }>(`/recipes/${encodeURIComponent(selectedId)}/review-history`, { signal: controller.signal }).then(result => setHistory(result.items)).catch(error => { if (error.name !== 'AbortError') setError(errorMessage(error)); });
    return () => controller.abort();
  }, [selectedId, tab, revisionKey]);
  const review = data?.review || {};
  async function refresh() { if (!selectedId) return; const value = await api<RecipeDetail>(`/recipes/${encodeURIComponent(selectedId)}`); if (currentId.current === selectedId && value.id === selectedId) setData(value); setRevisionKey(key => key + 1); }
  async function saveReview(body: Record<string, unknown>) {
    const result = await post<{ sync_warning?: string }>('/recipes/' + encodeURIComponent(selectedId) + '/review', { ...body, content_fingerprint: review.content_fingerprint });
    let warning = result.sync_warning || '';
    try { await refresh(); } catch { warning += '核对意见已保存，页面刷新失败，请稍后刷新查看。'; }
    if (currentId.current === selectedId) { setNotice('核对意见已保存'); setSyncWarning(warning); }
  }
  async function saveCover(source: string, crop?: Record<string, number>, candidateRevision?: string) {
    if (!data) return;
    const result = await post<RecipeDetail>('/recipes/' + encodeURIComponent(selectedId) + '/cover', { revision: data.revision, source, crop, candidate_revision: candidateRevision });
    if (currentId.current === selectedId) {
      setData(result); setCandidate(null); setSyncWarning(result.sync_warning || '');
      setNotice(source === 'unavailable' ? '已标记暂无合适图片' : '封面已确认，点餐菜单会自动更新');
    }
    setRevisionKey(key => key + 1);
  }
  async function perform(action: () => Promise<void>) { setBusy(true); setError(''); setNotice(''); try { await action(); } catch (error) { setError(errorMessage(error)); } finally { setBusy(false); } }
  function open(id: string) { setNotice(''); const query = new URLSearchParams(window.location.search); query.set('id', id); query.set('tab', tab); navigate(`/review?${query}`); }
  async function start(kind: string) { const result = await post<TaskSummary>('/tasks', { kind, recipe_ids: [selectedId], limit: 1, only_pending: false, options: kind === 'frames' ? { skip_confirmed: false } : {} }); navigate(taskPath(result)); }
  async function capture(exact: boolean) { await post(`/recipes/${encodeURIComponent(selectedId)}/cover-candidates`, { timestamp: exact ? timestamp : null }); setRevisionKey(key => key + 1); setNotice('视频候选已准备好，请选择并裁剪'); }
  async function upload(file?: File) {
    if (!file) return; if (file.size > 10 * 1024 * 1024) { setError('图片不能超过 10 MB'); return; }
    const content = await new Promise<string>((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result).split(',')[1]); reader.onerror = reject; reader.readAsDataURL(file); });
    await post(`/recipes/${encodeURIComponent(selectedId)}/cover-upload`, { content }); setRevisionKey(key => key + 1); setNotice('照片已上传，选择后可裁剪');
  }
  const candidates: Candidate[] = [...(data?.cover_url ? [{ id: 'cover', url: data.cover_url, label: '当前封面' }] : []), ...aiFrameCandidates(data?.frame_candidate), ...(data?.step_images || []).map(item => ({ id: `step-${item.index}`, url: item.url, label: `第 ${item.index + 1} 步图片` })), ...extras];
  const rows = data ? reviewItems(data, review) : [];
  const issueCount = rows.filter(row => row.issue).length;
  const correctedCount = rows.filter(row => row.correction).length;
  const verifiedCount = rows.filter(row => row.verification).length;
  const manualCount = rows.filter(row => row.decision?.verdict === 'supported').length;
  const canComplete = review.classification === 'recipe' ? rows.length > 0 && manualCount === rows.length
    : review.classification === 'technique' || review.classification === 'non_recipe';
  const filter = itemFilter(scope, rowFilter, issueCount, correctedCount, verifiedCount);
  const visible = (row: ItemRow) => filter === 'all' || (filter === 'pending' ? row.issue : filter === 'verified' ? !!row.verification : !!row.correction);
  const source = safeUrl(data?.recipe.source_url);
  return <div className="adm-page"><div className="adm-page-head"><div><h1>审核与证据</h1><p className="adm-muted">平时只需查看最终版。这里保留原文、疑问和历史决定。</p></div><button className="adm-btn secondary" onClick={() => navigate('/tasks?create=review&mode=final')}>交给 AI 整理</button></div>{error && <div className="adm-error" role="alert">{error}<button className="adm-btn small" onClick={() => void perform(refresh)}>刷新内容</button></div>}{notice && <div className="adm-notice" role="status">{notice}</div>}{syncWarning && <div className="adm-notice" role="status">{syncWarning}</div>}
    <div className="adm-review-layout"><aside className="adm-panel adm-review-queue"><label className="adm-field">查找菜谱<input value={search} onChange={event => { setSearch(event.target.value); setPage(1); }} placeholder="菜名、UP 主、食材"/></label><label className="adm-field">审核范围<select value={scope} onChange={event => { setScope(event.target.value); setPage(1); setRowFilter(null); }}><option value="pending">{tab === 'cover' ? '待确认封面' : '待核实内容'}</option>
      {tab !== 'cover' && <option value="corrected">AI 已纠正（含部分纠正）</option>}
      {tab !== 'cover' && <optgroup label="按 AI 做菜判断筛选">
        {Array.from(cookingScopes, ([value, label]) => <option key={value} value={value}>{label}</option>)}
      </optgroup>}
      {tab !== 'cover' && <optgroup label="按待核内容筛选">
        {Array.from(attention, ([value, label]) => <option key={value} value={value}>{label}</option>)}
      </optgroup>}
      <option value="reviewed">{tab === 'cover' ? 'AI 已核图' : 'AI 审核无未决项（不含纠正）'}</option>
      {tab === 'cover' && <option value="flagged">AI 建议复核</option>}
      <option value="unconfirmed">全部未人工确认</option><option value="all">全部内容</option><option value="hidden">已隐藏</option><option value="confirmed">已人工确认</option></select></label><p className="adm-muted">共 {queue.total} 条</p><div className="adm-review-queue-items">{queue.items.map(item => <button key={item.id} className={`adm-review-row ${item.id === selectedId ? 'active' : ''}`} disabled={busy} onClick={() => open(item.id)}>{item.cover_url ? <img src={item.cover_url} alt="" loading="lazy"/> : <span className="adm-review-thumb">菜</span>}<span><strong>{item.title}</strong><small>{item.creator_name || item.category}{item.hidden ? ' · 已隐藏' : ''}</small>
        {tab !== 'cover' && <QueueStatus item={item}/>}
</span></button>)}</div>{!queue.total && <p className="adm-muted">当前范围没有菜谱。</p>}<div className="adm-actions"><button className="adm-btn small" disabled={page === 1} onClick={() => setPage(page - 1)}>上一页</button><span>{page}</span><button className="adm-btn small" disabled={page * 20 >= queue.total} onClick={() => setPage(page + 1)}>下一页</button></div></aside>
    <section className="adm-review-main">{loading ? <div className="adm-empty" role="status">正在读取菜谱与审核记录…</div> : !data || data.id !== selectedId ? <div className="adm-empty"><h2>选一道菜，开始核对</h2><p>从左侧选择内容，查看来源依据或确认封面。</p>{queue.items[0] && <button className="adm-btn primary" onClick={() => open(queue.items[0].id)}>开始第一条</button>}</div> : <><div className="adm-panel adm-review-heading"><div><h2>{data.reading_recipe?.title || data.recipe.title}</h2>
      {data.reading_recipe && data.reading_recipe.title !== data.recipe.title && <p className="adm-muted">原稿名 · {data.recipe.title}</p>}<p className="adm-muted">{data.recipe.creator_name || data.recipe.uploader || '未知作者'} · {reviewStatus(review, correctedCount, verifiedCount)}</p></div><div className="adm-actions"><button className="adm-btn small" onClick={() => navigate(`/recipes/${encodeURIComponent(selectedId)}`)}>查看最终版</button>
        <button className="adm-btn small primary" disabled={busy} onClick={() => navigate(`/tasks?create=review&mode=final&recipe_ids=${encodeURIComponent(selectedId)}`)}>交给 AI 整理</button>{source && <a className="adm-btn small" href={source} target="_blank" rel="noreferrer">原视频 ↗</a>}</div></div><div className="adm-tabs" role="tablist" aria-label="审核内容">{[['content', '内容与证据'], ['cover', '成品图'], ['history', '审核历史']].map(([key, title]) => <button key={key} role="tab" aria-selected={tab === key} className={tab === key ? 'active' : ''} onClick={() => { const query = new URLSearchParams(window.location.search); query.set('id', selectedId); query.set('tab', key); if ((key !== 'cover' && scope === 'flagged') || (key === 'cover' && contentScope(scope))) { query.set('scope', 'pending'); setScope('pending'); }
      query.set('page', '1'); setPage(1); setRowFilter(null); navigate(`/review?${query}`); }}>{title}</button>)}</div>
    {tab === 'content' && <CookingAssessment assessment={data.cooking_review} reading={!!data.reading_recipe}/>}
    {tab === 'content' && <><div className="adm-panel"><div className="adm-actions"><h3>内容分类与展示</h3><button className="adm-btn small secondary" disabled={busy} onClick={() => void perform(() => start('review'))}>AI 重新审核</button></div>{!review.ai_valid && <p className="adm-notice">{review.ai_invalid_reason || '尚无有效 AI 审核，可先人工核对或启动 AI 审核。'}</p>}
      <ReviewAssessment review={review} issues={issueCount} points={data.reading_recipe?.uncertain_points}/>
      <p className="adm-muted">{data.visibility?.reason}</p>
      <details className="adm-evidence-fold"><summary>手动改分类或展示范围</summary><div className="adm-form-grid"><label className="adm-field">人工分类<select value={classification} onChange={event => setClassification(event.target.value)}>{Object.entries(classes).map(([key, title]) => <option value={key} key={key}>{title}</option>)}</select></label><label className="adm-field">分类依据<input value={comment} onChange={event => setComment(event.target.value)} placeholder="填写核对依据或保留疑问"/></label></div><div className="adm-actions"><button className="adm-btn primary small" disabled={busy} onClick={() => void perform(() => saveReview({ action: 'classification', classification, comment }))}>保存分类</button><button className="adm-btn small" disabled={busy} onClick={() => void perform(() => saveReview({ action: 'visibility', visibility: data.visibility?.hidden ? 'visible' : 'hidden' }))}>{data.visibility?.hidden ? '人工恢复展示' : '人工隐藏内容'}</button><button className="adm-btn small secondary" disabled={busy || !review.record?.visibility_override} onClick={() => void perform(() => saveReview({ action: 'visibility', visibility: null }))}>清除展示覆盖</button></div></details></div><div className="adm-evidence-layout">
      <div>
        <div className="adm-actions adm-issue-filter">
          <strong>原稿共 {rows.length} 项{manualCount > 0 && ` · 人工已核实 ${manualCount} 项`}</strong>
          {(issueCount > 0 || correctedCount > 0 || verifiedCount > 0) && <div className="adm-actions" role="group" aria-label="筛选原稿条目">
            <button className="adm-btn small secondary" aria-pressed={filter === 'all'}
              onClick={() => setRowFilter('all')}>全部条目</button>
            {issueCount > 0 && <button className="adm-btn small secondary" aria-pressed={filter === 'pending'}
              onClick={() => setRowFilter('pending')}>待核实 {issueCount} 项</button>}
            {correctedCount > 0 && <button className="adm-btn small secondary" aria-pressed={filter === 'corrected'}
              onClick={() => setRowFilter('corrected')}>AI 已纠正 {correctedCount} 项</button>}
            {verifiedCount > 0 && <button className="adm-btn small secondary" aria-pressed={filter === 'verified'}
              onClick={() => setRowFilter('verified')}>AI 已核实 {verifiedCount} 项</button>}
          </div>}
        </div>
        {filter === 'pending' && !issueCount && <p className="adm-muted">原稿没有待核实条目。可切换至全部条目查看原文。</p>}
        {Object.entries(sections).map(([section, title]) => {
          const items = rows.filter(row => row.section === section);
          return <section key={section} hidden={!items.some(visible)}>
            <h3>{title}逐项核对</h3>
            {items.map(row => <div key={`${selectedId}:${review.content_fingerprint}:${row.id}`} hidden={!visible(row)}>
              {data.frame_notes?.filter(note => note.items.includes(row.id)).map((note, i) =>
                <p className="adm-notice" key={i}><strong>{note.frames[0]?.page == null && '原稿'}{noteReference(note)}</strong> · {note.text} 可在“补充依据”查看原图。</p>)}
              <TranscriptNotes notes={data.transcript_notes} source={source} item={row.id} className="adm-notice"/>
              <ItemCheck {...row} data={data} save={saveReview} disabled={busy}/>
            </div>)}
          </section>;
        })}
        <details className="adm-evidence-fold"><summary>完整人工审核</summary>
        <button className="adm-btn primary" disabled={busy || review.manual_completed || !canComplete}
          onClick={() => void perform(async () => { await saveReview({ action: 'complete' }); setNotice('这条内容已完成人工核对'); })}>
          {review.manual_completed ? '已完成人工核对' : '完成这条人工核对'}
        </button>
        <p className="adm-muted">AI 纠正和核实均不计入人工核实。人工确认菜谱需逐项核实全部原稿，技巧与非菜谱需确认分类。</p></details>
      </div>
      <EvidencePanel key={selectedId} data={data} quotes={review.ai_review?.evidence}/>
    </div></>}
    {tab === 'cover' && <div className="adm-panel"><h3>选择一张能看清成品的图片</h3><CoverAssessment assessment={review.cover_review}/><p className="adm-muted">选择候选后可拖动裁剪区域；确认前不会修改封面。</p><div className="adm-actions"><button className="adm-btn primary" disabled={busy} onClick={() => void perform(() => start('frames'))}>AI 选这道菜的特写</button><button className="adm-btn secondary" disabled={busy} onClick={() => void perform(() => capture(false))}>{busy ? '正在处理…' : '从视频生成手工候选'}</button><label className="adm-btn secondary">上传成品照片<input className="adm-visually-hidden" type="file" accept="image/png,image/jpeg,image/webp" disabled={busy} onChange={event => { const file = event.target.files?.[0]; void perform(() => upload(file)); event.target.value = ''; }}/></label></div><details><summary>按视频时间精确截图</summary><div className="adm-actions"><label className="adm-field">视频位置（秒）<input type="number" min="0" step="0.1" value={timestamp} onChange={event => setTimestamp(Number(event.target.value))}/></label><button className="adm-btn" disabled={busy} onClick={() => void perform(() => capture(true))}>生成截图</button></div></details>{data.frame_candidate?.status === 'stale' && <p className="adm-notice">已有 AI 选图结果因菜谱、来源或选图策略变化已失效，请重新选图。</p>}{data.frame_candidate?.status === 'needs_review' && <p className="adm-notice">这张候选图尚未通过人工确认，请核对菜品和完成状态。选择候选并点击“确认裁剪并设为封面”后才会使用。</p>}{data.frame_candidate?.status === 'not_found' && <p className="adm-notice">AI 尚未找到合适特写，可调整选图参数或手工选图。</p>}<div className="adm-cover-candidates">{candidates.map(item => <button key={item.id} aria-label={item.label} className={candidate?.id === item.id ? 'selected' : ''} onClick={() => setCandidate(item)}><img src={item.url} alt={item.label} loading="lazy"/><span>{item.label}{item.timestamp != null ? ` · ${item.timestamp.toFixed(1)} 秒` : ''}</span></button>)}</div>{candidate && <CropEditor key={candidate.id} candidate={candidate} busy={busy} save={crop => void perform(() => saveCover(candidate.id, crop, candidate.candidate_revision))}/>}<div className="adm-cover-unavailable"><button className="adm-btn secondary" disabled={busy} onClick={() => void perform(() => saveCover('unavailable'))}>暂无合适图片，先留空</button></div></div>}
    {tab === 'history' && <ReviewHistory entries={history}/>}</>}
    </section></div></div>;
}
