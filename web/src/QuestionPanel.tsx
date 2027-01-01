import { useEffect, useState } from "react";
import { api, errorMessage, safeUrl } from "./admin/api";
import { TimeLink } from "./RecipeContent";
import "./questions.css";

const labels = { pending: "做法", deferred: "实做再记", classification: "分类", saved: "已处理" };
const actions = { adopt: "采用建议", keep: "保留标注", defer: "实做后再记", omit: "忽略用量", reopen: "重新考虑" };
type Bucket = keyof typeof labels;
type Choice = keyof typeof actions;
type Question = {
  recipe_id: string; item: string; title: string; label: string; revision: string;
  reason: string; original: string; final: string; evidence: string; source_url?: string;
  notes: string[]; start?: number; may_omit: boolean; may_adopt: boolean; choice?: Choice | "edited";
};
type Queue = { counts: Record<Bucket,number>; first: Question | null; skipped: number };

export default function QuestionPanel({ id, refresh, show }: {
  id?: string; refresh?: () => void; show?: (id: string) => void;
}) {
  const [bucket, setBucket] = useState<Bucket>("pending");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<Queue>();
  const [revision, reload] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  useEffect(() => {
    const update = () => reload(n => n + 1);
    window.addEventListener("kitchen:answers", update);
    window.addEventListener("focus", update);
    return () => {
      window.removeEventListener("kitchen:answers", update);
      window.removeEventListener("focus", update);
    };
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({ bucket, offset: String(offset), recipe_id: id || "" });
    setError("");
    void api<Queue>("/kitchen/questions?" + params, { signal: controller.signal }).then(result => {
      if (controller.signal.aborted) return;
      if (offset && !result.first) setOffset(0);
      else setData(result);
    }).catch(reason => { if (!controller.signal.aborted) setError(errorMessage(reason)); });
    return () => controller.abort();
  }, [bucket, id, offset, revision]);

  async function decide(question: Question, choice: Choice) {
    if (saving || (choice === "omit" && !window.confirm("仅从家用版中清除这项用量？原稿和历史仍会保留。"))) return;
    setSaving(true); setError(""); setNotice("");
    try {
      const result = await api<{ updated: boolean }>("/recipes/" + encodeURIComponent(question.recipe_id) + "/choice", {
        method: "PUT", body: JSON.stringify({ choice, item: question.item, revision: question.revision }),
      });
      setNotice(result.updated ? "已从家用版清除这项用量。" :
        choice === "reopen" ? "已放回待处理列表。" : choice === "defer" ? "已留到实做时再记。" : "已保存个人选择。");
      setData(undefined); window.dispatchEvent(new Event("kitchen:answers"));
      if (result.updated) refresh?.();
    } catch (e) { setError(errorMessage(e)); }
    finally { setSaving(false); }
  }
  const q = data?.first;
  const link = safeUrl(q?.source_url);
  const total = data?.counts[bucket] || 0;
  const buttons: Choice[] = bucket === "saved" ? ["reopen"] : [
    q?.may_adopt ? "adopt" : "keep", ...(q?.may_omit ? ["omit" as const] : []),
    ...(bucket === "deferred" ? ["reopen" as const] : bucket === "classification" ? [] : ["defer" as const]),
  ];
  return <details className="kQuestions">
    <summary>我来决定{data && <span>做法 {data.counts.pending} 项 · 实做再记 {data.counts.deferred} 项</span>}</summary>
    <div className="kQuestionsBody">
      <div className="kQuestionTabs">
        {(Object.keys(labels) as Bucket[]).map(b => <button key={b} disabled={saving} aria-pressed={b === bucket}
          onClick={() => { setNotice(""); setOffset(0); setBucket(b); if (b !== bucket || offset) setData(undefined); }}>
          {labels[b]} {data?.counts[b]}</button>)}
      </div>
      {error && <p role="alert">{error} <button onClick={() => reload(n=>n+1)}>刷新</button></p>}
      {notice && <p role="status">{notice}</p>}
      {!data && !error && <p>正在核对最新内容…</p>}
      {data && !q && <p>{bucket === "pending" ? "暂时没有需要你判断的做法。" : "这里还没有记录。"}</p>}
      {q && <article key={q.revision}>
        <header><strong>{q.title} · {q.label}</strong>{total > 1 &&
          <button disabled={saving} onClick={() => { setOffset((offset + 1) % total); setData(undefined); setNotice(""); }}>
            {offset + 1} / {total} 换一条</button>}</header>
        <p>{q.reason || "来源不足，暂时保留标注。"}</p>
        {q.final && <p className="kQuestionFinal"><b>{q.may_adopt ? "整理稿建议" : "当前做法"}</b>　{q.final}</p>}
        {q.evidence && <blockquote>{q.evidence}</blockquote>}
        {(q.original || q.notes.length > 0) && <details>
          <summary>原稿与整理说明</summary>
          {q.original && <p>原稿　{q.original}</p>}{q.notes.map((s,i) => <p key={i}>{s}</p>)}
        </details>}
        <div className="kQuestionLinks">
          {link && <a href={link} target="_blank" rel="noreferrer">查看原片 ↗</a>}
          {link && <TimeLink start={q.start} source={link}/>}
          {show && !id && <button onClick={() => show(q.recipe_id)}>看菜谱</button>}
          <a href={"/admin/recipes/" + encodeURIComponent(q.recipe_id)}>完整依据 ↗</a>
        </div>
        {bucket === "saved" && q.choice && <p>{q.choice === "edited" ? "已在家用版里调整" : "之前的选择　" + actions[q.choice]}</p>}
        <div className="kQuestionActions">{buttons.map(c => <button disabled={saving || !!error} key={c}
          onClick={() => void decide(q,c)}>{actions[c]}</button>)}</div>
        <small>只记录你的选择。{q.may_omit && bucket !== "saved" && "忽略用量会更新家用版。"}原稿审核独立保留。</small>
      </article>}
      {!!data?.skipped && <p>有 {data.skipped} 道暂时无法读取，请刷新后重试。</p>}
    </div>
  </details>;
}
