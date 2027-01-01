import { useEffect, useRef, useState, type ReactNode } from "react";
import { api, errorMessage, post } from "./admin/api";
import { Icon } from "./RecipeControls";
import type { Recipe } from "./sync";
import "./candidates.css";

export type Removal = { id: string; title: string; creator_name?: string; reason: string; removed_at: string };
type Decision = { removed_at: string; sync_warning?: string; visibility: { visible: boolean; reason: string } };

function Sheet({ title, close, busy, children }: {
  title: string; close: () => void; busy: boolean; children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => { dialog?.close(); };
  }, []);
  return <dialog className="candidateSheet" ref={ref} aria-label={title}
    onCancel={event => { event.preventDefault(); if (!busy) close(); }}
    onClick={event => { if (!busy && event.target === event.currentTarget) close(); }}>
    <div>
      <header><h2>{title}</h2><button disabled={busy} aria-label="关闭" onClick={close}><Icon name="close"/></button></header>
      {children}
    </div>
  </dialog>;
}

const reasons = ["回顾盘点", "广告推广", "烹饪技巧", "其他非菜谱"];

export function RemoveCandidate({ recipe, close, removed }: {
  recipe: Recipe; close: () => void; removed: (removal: Removal, warning?: string) => void;
}) {
  // Bind the selection to what was on screen when the sheet opened.
  const [target] = useState(recipe);
  const [reason, choose] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const changed = target.menu_revision !== recipe.menu_revision || !target.menu_revision;
  async function confirm() {
    if (!reason || changed || busy) return;
    setBusy(true); setError("");
    try {
      const result = await post<Decision>("/recipes/" + encodeURIComponent(target.id) + "/remove",
        { reason, menu_revision: target.menu_revision });
      removed({ id: target.id, title: target.title, reason, removed_at: result.removed_at }, result.sync_warning);
    } catch (cause) {
      setError(errorMessage(cause)); setBusy(false);
    }
  }
  return <Sheet title="移出菜谱" close={close} busy={busy}>
    <p className="candidateTitle">{target.title}</p>
    <p>从全家的菜谱、推荐和点餐中移出。保留原稿和记录，可在「我的」里恢复。</p>
    <fieldset disabled={busy || changed}>
      <legend>移出原因</legend>
      {reasons.map(label => <button key={label} aria-pressed={reason === label} onClick={() => choose(label)}>
        {reason === label && <Icon name="check" size={16}/>}{label}
      </button>)}
    </fieldset>
    {(changed || error) && <p role="alert">{changed ? "菜谱正在更新，请重新打开。" : error}{" "}
      <a href={"/admin/review?scope=all&id=" + encodeURIComponent(target.id)}>查看分类</a></p>}
    <footer><button onClick={close} disabled={busy}>取消</button>
      <button className="removeConfirm" onClick={() => void confirm()} disabled={busy || !reason || changed}>
        {busy ? "正在移出…" : "确认移出"}
      </button>
    </footer>
  </Sheet>;
}

function RestoreButton({ item, label, done, failed }: {
  item: Removal; label: string; done: (message: string) => void; failed: (message: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  async function restore() {
    setBusy(true);
    try {
      const result = await post<Decision>("/recipes/" + encodeURIComponent(item.id) + "/restore",
        { removed_at: item.removed_at });
      done(result.sync_warning || (result.visibility.visible ? "已恢复到家庭菜单" : "已撤销移出。" + result.visibility.reason));
    } catch (cause) {
      failed(errorMessage(cause));
      setBusy(false);
    }
  }
  return <button disabled={busy} onClick={() => void restore()}>{busy ? "恢复中…" : label}</button>;
}

export function RemovalNotice({ item, warning, close, restored }: {
  item: Removal; warning?: string; close: () => void; restored: (message: string) => void;
}) {
  const [error, setError] = useState("");
  const [pause, setPause] = useState(false);
  // Keep the undo available while the button has focus or a request needs attention.
  const dismiss = useRef(close);
  dismiss.current = close;
  useEffect(() => {
    if (pause || error) return;
    const timeout = window.setTimeout(() => dismiss.current(), 9000);
    return () => window.clearTimeout(timeout);
  }, [pause, error]);
  return <div className="removalNotice" role="status" onFocus={() => setPause(true)} onBlur={() => setPause(false)}>
    <span>{error || warning || <>已移出「{item.title}」</>}</span>
    <RestoreButton item={item} label="撤销" done={restored} failed={setError}/>
    <button aria-label="收起移出提示" onClick={close}><Icon name="close" size={16}/></button>
  </div>;
}

export function RemovedRecipes({ close, refresh }: { close: () => void; refresh: () => void }) {
  const [items, setItems] = useState<Removal[]>();
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [request, setRequest] = useState(0);
  const [query, setQuery] = useState("");
  useEffect(() => {
    const control = new AbortController();
    setError("");
    void api<{ items: Removal[] }>("/kitchen/removed", { signal: control.signal })
      .then(result => { if (!control.signal.aborted) setItems(result.items); })
      .catch(cause => { if (!control.signal.aborted) setError(errorMessage(cause)); });
    return () => control.abort();
  }, [request]);
  const visible = items?.filter(item => [item.title, item.creator_name, item.reason].join(" ").includes(query.trim()));
  return <Sheet title="已移出的菜谱" close={close} busy={false}>
    <p>这里只列出从手机厨房移出的内容。<a href="/admin/review?scope=hidden">查看全部隐藏内容</a></p>
    {items && (items.length > 8 || query) && <input type="search" aria-label="查找已移出的菜谱"
      placeholder="菜名、作者或移出原因" value={query} onChange={event => setQuery(event.target.value)}/>}
    {error && <p role="alert">{error} <button onClick={() => setRequest(n => n + 1)}>刷新</button></p>}
    {notice && <p role="status">{notice}</p>}
    {!items && !error && <p role="status">正在载入…</p>}
    {visible?.length === 0 && <p>{query ? "没有匹配的内容" : "暂时没有移出的菜谱"}</p>}
    {visible?.map(item => <article key={item.id + item.removed_at}>
      <span><b>{item.title}</b><small>{[item.creator_name, item.reason].filter(Boolean).join(" · ")}</small></span>
      <RestoreButton item={item} label="恢复" failed={setError} done={message => {
        setItems(current => current?.filter(row => row.id !== item.id));
        setError(""); setNotice(message); refresh();
      }}/>
    </article>)}
  </Sheet>;
}
