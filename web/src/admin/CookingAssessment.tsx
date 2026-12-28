import type { CookingReview } from './types';

export const cookingScopes = new Map([
  ['cook_ready', '可按主流程做'],
  ['cook_reference', '仅供参考'],
]);

export function CookingAssessment({ assessment, reading, compact }: {
  assessment?: CookingReview | null;
  reading?: boolean;
  compact?: boolean;
}) {
  if (!assessment || (reading !== undefined && reading !== (assessment.edition === 'reading'))) return null;
  const label = cookingScopes.get('cook_' + assessment.verdict);
  if (!label) return null;
  const edition = assessment.edition === 'reading' ? '整理稿' : '原稿';
  if (compact) return <small>{edition} · {label}</small>;
  return <section className="adm-panel" aria-label="AI 做菜判断">
    <div className="adm-actions">
      <strong>AI 做菜判断 · {edition}</strong>
      <span className={`adm-badge ${assessment.verdict === 'ready' ? 'success' : 'warning'}`}>{label}</span>
    </div>
    {assessment.reason && <p>{assessment.reason}</p>}
    <small className="adm-muted">仅针对当前版本的用料、调味和做法。原稿逐项审核及人工确认另列。</small>
  </section>;
}
