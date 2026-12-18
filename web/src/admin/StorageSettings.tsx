import { useEffect, useState } from 'react';
import { api, errorMessage, post } from './api';

type Usage = { total: number; errors: number; groups: { name: string; bytes: number; files: number }[] };
type Links = { reasons: string[]; records: Record<string, { description?: string; reason?: string }>; recycled: { id: string; url: string; description: string; status: string; created_at: string }[] };
type Preview = Omit<Usage, 'errors'> & { revision: string; count: number };
const limits = { failed_days: ['失败任务保留天数', 7, 30], trash_days: ['回收站保留天数', 7, 365], export_days: ['导出保留天数', 7, 365], log_days: ['日志保留天数', 7, 365], versions: ['每类封面保留份数', 1, 20] } as const;
type Policy = Record<keyof typeof limits, number> & { automatic: boolean; backups: boolean; volumes: boolean };
type Maintenance = { policy: Policy; history: (Preview & { time: string; errors: string[]; scheduled: boolean })[]; snapshots: { name: string; bytes: number }[];
  database: { version: number; size: number; reusable: number; available: number; indexed: number; queued: number; fts: boolean };
  last_volume?: { name: string; bytes: number; files: number; time: string } };

function size(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  const units = ['KiB', 'MiB', 'GiB', 'TiB'];
  const power = Math.min(units.length, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${(bytes / 1024 ** power).toFixed(2)} ${units[power - 1]}`;
}

export default function StorageSettings() {
  const [usage, setUsage] = useState<Usage>();
  const [links, setLinks] = useState<Links>();
  const [maintenance, setMaintenance] = useState<Maintenance>();
  const [preview, setPreview] = useState<Preview>();
  const [message, setMessage] = useState('');
  const [url, setUrl] = useState(() => new URLSearchParams(window.location.search).get('link_only') || '');
  const [reason, setReason] = useState('纯广告');
  const [description, setDescription] = useState('');
  const [error, setError] = useState('');
  const [scanning, setScanning] = useState(false);
  const [saving, setSaving] = useState(false);
  async function scan() {
    setScanning(true); setError('');
    try {
      await Promise.all([
        api<Usage>('/settings/storage-usage').then(setUsage),
        api<Links>('/settings/link-only').then(setLinks),
        api<Maintenance>('/settings/maintenance').then(setMaintenance),
      ]);
    }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setScanning(false); }
  }
  useEffect(() => { void scan(); }, []);
  async function perform(path: string, body?: unknown, success = '') {
    setSaving(true); setError(''); setMessage(''); setPreview(undefined);
    try {
      if (path === 'maintenance/preview') setPreview(await api<Preview>(`/settings/${path}`));
      else {
        await post(`/settings/${path}`, body);
        if (path === 'link-only') { setUrl(''); setDescription(''); }
        setMessage(success);
        await scan();
      }
    } catch (failure) { setError(errorMessage(failure)); }
    finally { setSaving(false); }
  }
  function update(address: string, category: string | null) {
    if (category && !window.confirm(`确认将 ${address} 对应的所有历史版本及关联文件移入回收站？`)) return;
    return perform('link-only', { url: address, reason: category, description }, category ? '已标记仅保留链接' : '已允许重新采集');
  }
  const busy = saving || scanning;
  return <div className="adm-grid adm-settings-grid">
    {error && <p role="alert" className="adm-error">{error}</p>}
    {message && <p role="status">{message}</p>}
    <section className="adm-panel"><div className="adm-section-head"><h2>存储用量</h2><button className="adm-btn" disabled={scanning} onClick={() => void scan()}>{scanning ? '统计中…' : '刷新用量'}</button></div>
      {usage && <><p>数据目录和当前菜谱库共占用 <strong>{size(usage.total)}</strong></p>
        <table><thead><tr><th>用途</th><th>占用</th><th>文件数</th></tr></thead><tbody>{usage.groups.map(group => <tr key={group.name}><td>{group.name}</td><td>{size(group.bytes)}</td><td>{group.files.toLocaleString()}</td></tr>)}</tbody></table>
        {!!usage.errors && <p role="status">有 {usage.errors} 处文件或目录未能统计。</p>}</>}
    </section>
    <section className="adm-panel"><h2>仅保留链接</h2><p>确认整段视频没有菜谱后，选择原因。后续采集会在下载前跳过该链接。含完整做法的赞助视频应按菜谱保留。</p>
      <form onSubmit={event => { event.preventDefault(); void update(url, reason); }}>
        <label className="adm-field">视频链接或 BV 号<input required value={url} onChange={event => setUrl(event.target.value)} /></label>
        <label className="adm-field">原因<select value={reason} onChange={event => setReason(event.target.value)}>{links?.reasons.map(value => <option key={value}>{value}</option>)}</select></label>
        <label className="adm-field">视频简介<textarea maxLength={2000} value={description} onChange={event => setDescription(event.target.value)} placeholder="留空时使用已有来源简介、标题或所选原因" /></label>
        <p>已有菜谱、字幕、图片和下载文件将移入回收站。恢复采集允许重新下载，恢复原文件请在回收站操作。</p>
        <button className="adm-btn danger" disabled={saving || !links || !url.trim()}>确认清理，仅保留链接和简介</button>
      </form>
      {links && <details><summary>已标记 {Object.keys(links.records).length} 条</summary>{Object.entries(links.records).map(([address, record]) => <p key={address}><a href={address} target="_blank" rel="noreferrer">{address}</a> · {record.description || record.reason} <button className="adm-btn small" disabled={saving} onClick={() => void update(address, null)}>恢复采集</button></p>)}</details>}
    </section>
    {links && <section className="adm-panel"><h2>回收站 · {links.recycled.length}</h2>
      <p>到期后执行清理才会永久删除。还原时会同时恢复采集，原位置已有文件时停止。</p>
      {links.recycled.map(item => <p key={item.id}><strong>{item.description}</strong> · {new Date(item.created_at).toLocaleDateString()} · <a href={item.url} target="_blank" rel="noreferrer">原视频</a> {item.status !== 'stored' && '操作中断'} <button className="adm-btn small" disabled={busy} onClick={() => void perform(`recycle/${item.id}/restore`, {}, '已还原原始文件')}>还原</button></p>)}
    </section>}
    {maintenance?.database && <section className="adm-panel"><h2>SQLite v{maintenance.database.version} · 数据库状态</h2>
      <p>已索引 {maintenance.database.indexed} 道 · 待更新 {maintenance.database.queued} 项 · {maintenance.database.fts ? 'FTS5 全文搜索' : '普通搜索'}</p>
      <p>数据库 {size(maintenance.database.size)} · 可复用 {size(maintenance.database.reusable)} · 磁盘剩余 {size(maintenance.database.available)}</p>
      {maintenance.database.available < Math.max(5 * 1024 ** 3, maintenance.database.size * 3) && <p role="alert">磁盘空间偏低，请检查备份盘和临时文件。</p>}
      <button className="adm-btn" disabled={busy} onClick={() => void perform('maintenance/reindex', {}, '已加入全量索引队列')}>全量检查并更新索引</button>
    </section>}
    {maintenance && <section className="adm-panel"><h2>保留与清理</h2>
      <form key={JSON.stringify(maintenance.policy)} onChange={() => setPreview(undefined)} onSubmit={event => {
        event.preventDefault(); const values = new FormData(event.currentTarget);
        void perform('maintenance/policy', { ...Object.fromEntries(Object.keys(limits).map(key => [key, Number(values.get(key))])), automatic: values.has('automatic'), backups: values.has('backups'), volumes: values.has('volumes') }, '保留规则已保存');
      }}>
        <div className="adm-form-grid">{(Object.keys(limits) as (keyof typeof limits)[]).map(key => <label className="adm-field" key={key}>{limits[key][0]}<input name={key} type="number" required min={limits[key][1]} max={limits[key][2]} defaultValue={maintenance.policy[key]} /></label>)}</div>
        <p><label><input type="checkbox" name="automatic" defaultChecked={maintenance.policy.automatic} /> 每日自动清理到期文件，包括回收站</label></p>
        <p><label><input type="checkbox" name="backups" defaultChecked={maintenance.policy.backups} /> 每日备份同步数据库</label></p>
        <p><label><input type="checkbox" name="volumes" defaultChecked={maintenance.policy.volumes} /> 每日单库快照和分卷增量备份，每 7 天全量，保留最近 14 个分卷恢复点</label></p>
        {maintenance.last_volume && <p>最近备份 {new Date(maintenance.last_volume.time).toLocaleString()} · {maintenance.last_volume.files} 项 · 新写入 {size(maintenance.last_volume.bytes)}</p>}
        <button className="adm-btn" disabled={busy}>保存规则</button>
      </form>
      <p>预览使用已保存的规则。运行中、等待续跑、已指定保留的视频和正在使用的封面不清理。</p>
      <button className="adm-btn" disabled={busy} onClick={() => void perform('maintenance/preview')}>预览可释放空间</button>
      {preview && <div><h3>预计可释放 {size(preview.total)}</h3>{preview.groups.map(group => <p key={group.name}>{group.name} · {group.files} 个文件 · {size(group.bytes)}</p>)}
        <button className="adm-btn danger" disabled={busy || !preview.count} onClick={() => { if (window.confirm('永久删除预览中的到期文件？此操作无法撤销。')) void perform('maintenance/clean', { revision: preview.revision }, '清理已结束，请查看清理记录'); }}>永久清理预览中的文件</button></div>}
      <details><summary>清理记录 · {maintenance.history.length}</summary>{maintenance.history.map(item => <p key={item.time}>{new Date(item.time).toLocaleString()} · {item.scheduled ? '定时' : '手动'} · 预计 {size(item.total)} · {item.errors.length ? item.errors.join('，') : '完成'}</p>)}</details>
    </section>}
    {maintenance && <section className="adm-panel"><h2>同步数据库备份</h2>
      <p>备份包含订单、心得、设备和菜单状态。请另外备份菜谱和图片。停服后在服务器运行恢复命令。</p>
      <button className="adm-btn" disabled={busy} onClick={() => void perform('maintenance/backup', {}, '已备份并校验数据库')}>立即备份</button>
      <details><summary>已校验备份 · {maintenance.snapshots.length}</summary>{maintenance.snapshots.map(item => <p key={item.name}>{size(item.bytes)} <code>python -m bili_recipe_notes --restore-database {item.name}</code></p>)}</details>
    </section>}
  </div>;
}
