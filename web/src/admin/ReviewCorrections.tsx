import { TimeLink } from '../RecipeContent';
import { safeUrl } from './api';
import type { AiCorrection, CorrectionEvidence, RecipeDetail, ReviewState } from './types';

export const sections = { ingredients: '食材', seasonings: '调料', steps: '步骤' } as const;
const evidenceLabels = { transcript: '原始字幕', caption: '画面字幕', playback: '原片回看字幕', observation: '画面观察', page: '原书摘录' };

// Only the current projection has been checked against today's recipe and sources.
// The raw record and old snapshots can contain expired or superseded corrections.
export function currentEvidence(review: ReviewState | null | undefined, key: 'ai_corrections' | 'ai_verifications'): Record<string, AiCorrection> {
  if (review?.ai_valid === false || review?.manual_completed || !review?.[key]) return {};
  return Object.fromEntries(Object.entries(review[key])
    .filter(([id]) => !review.item_decisions?.[id]));
}

function imageFor(data: RecipeDetail | undefined, cue: CorrectionEvidence) {
  if (!data || !cue.sha256 || cue.kind === 'transcript' || cue.kind === 'playback') return;
  const images = [
    ...(data.reading_sources || []), ...(data.supplemental_images || []),
    ...(data.step_images || []).map(image => ({ ...image, page: null })),
  ];
  const url = images.find(image => image.sha256 === cue.sha256 && image.url &&
    (cue.kind === 'page' ? cue.page != null && image.page === cue.page : image.page == null))?.url;
  return url && /^\/(?![\/\\])/.test(url) ? url : undefined;
}

export function CorrectionDetails({ correction, data, verified = false }: {
  correction: AiCorrection; data?: RecipeDetail; verified?: boolean;
}) {
  const action = verified ? '核实' : '纠正';
  const links = correction.sources.map(safeUrl).filter(url => url?.startsWith('https://'));
  const author = correction.author;
  const showAuthor = author && typeof author.quote === 'string' && typeof author.uploader === 'string'
    && typeof author.bvid === 'string' && typeof author.url === 'string' && links.includes(author.url);
  return <div className="adm-correction">
    <strong>{correction.correction}</strong>
    <p>{correction.reason}</p>
    <details>
      <summary>查看{action}依据（{correction.evidence.length + (showAuthor ? 1 : 0)}）</summary>
      {showAuthor && <div className="adm-transcript-line">
        <small>同版作者说明 · {author.uploader} · 原片 {author.bvid}</small>
        <p>{author.quote}</p>
        <a href={author.url} target="_blank" rel="noreferrer">查看同版原文 ↗</a>
      </div>}
      {correction.evidence.map((cue, i) => {
        const image = imageFor(data, cue);
        return <div className="adm-transcript-line" key={i}>
          <small>{cue.archive && '同源存档 · '}{evidenceLabels[cue.kind]} · 第{cue.line}行{cue.page != null && ` · PDF 第 ${cue.page} 页`}</small>{' '}
          {cue.kind !== 'page' && <TimeLink source={data?.recipe.source_url} start={cue.start} precise/>}
          <p>{cue.text}</p>
          {image && <a href={image} target="_blank" rel="noreferrer" aria-label={`放大查看${action}依据`}>
            <img className="adm-source-image" src={image} alt={evidenceLabels[cue.kind]} loading="lazy"/>
          </a>}
        </div>;
      })}
      {links.filter(url => !showAuthor || url !== author.url).map((url, i) =>
        <p key={i}><a href={url} target="_blank" rel="noreferrer">参考来源 {i + 1} · {url} ↗</a></p>)}
      <small>AI {action}时间 <time dateTime={correction.reviewed_at}>{correction.reviewed_at}</time></small>
    </details>
  </div>;
}

export type HistoryEntry = {
  history_id: string;
  archived_at: string;
  event: string;
  review: Pick<ReviewState, 'ai_corrections' | 'ai_verifications'>;
};

const events: Record<string, string> = {
  ai_corrections: 'AI 纠正', ai_verifications: 'AI 核实', ai_rereview: 'AI 复审', reading_suggestion: '生成整理稿', reading_revision: '修订整理稿',
  ai_cover_review: 'AI 核图', ai_cooking_review: 'AI 做菜判断', manual_visibility: '人工调整展示', manual_classification: '人工分类',
  manual_item: '人工逐项核对', manual_complete: '完成人工确认',
};

// History can include older, incomplete records. Keep the snapshot readable even
// when it cannot be rendered as a structured correction.
function canShowHistoryItem([id, entry]: [string, AiCorrection]) {
  return /^(ingredients|seasonings|steps):\d+$/.test(id) && typeof entry?.correction === 'string'
    && typeof entry.reason === 'string' && typeof entry.reviewed_at === 'string'
    && Array.isArray(entry.sources) && Array.isArray(entry.evidence)
    && entry.evidence.every(cue => cue && Object.hasOwn(evidenceLabels, cue.kind)
      && typeof cue.text === 'string' && Number.isInteger(cue.line) && (cue.page == null || Number.isInteger(cue.page)));
}

export function ReviewHistory({ entries }: { entries: HistoryEntry[] }) {
  return <div className="adm-panel adm-review-history"><h3>独立审核历史</h3>
    <p className="adm-muted">以下为历次变更前的快照，仅供对照。历史依据可能已失效，以当前审核结果为准。</p>
    {entries.length ? entries.map(item => {
      const corrections = Object.entries(item.review.ai_corrections || {}).filter(canShowHistoryItem);
      const verifications = Object.entries(item.review.ai_verifications || {}).filter(canShowHistoryItem);
      return <details key={item.history_id}>
        <summary>{item.archived_at} · {events[item.event] || item.event}前
          {corrections.length > 0 && ` · 含 ${corrections.length} 条 AI 纠正记录`}
          {verifications.length > 0 && ` · 含 ${verifications.length} 条 AI 核实记录`}</summary>
        {[...corrections, ...verifications].map(([id, correction]) => {
          const verified = item.review.ai_verifications?.[id] === correction;
          const [section, index] = id.split(':');
          return <section key={`${id}-${verified}`}>
            <h4>原稿{sections[section as keyof typeof sections]} {Number(index) + 1} · {verified ? "AI 已核实" : "AI 已纠正"}</h4>
            <CorrectionDetails correction={correction} verified={verified}/>
          </section>;
        })}
        <details><summary>查看完整快照</summary><pre className="adm-code">{JSON.stringify(item.review, null, 2)}</pre></details>
      </details>;
    }) : <div className="adm-empty">还没有历史审核记录。</div>}
  </div>;
}
