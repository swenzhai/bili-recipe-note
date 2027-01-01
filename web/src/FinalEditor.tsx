import { useEffect, useRef, useState } from "react";
import { api, ApiError, errorMessage } from "./admin/api";
import { Icon } from "./RecipeControls";
import { practiceProposal, readDraft, relatedRename, type FinalDoc, type FinalMaterial } from "./kitchen";
import "./cook.css";
import "./final.css";

type State = {
  document: FinalDoc; source: FinalDoc; revision: string; version: number; active: boolean;
  history: { version: number; saved_at: string }[]; conflicts: string[];
};
type Section = "ingredients" | "seasonings";
const labels = { title: "菜名", total_time: "总用时", servings: "份量", ingredients: "食材", seasonings: "调料", steps: "步骤" };
const empty: FinalMaterial = { name: "", amount: "", stage: "", note: "" };

export default function FinalEditor({ id, seed = "", focus, close, saved }: {
  id: string; seed?: string; focus?: string; close: () => void; saved: (doc: FinalDoc) => void;
}) {
  const [state, setState] = useState<State>();
  const [doc, setDoc] = useState<FinalDoc>();
  const [note, setNote] = useState(seed);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [obsolete, setObsolete] = useState(false);
  const [retry, setRetry] = useState(0);
  const [rename, setRename] = useState(focus === "title");
  const [linked, setLinked] = useState(false);
  const [revisionAction, setRevisionAction] = useState<"reset" | number>();
  const [draft, setDraft] = useState<{ document: FinalDoc; revision: string }>();
  const endpoint = "/recipes/" + encodeURIComponent(id) + "/final";
  const key = "kitchen-edit:" + id;
  const dialog = useRef<HTMLDialogElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const dirty = !!state && JSON.stringify(state.document) !== JSON.stringify(doc);
  const proposal = doc && practiceProposal(note, doc);
  const related = rename && doc && state ? relatedRename(state.document, doc.title) : undefined;
  const canSubmit = !saving && !obsolete && !draft && !!state && !!doc &&
    (rename ? !!doc.title.trim() && doc.title.trim() !== state.document.title : dirty || !!state.conflicts.length || !!revisionAction);
  useEffect(() => {
    const el = dialog.current;
    el?.showModal();
    return () => { el?.close(); };
  }, []);
  useEffect(() => {
    const control = new AbortController();
    setError("");
    void api<State>(endpoint, { signal: control.signal }).then(next => {
      if (control.signal.aborted) return;
      setState(next); setDoc(next.document); setObsolete(false); setLinked(false);
      if (next.conflicts.length) setRename(false);
      try {
        const copy = readDraft(sessionStorage.getItem(key));
        if (copy && JSON.stringify(copy.document) !== JSON.stringify(next.document)) { setDraft(copy); setRename(false); }
        else { sessionStorage.removeItem(key); setDraft(undefined); }
      } catch { /* A missing draft never blocks access to the saved recipe. */ }
      if (focus) requestAnimationFrame(() => {
        const field = body.current?.querySelector<HTMLInputElement | HTMLTextAreaElement>('[name="' + focus + '"]');
        field?.scrollIntoView({ block: "center" }); field?.focus();
      });
    }).catch(reason => { if (!control.signal.aborted) setError(errorMessage(reason)); });
    return () => control.abort();
  }, [endpoint, key, focus, retry]);
  function keepDraft() {
    if (!state || !doc) return false;
    try {
      sessionStorage.setItem(key, JSON.stringify({ revision: state.revision, document: doc }));
      return true;
    } catch {
      setError("本机无法暂存草稿，请在离开前保存。");
      return false;
    }
  }
  useEffect(() => {
    if (dirty && state && !draft && !saving) keepDraft();
    if (state && !dirty && !draft && !saving) {
      try { sessionStorage.removeItem(key); } catch { /* The original is still on the server. */ }
    }
  }, [dirty, doc, state, key, draft, saving]);
  useEffect(() => () => { window.dispatchEvent(new Event("kitchen:drafts")); }, []);
  const removeDraft = () => { try { sessionStorage.removeItem(key); } catch { /* Session storage disabled. */ } setDraft(undefined); };
  function leave() {
    if (saving) return;
    if (dirty && !rename && !window.confirm("放弃本次未保存的修改？")) return;
    if (dirty || !draft) removeDraft();
    close();
  }
  async function submit() {
    if (!state || !doc || !canSubmit) return;
    setSaving(true); setError("");
    try {
      const next = await api<State>(endpoint, { method: "PUT", body: JSON.stringify({
        revision: state.revision, action: revisionAction === "reset" ? "reset" : revisionAction ? "restore" : "save",
        document: revisionAction ? undefined : doc, restore_version: typeof revisionAction === "number" ? revisionAction : undefined,
      }) });
      removeDraft(); window.dispatchEvent(new Event("kitchen:answers")); saved(next.document);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) setObsolete(true);
      setError(errorMessage(cause)); setSaving(false);
    }
  }
  function update(group: Section, i: number, field: keyof FinalMaterial, value: string) {
    if (doc) setDoc({ ...doc, [group]: doc[group].map((x,j) => j === i ? { ...x, [field]: value } : x) });
  }
  const heading = rename ? "改菜名" : "修改最终版";
  return <dialog ref={dialog} className={"finalDialog" + (rename ? " quickRename" : "")} aria-label={heading}
    onCancel={e => { e.preventDefault(); leave(); }}>
    <div className="finalStage">
      <div className="finalTop"><button aria-label="离开修改" onClick={leave}><Icon name="close"/></button>
        <strong>{heading}</strong><small>{state ? state.version ? "第 " + state.version + " 版" : "初次调整" : "载入中"}</small>
      </div>
      <div className="finalContent" ref={body}>
        {!rename && <p className="finalHint">保存后家人也会看到你的做法。草稿只留在此标签页，可在手机厨房的“我的”中继续。</p>}
        {draft && state && <div className="finalNotice">
          {draft.revision === state.revision ? <>
            有未保存的草稿。<button onClick={() => { setDoc(draft.document); setDraft(undefined); }}>继续修改</button>
          </> : <details><summary>底稿已更新，展开查看先前草稿，按需摘取。</summary>
            <Source doc={draft.document}/></details>}
          <button onClick={removeDraft}>舍弃草稿</button>
        </div>}
        {rename && state && doc && <fieldset disabled={saving}>
          <label>家用菜名<input name="title" maxLength={200} value={doc.title} enterKeyHint="done"
            onChange={e => { setLinked(false); setDoc({ ...state.document, title: e.target.value }); }}
            onKeyDown={e => {
              if (e.key === "Enter" && !e.nativeEvent.isComposing) void submit();
            }}/></label>
          <p className="finalHint">保存后全家都能看到。原稿保留，可从「改做法」恢复。</p>
          {related && <div className="relatedRename">
            <label><input type="checkbox" checked={linked} onChange={event => {
              setLinked(event.target.checked);
              setDoc(event.target.checked ? related.document : { ...state.document, title: doc.title });
            }}/><span>同时把「{related.name}」改为「{related.replacement}」</span></label>
            <details><summary>预览另外 {related.preview.length} 处修改</summary>
              {related.preview.map(row => <p key={row.location}><b>{row.location}</b>
                <del>{row.before}</del><ins>{row.after}</ins></p>)}
            </details>
          </div>}
        </fieldset>}
        {!rename && state && doc && <fieldset disabled={saving || !!draft}>
          {!!state.conflicts.length && <details className="finalNotice" open>
            <summary>底稿中的{state.conflicts.map(k => labels[k as keyof FinalDoc]).join("、")}有更新，已保留你的修改</summary>
            <p>核对下方新底稿后，保存即可采用编辑框里的内容。</p>
            <Source doc={state.source}/>
          </details>}
          <details className="practiceProposal" open={!!seed}>
            <summary>从随手记提取用量</summary>
            <textarea aria-label="随手记" value={note} onChange={e => setNote(e.target.value)}
              placeholder="可用手机键盘语音输入，例如“盐有点多，下次改成 1 茶勺”"/>
            {proposal ? <button onClick={() => { update(proposal.group, proposal.i, "amount", proposal.amount); setNote(""); }}>
              将{proposal.name}改为 {proposal.amount}</button> : <small>只提取能明确对应的单项用量。保存前请核对。</small>}
          </details>
          <label>菜名<input name="title" maxLength={200} value={doc.title} onChange={e => setDoc({ ...doc, title: e.target.value })}/></label>
          <div className="finalColumns">
            {(["servings", "total_time"] as const).map(k =>
              <label key={k}>{labels[k]}<input value={doc[k]} onChange={e => setDoc({ ...doc, [k]: e.target.value })}/></label>)}
          </div>
          {(["ingredients", "seasonings"] as const).map(group => <section key={group}>
            <h3>{labels[group]}</h3>
            {doc[group].map((item,i) => <div key={i} className="finalMaterial">
              <div className="materialInputs">
                <input aria-label={labels[group] + (i+1) + "名称"} value={item.name} placeholder="名称"
                  onChange={e => update(group, i, "name", e.target.value)}/>
                <input aria-label={item.name + "用量"} name={group + i} value={item.amount} placeholder="用量可留空"
                  onChange={e => update(group, i, "amount", e.target.value)}/>
                <button aria-label={"移除" + item.name} onClick={() => setDoc({ ...doc, [group]: doc[group].filter((_,j) => i !== j) })}>
                  <Icon name="close" size={16}/></button>
              </div>
              <details><summary>{[item.stage,item.note].filter(Boolean).join(" · ") || "用途和备注"}</summary>
                <div className="finalColumns">{(["stage","note"] as const).map(k => <input key={k}
                  aria-label={item.name + (k === "note" ? "备注" : "用途")} placeholder={k === "note" ? "备注" : "用途"}
                  value={item[k]} onChange={e => update(group,i,k,e.target.value)}/>)}</div>
              </details>
            </div>)}
            <button onClick={() => setDoc({ ...doc, [group]: [...doc[group], { ...empty }] })}>＋ 加一项{labels[group]}</button>
          </section>)}
          <h3>步骤</h3>
          {doc.steps.map((step,i) => {
            const edit = (field: string, value: string) => setDoc({ ...doc,
              steps: doc.steps.map((s,j) => i === j ? { ...s, [field]: value } : s) });
            return <section className="finalStep" key={i}>
              <label>第 {i + 1} 步<input value={step.title} placeholder="步骤名" onChange={e => edit("title", e.target.value)}/></label>
              <textarea rows={3} name={"steps" + i} aria-label={"第" + (i+1) + "步做法"} value={step.action} onChange={e => edit("action",e.target.value)}/>
              <details><summary>火候、用时和提示</summary>
                {(["heat","duration","tips"] as const).map((k,j) => <label key={k}>{["火候","用时","提示"][j]}
                  <input value={step[k]} onChange={e => edit(k,e.target.value)}/></label>)}
              </details>
            </section>;
          })}
          <details><summary>对照底稿与历史版本</summary>
            <Source doc={state.source}/>
            {state.active && <button onClick={() => setRevisionAction("reset")}>恢复当前底稿</button>}
            {state.history.map(v => <button className="historyChoice" key={v.version} onClick={() => setRevisionAction(v.version)}>
              恢复第 {v.version} 版 · {new Date(v.saved_at).toLocaleString("zh-CN")}</button>)}
          </details>
        </fieldset>}
      </div>
      {error && <p role="alert" className="finalNotice">{error}
        {(obsolete || !state) && <button onClick={() => setRetry(n => n + 1)}>重新载入</button>}
      </p>}
      {revisionAction && <p className="finalNotice">确认恢复{revisionAction === "reset" ? "当前底稿" : "第 " + revisionAction + " 版"}？已保存版本可在历史中找回，未保存的修改将放弃。</p>}
      <div className="finalBottom">
        {!rename && dirty && !draft && !revisionAction && <button className="saveLocal" disabled={saving}
          onClick={() => { if (keepDraft()) close(); }}>暂存草稿</button>}
        <button disabled={saving} onClick={() => revisionAction ? setRevisionAction(undefined) : leave()}>取消</button>
        <button className="cookNext" disabled={!canSubmit}
          onClick={() => void submit()}>{saving ? "正在保存" : revisionAction ? "确认恢复" : rename ? linked ? "保存修改" : "保存菜名" : "保存最终版"}</button>
      </div>
    </div>
  </dialog>;
}

function Source({ doc }: { doc: FinalDoc }) {
  return <div className="finalSource">
    <b>{[doc.title,doc.servings,doc.total_time].filter(Boolean).join(" · ")}</b>
    <p>{[...doc.ingredients,...doc.seasonings].map(i => i.name + " " + i.amount).join("、")}</p>
    {doc.steps.map((s,i) => <p key={i}>{i+1}. {s.title}　{s.action}</p>)}
  </div>;
}
