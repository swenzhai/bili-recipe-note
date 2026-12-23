import { useEffect, useState } from 'react';
import { api, errorMessage, post } from './api';

type Policy = {
  enabled: boolean; hour: number; minimum_free_gib: number; backend: string;
  remote_host: string; remote_engine: string; generate_missing: boolean; introductions: boolean;
  download_slots: number; model_slots: number; gpu_slots: number;
};
type Schedule = { policy: Policy; current?: string; warnings?: string[]; error?: string; finished_day?: string };

export default function AutomationSettings() {
  const [state, setState] = useState<Schedule>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  useEffect(() => {
    void api<Schedule>('/settings/automation').then(setState).catch(reason => setError(errorMessage(reason)));
  }, []);
  if (!state) return <p role="status">{error || '正在读取自动更新设置…'}</p>;
  const policy = state.policy;
  const change = (update: Partial<Policy>) => { setState({ ...state, policy: { ...policy, ...update } }); setMessage(''); };
  const number = (key: 'hour' | 'minimum_free_gib' | 'download_slots' | 'model_slots' | 'gpu_slots', label: string, min: number, max: number) =>
    <label className="adm-field">{label}<input type="number" min={min} max={max} required value={policy[key]} onChange={event => change({ [key]: Number(event.target.value) })}/></label>;
  return <form className="adm-panel" onSubmit={event => {
    event.preventDefault(); setBusy(true); setError('');
    void post<Schedule>('/settings/automation', policy).then(result => { setState(result); setMessage('自动更新设置已保存'); })
      .catch(reason => setError(errorMessage(reason))).finally(() => setBusy(false));
  }}>
    <h2>完整更新与资源调度</h2>
    <p>按服务器当地时间逐个刷新已登记 UP 主的清单，只处理新增视频。手动完整更新也使用这里的选帧和介绍设置。</p>
    <p>补采、补图和选帧批次也会在每条开始前检查最低剩余空间。空间不足时暂停，清理后可在任务中心继续。设为 0 可关闭检查。</p>
    <div className="adm-check-list">
      <label className="adm-check"><input type="checkbox" checked={policy.enabled} onChange={event => change({ enabled: event.target.checked })}/>每天自动更新</label>
      <label className="adm-check"><input type="checkbox" checked={policy.generate_missing} onChange={event => change({ generate_missing: event.target.checked })}/>无合适封面时调用生图服务</label>
      <label className="adm-check"><input type="checkbox" checked={policy.introductions} onChange={event => change({ introductions: event.target.checked })}/>补充菜品介绍</label>
    </div>
    <div className="adm-form-grid">
      {number('hour', '每日开始时间（0–23 时）', 0, 23)}{number('minimum_free_gib', '最低剩余空间（GiB）', 0, 1024)}
      <label className="adm-field">选帧服务<select value={policy.backend} onChange={event => change({ backend: event.target.value })}><option value="local">本地</option><option value="remote">远端</option></select></label>
      {policy.backend === 'remote' && <>
        <label className="adm-field">远端主机<input required value={policy.remote_host} placeholder="user@host" onChange={event => change({ remote_host: event.target.value })}/></label>
        <label className="adm-field">推理引擎<select value={policy.remote_engine} onChange={event => change({ remote_engine: event.target.value })}>{['auto', 'vllm', 'transformers'].map(engine => <option key={engine}>{engine}</option>)}</select></label>
      </>}
      {number('download_slots', '下载并发', 1, 8)}{number('model_slots', '文本模型并发', 1, 8)}{number('gpu_slots', '选帧和生图并发', 1, 8)}
    </div>
    {state.current && <p>{state.finished_day} {state.current}</p>}
    {state.warnings?.map(warning => <p className="adm-notice" key={warning}>{warning}</p>)}
    {(error || state.error) && <p className="adm-error" role="alert">{error || state.error}</p>}
    {message && <p role="status">{message}</p>}
    <button disabled={busy} className="adm-btn primary">保存自动更新设置</button>
  </form>;
}
