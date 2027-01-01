import { useEffect, useState } from "react";
import { readAccessStatus, type AccessStatus } from "../access";
import { api, errorMessage, post } from "./api";
import { OperationList, type Operation } from "./SettingsPage";
import type { PageProps, RecipeSummary } from "./types";
import "./admin-settings.css";

type MenuResult = { items: RecipeSummary[]; total: number; published: number; recommended: number };
type Practice = { id: string; recipe_id: string; recipe_title: string; cooked_on: string; outcome: string | null; rating: number | null; notes: string; photo_url?: string; version: number };
type Conflict = { id: string; recipe_title: string; entity_id: string; created_at: string; server: Partial<Practice> & { action?: string }; incoming: Partial<Practice> & { action?: string } };
type MenuOperation = Operation & { result?: Operation["result"] & { files?: { name: string; url: string; width: number; height: number }[]; recipe_count?: number; skipped_count?: number } };
const outcomeLabels: Record<string, string> = { "": "未填写", success: "成功", partial: "部分成功", failed: "失败" };

function PracticeFields({ value, change }: { value: Pick<Practice, "cooked_on" | "outcome" | "rating" | "notes">; change: (updates: Partial<Practice>) => void }) {
  return <><div className="adm-form-grid"><label className="adm-field">实践日期<input type="date" required value={value.cooked_on || ""} onChange={e => change({ cooked_on: e.target.value })} /></label><label className="adm-field">实践结果<select value={value.outcome || ""} onChange={e => change({ outcome: e.target.value || null })}>{Object.entries(outcomeLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label><label className="adm-field">评分<select value={value.rating ?? ""} onChange={e => change({ rating: e.target.value ? Number(e.target.value) : null })}><option value="">未评分</option>{[1, 2, 3, 4, 5].map(value => <option key={value} value={value}>{value} 星</option>)}</select></label></div><label className="adm-field">实践心得<textarea required maxLength={5000} rows={5} value={value.notes || ""} onChange={e => change({ notes: e.target.value })} /></label></>;
}

function ConflictCard({ item, resolved, report }: { item: Conflict; resolved: () => void; report: (message: string) => void }) {
  const [merging, setMerging] = useState(false);
  const [working, setWorking] = useState(false);
  const [merged, setMerged] = useState({ cooked_on: item.incoming.cooked_on || item.server.cooked_on || "", outcome: item.incoming.outcome || item.server.outcome || null, rating: item.incoming.rating ?? item.server.rating ?? null, notes: item.incoming.notes || item.server.notes || "" });
  const resolve = async (resolution: string) => {
    if (!window.confirm(resolution === "server" ? "保留服务器上的当前版本并结束此冲突？" : resolution === "incoming" ? "采用离线版本？这会更新所有设备的同步内容。" : "应用手工合并结果并同步到所有设备？")) return;
    setWorking(true);
    try { await post(`/menu/conflicts/${item.id}/resolve`, { resolution, ...(resolution === "merged" ? { updates: merged } : {}) }); resolved(); }
    catch (e) { report(errorMessage(e)); } finally { setWorking(false); }
  };
  const version = (title: string, value: Conflict["server"]) => <div className="adm-knowledge-source"><strong>{title}</strong><p className="adm-muted">{value.cooked_on || "未记录日期"} · {outcomeLabels[value.outcome || ""] || value.outcome}{value.rating ? ` · ${value.rating} 星` : ""}</p>{value.action === "delete" ? <p className="adm-error">此版本请求删除该日志。</p> : <p className="adm-knowledge-body">{value.notes || "无心得内容"}</p>}</div>;
  return <section className="adm-panel"><h3>{item.recipe_title} · 同步冲突</h3><p className="adm-muted">{new Date(item.created_at).toLocaleString()}</p><div className="adm-form-grid">{version("服务器版本", item.server)}{version("离线传入版本", item.incoming)}</div><div className="adm-actions"><button className="adm-btn" disabled={working} onClick={() => void resolve("server")}>保留服务器版本</button><button className="adm-btn" disabled={working} onClick={() => void resolve("incoming")}>采用离线版本</button><button className="adm-btn secondary" onClick={() => setMerging(!merging)}>手工合并</button></div>{merging && <form onSubmit={e => { e.preventDefault(); void resolve("merged"); }}><PracticeFields value={merged} change={updates => setMerged({ ...merged, ...updates })} /><button className="adm-btn primary" disabled={working || !merged.notes.trim()}>应用合并结果</button></form>}</section>;
}

export default function MenuAdminPage({ navigate }: PageProps) {
  const [tab, setTab] = useState(() => {
    const selected = new URLSearchParams(window.location.search).get("tab");
    return selected && ["practice", "images", "pairing", "conflicts"].includes(selected) ? selected : "menu";
  });
  const [menu, setMenu] = useState<MenuResult>();
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [chosen, setChosen] = useState<string[]>([]);
  const [scope, setScope] = useState("published");
  const [imageOptions, setImageOptions] = useState({ title: "Chef Zhai · 本周菜单", subtitle: "主厨精选 · 新鲜现做", footer: "请直接回复菜名预订 · 菜品以当日供应为准", image_format: "share", include_photos: true });
  const [operations, setOperations] = useState<MenuOperation[]>([]);
  const [access, setAccess] = useState<AccessStatus>();
  useEffect(() => {
    if (tab !== "pairing") return;
    const controller = new AbortController();
    void readAccessStatus({ signal: controller.signal }).then(status => {
      if (!controller.signal.aborted) setAccess(status);
    }).catch(reason => { if (!controller.signal.aborted) setError(errorMessage(reason)); });
    return () => controller.abort();
  }, [tab]);
  const localOnly = /^(localhost|127\.\d+\.\d+\.\d+|\[::1\])$/.test(window.location.hostname);
  const [baseUrl, setBaseUrl] = useState(localOnly ? "" : window.location.origin);
  const [link, setLink] = useState<{ url: string; qr: string; self_join_enabled: boolean }>();
  const [pairing, setPairing] = useState<{ payload: string; qr: string; expires_at: string }>();
  const [logs, setLogs] = useState<{ items: Practice[]; total: number }>({ items: [], total: 0 });
  const [practiceQuery, setPracticeQuery] = useState("");
  const [practiceOffset, setPracticeOffset] = useState(0);
  const [selected, setSelected] = useState<Practice>();
  const [conflicts, setConflicts] = useState<Conflict[]>([]);
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const refresh = () => setVersion(value => value + 1);
  const refreshOperations = () => { void api<{ items: MenuOperation[] }>("/settings/operations").then(data => setOperations(data.items.filter(item => item.kind === "menu_image"))).catch(e => setError(errorMessage(e))); };
  useEffect(() => {
    const abort = new AbortController();
    const timer = window.setTimeout(() => { void api<MenuResult>(`/menu?q=${encodeURIComponent(query)}&offset=${offset}`, { signal: abort.signal }).then(setMenu).catch(e => { if (!abort.signal.aborted) setError(errorMessage(e)); }); }, 150);
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [query, offset, version]);
  useEffect(() => { if (tab !== "images") return; refreshOperations(); const timer = window.setInterval(refreshOperations, 5000); return () => window.clearInterval(timer); }, [tab]);
  useEffect(() => {
    if (tab !== "practice") return;
    const abort = new AbortController();
    const timer = window.setTimeout(() => { void api<{ items: Practice[]; total: number }>(`/menu/practice?query=${encodeURIComponent(practiceQuery)}&offset=${practiceOffset}`, { signal: abort.signal }).then(setLogs).catch(e => { if (!abort.signal.aborted) setError(errorMessage(e)); }); }, 150);
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [tab, practiceQuery, practiceOffset, version]);
  useEffect(() => { if (tab === "conflicts") void api<{ items: Conflict[] }>("/menu/conflicts").then(result => setConflicts(result.items)).catch(e => setError(errorMessage(e))); }, [tab, version]);
  const run = async (key: string, action: () => Promise<void>) => { setBusy(key); setError(""); setNotice(""); try { await action(); } catch (e) { setError(errorMessage(e)); } finally { setBusy(""); } };
  const recommend = (recipe_ids: string[], recommended: boolean) => run("recommend", async () => { const result = await post<{ updated: number }>("/menu/recommendations", { recipe_ids, recommended }); setNotice(`已更新 ${result.updated} 道菜${recommended ? "，推荐菜会同时上架" : ""}。`); refresh(); });
  const updatePublication = (recipe: RecipeSummary) => run("publication", async () => { await post("/recipes/publication", { ids: [recipe.id], published: !recipe.published }); refresh(); setNotice(recipe.published ? "菜品已下架，同时取消推荐。" : "菜品已上架。"); });
  return <div className="adm-page"><div className="adm-page-head"><div><span className="adm-eyebrow">让厨房连在一起</span><h1>菜单与同步管理</h1><p className="adm-muted">精选推荐、分享菜单，管理家人的实践心得与同步冲突。</p></div><div className="adm-actions"><button className="adm-btn secondary" onClick={() => navigate("/library")}>菜谱库</button><button className="adm-btn" onClick={() => navigate("/settings")}>设备与设置</button></div></div>
    {error && <p className="adm-error" role="alert">{error}</p>}{notice && <p className="adm-notice" role="status">{notice}</p>}
    <nav className="adm-tabs" aria-label="菜单管理功能">{[["menu", "上架与推荐"], ["images", "菜单图片"], ["pairing", "加入家庭厨房"], ["practice", "实践日志"], ["conflicts", "同步冲突"]].map(([value, label]) => <button key={value} className={`adm-btn ${tab === value ? "primary" : "secondary"}`} onClick={() => setTab(value)} aria-pressed={tab === value}>{label}</button>)}</nav>
    {tab === "menu" && <section className="adm-panel"><div className="adm-page-head"><div><h2>当前菜单</h2><p className="adm-muted">已上架 {menu?.published || 0} 道 · 主厨推荐 {menu?.recommended || 0} 道</p></div><button className="adm-btn primary" onClick={() => { setScope(chosen.length ? "selected" : "published"); setTab("images"); }}>生成菜单图片</button></div><label className="adm-field">搜索菜品<input value={query} placeholder="菜名或 UP 主" onChange={e => { setQuery(e.target.value); setOffset(0); }} /></label><div className="adm-actions"><button className="adm-btn small" onClick={() => setChosen(Array.from(new Set([...chosen, ...(menu?.items || []).map(item => item.id)])))}>选择本页</button><button className="adm-btn small" onClick={() => setChosen([])}>清空</button><span className="adm-muted">已选 {chosen.length} 道</span><button className="adm-btn small primary" disabled={!!busy || !chosen.length} onClick={() => void recommend(chosen, true)}>设为推荐并上架</button><button className="adm-btn small" disabled={!!busy || !chosen.length} onClick={() => void recommend(chosen, false)}>取消推荐</button></div><div className="adm-table-wrap"><table className="adm-table"><thead><tr><th>选择</th><th>菜品</th><th>上架状态</th><th>主厨推荐</th></tr></thead><tbody>{menu?.items.map(item => <tr key={item.id}><td><input type="checkbox" aria-label={`选择${item.title}`} checked={chosen.includes(item.id)} onChange={e => setChosen(e.target.checked ? [...chosen, item.id] : chosen.filter(value => value !== item.id))} /></td><td><strong>{item.title}</strong><br /><small className="adm-muted">{item.creator_name}</small></td><td><button className="adm-btn small" disabled={!!busy} onClick={() => void updatePublication(item)}>{item.published ? "已上架 · 下架" : "未上架 · 上架"}</button></td><td><button className={`adm-btn small ${item.recommended ? "primary" : "secondary"}`} disabled={!!busy} onClick={() => void recommend([item.id], !item.recommended)}>{item.recommended ? "★ 已推荐" : "☆ 推荐"}</button></td></tr>)}</tbody></table></div><div className="adm-actions"><button className="adm-btn small" disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 50))}>上一页</button><span className="adm-muted">共 {menu?.total || 0} 道</span><button className="adm-btn small" disabled={!menu || offset + 50 >= menu.total} onClick={() => setOffset(offset + 50)}>下一页</button></div></section>}
    {tab === "images" && <div className="adm-grid adm-settings-grid"><section className="adm-panel"><h2>制作菜单图片</h2><p className="adm-muted">使用当前上架、可展示的菜品与已确认封面；A4 图片为 300 DPI，可直接打印。</p><label className="adm-field">菜品范围<select value={scope} onChange={e => setScope(e.target.value)}><option value="published">全部已上架菜品（{menu?.published || 0} 道）</option><option value="selected" disabled={!chosen.length}>已选择的菜品（{chosen.length} 道）</option></select></label><label className="adm-field">输出格式<select value={imageOptions.image_format} onChange={e => setImageOptions({ ...imageOptions, image_format: e.target.value })}><option value="share">分享长图</option><option value="print">A4 分页打印图片</option></select></label>{([['title', '菜单标题'], ['subtitle', '副标题'], ['footer', '底部说明']] as const).map(([key, label]) => <label className="adm-field" key={key}>{label}<input maxLength={500} value={imageOptions[key]} onChange={e => setImageOptions({ ...imageOptions, [key]: e.target.value })} /></label>)}<p><label className="adm-check"><input type="checkbox" checked={imageOptions.include_photos} onChange={e => setImageOptions({ ...imageOptions, include_photos: e.target.checked })} />显示菜品照片</label></p><button className="adm-btn primary" disabled={!!busy || (scope === "selected" ? !chosen.length : !menu?.published)} onClick={() => void run("images", async () => { await post("/menu/images", { ...imageOptions, ...(scope === "selected" ? { recipe_ids: chosen } : {}) }); refreshOperations(); setNotice("菜单图片已进入后台生成，完成后可下载。"); })}>开始生成</button></section><section className="adm-panel"><h2>生成结果</h2><OperationList items={operations} navigate={navigate} refresh={refreshOperations} />{operations.filter(item => item.result?.files?.length).map(item => <details key={item.id}><summary>预览 {item.result?.recipe_count} 道菜的菜单{item.result?.skipped_count ? `（跳过 ${item.result.skipped_count} 道已下架或隐藏内容）` : ""}</summary>{item.result?.files?.map(file => <div key={file.url}><img className="adm-menu-image-preview" src={file.url} alt={file.name} loading="lazy" /><a className="adm-btn small" href={file.url} download>下载 {file.name}</a></div>)}</details>)}</section></div>}
    {tab === "pairing" && <div className="adm-grid adm-settings-grid"><section className="adm-panel"><h2>分享家庭厨房网址</h2>
      {localOnly && <p className="adm-notice">当前网址只能在这台电脑上打开。请先确认服务已允许局域网访问，再填写手机能打开的地址。</p>}
      <p>手机与电脑连接同一家庭网络，先用手机浏览器打开厨房网址，再根据需要添加到主屏幕。</p>
      <p className="adm-muted">自己下厨时选“管理员登录”即可同步星级并修改最终版。给家人分享点餐网址即可，请保管好管理员密码。</p>
      {access && (!access.ordering_enabled || (access.ordering_password_required && !access.ordering_password_configured)) &&
        <p className="adm-notice">{!access.ordering_enabled ? "点餐页面已关闭，手机厨房暂不可用。" : "尚未设置独立的点餐密码，家人暂时无法进入。"}{" "}
          <button className="adm-text-button" onClick={() => navigate("/settings")}>访问与密码 →</button>
        </p>}
      <label className="adm-field">家人可访问的服务器网址<input value={baseUrl} onChange={e => { setBaseUrl(e.target.value); setLink(undefined); setPairing(undefined); }} placeholder="http://192.168.1.2:8765" /></label><p className="adm-muted">填写局域网地址。二维码包含点餐网址，家人用浏览器打开即可加入。</p><button className="adm-btn primary" disabled={!!busy || !baseUrl.trim()} onClick={() => void run("link", async () => setLink(await post("/menu/link", { base_url: baseUrl })))}>生成网址二维码</button>{link && <div className="adm-pairing-preview"><img src={link.qr} alt="家庭厨房网址二维码" /><a href={link.url} target="_blank" rel="noreferrer">{link.url}</a>{!link.self_join_enabled && <p className="adm-notice">新设备加入已关闭，可到设置中开启。</p>}<button className="adm-btn small" onClick={() => void run("copy", async () => { await navigator.clipboard.writeText(link.url); setNotice("点餐链接已复制。"); })}>复制点餐链接</button></div>}</section><section className="adm-panel"><h2>旧客户端一次性配对</h2><p className="adm-muted">为原 Flutter 客户端生成配对数据，有效期 10 分钟，使用一次后失效。</p><button className="adm-btn" disabled={!!busy || !baseUrl.trim()} onClick={() => void run("pairing", async () => setPairing(await post("/menu/pairing", { base_url: baseUrl })))}>生成配对二维码</button>{pairing && <div className="adm-pairing-preview"><img src={pairing.qr} alt="一次性设备配对二维码" /><p className="adm-muted">有效期至 {new Date(pairing.expires_at).toLocaleString()}</p><textarea readOnly rows={5} aria-label="一次性配对数据" value={pairing.payload} /><button className="adm-btn small" onClick={() => void run("copy", async () => { await navigator.clipboard.writeText(pairing.payload); setNotice("配对数据已复制。"); })}>复制配对数据</button></div>}</section></div>}
    {tab === "practice" && <><section className="adm-panel"><label className="adm-field">搜索实践日志<input value={practiceQuery} onChange={e => { setPracticeQuery(e.target.value); setPracticeOffset(0); }} placeholder="菜名或心得" /></label></section><div className="adm-knowledge-layout"><section><p className="adm-muted">共 {logs.total} 条实践记录</p>{logs.items.map(item => <button className={`adm-knowledge-card ${selected?.id === item.id ? "selected" : ""}`} key={item.id} onClick={() => setSelected({ ...item })}><h3>{item.recipe_title}</h3><p>{item.notes}</p><small className="adm-muted">{item.cooked_on} · {outcomeLabels[item.outcome || ""]}</small></button>)}{!logs.items.length && <div className="adm-empty">手机同步的实践心得会显示在这里。</div>}<div className="adm-actions"><button className="adm-btn small" disabled={!practiceOffset} onClick={() => setPracticeOffset(Math.max(0, practiceOffset - 50))}>上一页</button><button className="adm-btn small" disabled={practiceOffset + 50 >= logs.total} onClick={() => setPracticeOffset(practiceOffset + 50)}>下一页</button></div></section><section className="adm-panel">{selected ? <form onSubmit={e => { e.preventDefault(); void run("practice", async () => { const { cooked_on, outcome, rating, notes } = selected; const result = await api<Practice>(`/menu/practice/${selected.id}`, { method: "PUT", body: JSON.stringify({ cooked_on, outcome, rating, notes }) }); setSelected({ ...selected, ...result }); refresh(); setNotice("心得已保存，设备下次同步时会收到更新。"); }); }}><h2>{selected.recipe_title}</h2>{selected.photo_url && <img src={selected.photo_url} className="adm-menu-image-preview" alt="实践照片" />}<PracticeFields value={selected} change={updates => setSelected({ ...selected, ...updates })} /><div className="adm-actions"><button type="submit" className="adm-btn primary" disabled={!!busy || !selected.notes.trim()}>保存并同步</button><button type="button" className="adm-btn danger" disabled={!!busy} onClick={() => { if (window.confirm("软删除这条实践日志并同步到其他设备？")) void run("practice", async () => { await api(`/menu/practice/${selected.id}`, { method: "DELETE" }); setSelected(undefined); refresh(); setNotice("实践日志已软删除。"); }); }}>软删除</button></div></form> : <div className="adm-empty">选择一条实践日志查看和编辑。</div>}</section></div></>}
    {tab === "conflicts" && <>{conflicts.length === 0 ? <section className="adm-panel"><div className="adm-empty">没有待解决的同步冲突。</div></section> : conflicts.map(item => <ConflictCard key={item.id} item={item} resolved={() => { refresh(); setNotice("冲突已解决，设备下次同步时会收到结果。"); }} report={setError} />)}</>}
  </div>;
}
