import { useEffect, useState } from "react";
import { api, errorMessage } from "./api";
import type { PageProps } from "./types";

type Sources = {
  items: { id: string; name: string; count: number; has_guide?: boolean; updated_at?: string; complete?: boolean; missing?: number }[];
  missing?: number;
};
type Volume = { total: number; errors: number; groups: { name: string; bytes: number }[] };

function size(bytes: number) {
  return bytes >= 2 ** 30 ? `${(bytes / 2 ** 30).toFixed(2)} GiB` : `${(bytes / 2 ** 20).toFixed(1)} MiB`;
}

export default function Housekeeping({ navigate, free }: PageProps & { free?: number }) {
  const [sources, setSources] = useState<Sources>();
  const [scan, setScan] = useState(0);
  const [scanning, setScanning] = useState(false);
  const [sourceError, setSourceError] = useState("");
  const [checking, setChecking] = useState(false);
  const [space, setSpace] = useState<{ temporary: number; removable: number; errors: number }>();
  const [spaceError, setSpaceError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setScanning(true); setSourceError("");
    void api<Sources>("/creators?compact=true" + (scan ? "&pending=true" : ""), { signal })
      .then(result => { if (!signal.aborted) setSources(result); })
      .catch(reason => { if (!signal.aborted) setSourceError(errorMessage(reason)); })
      .finally(() => { if (!signal.aborted) setScanning(false); });
    return () => controller.abort();
  }, [scan]);

  async function checkSpace() {
    setChecking(true); setSpaceError(""); setSpace(undefined);
    try {
      const volume = await api<Volume>("/settings/storage-usage");
      const removable = await api<{ total: number }>("/settings/maintenance/preview");
      const temporary = volume.groups.filter(row => /临时文件|已结束选帧任务的下载文件/.test(row.name))
        .reduce((sum, row) => sum + row.bytes, 0);
      setSpace({ temporary, removable: removable.total, errors: volume.errors });
    } catch (e) { setSpaceError(errorMessage(e)); }
    finally { setChecking(false); }
  }
  return <div className="adm-home-columns">
    <section className="adm-panel">
      <div className="adm-section-head"><h2>关注的 UP 主</h2>
        <button className="adm-text-button" onClick={() => navigate("/import")}>管理清单 →</button></div>
      {sourceError && <p role="alert" className="adm-error">{sourceError}</p>}
      {sources && !sources.items.length && <p className="adm-muted">保存 UP 主的清单后，可以检查哪些视频还没有完整菜谱。</p>}
      <div className="adm-watchlist">
        {sources?.items.map(item => <div key={item.id}>
          {item.has_guide ? <button className="adm-text-button" onClick={() => navigate("/import?creator=" + encodeURIComponent(item.id))}>
            <strong>{item.name}</strong> · 选集 →</button> : <strong>{item.name}</strong>}
          <small>{item.updated_at ? new Date(item.updated_at).toLocaleDateString("zh-CN") : "更新日期未知"}
            {item.complete === false && " · 清单不完整"}</small>
          <span>{item.count} 条{item.missing !== undefined && ` · 待处理 ${item.missing}`}</span>
        </div>)}
      </div>
      {sources?.missing !== undefined && <p role="status">清单去重后，尚无完整结果 {sources.missing} 个。</p>}
      {(sourceError || !!sources?.items.length) && <button className="adm-btn small" disabled={scanning}
        onClick={() => setScan(v => v + 1)}>{scanning ? "正在比对菜谱…" : "检查已保存清单"}</button>}
    </section>
    <section className="adm-panel">
      <div className="adm-section-head"><h2>存储空间</h2>
        <button className="adm-text-button" onClick={() => navigate("/settings?tab=storage")}>存储与备份 →</button></div>
      <p className="adm-free-space">{free !== undefined ? size(free) : "—"} <small>可用</small></p>
      <p className="adm-muted">按当前保留设置预览可释放空间。检查只读取用量，不会清理文件。</p>
      {spaceError && <p role="alert" className="adm-error">{spaceError}</p>}
      {space && <p role="status">临时文件 {size(space.temporary)} · 预计可释放 {size(space.removable)}
        {space.errors > 0 && `（${space.errors} 处无法读取）`}</p>}
      <button className="adm-btn small" disabled={checking} onClick={() => void checkSpace()}>
        {checking ? "统计文件中…" : "检查可释放空间"}</button>
    </section>
  </div>;
}
