import { useEffect, useRef, useState } from 'react';
import { api, post } from './api';
import type { PageProps, TaskSummary } from './types';
import CreatorGuide, { type Guide } from './CreatorGuide';
import './admin-tasks.css';

type Creator = { guide?: Guide; missing?: number; additions?: string[]; id: string; name: string; count: number; updated_at?: string; urls: string[]; source_url?: string; complete?: boolean; warnings?: string[] };
function errorText(error: unknown) { return error instanceof Error ? error.message : String(error); }

export default function AcquisitionPage({ navigate, creatorId }: PageProps & { creatorId?: string }) {
  const [urls, setUrls] = useState('');
  const [creators, setCreators] = useState<Creator[]>([]);
  const [creatorUrl, setCreatorUrl] = useState('');
  const [creatorName, setCreatorName] = useState('');
  const [stage, setStage] = useState('agent');
  const [checking, setChecking] = useState(false);
  const [createOnly, setCreateOnly] = useState(false);
  const [provider, setProvider] = useState('');
  const [model, setModel] = useState('');
  const [whisper, setWhisper] = useState('');
  const [screenshots, setScreenshots] = useState(true);
  const [requireLlm, setRequireLlm] = useState(false);
  const [steps, setSteps] = useState(10);
  const [images, setImages] = useState(3);
  const [busy, setBusy] = useState(false);
  const [video, setVideo] = useState<File>();
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const urlsInput = useRef<HTMLTextAreaElement>(null);
  const focused = creators.find(creator => creator.id === creatorId) ||
    creators.find(creator => creator.name === creatorId);
  const uniqueUrls = [...new Set(urls.split(/\r?\n/).map(value => value.trim()).filter(value => value && (!value.startsWith('#') || /douyin\.com\//i.test(value))))];

  useEffect(() => {
    const controller = new AbortController();
    void api<{ items: Creator[] }>('/creators', { signal: controller.signal })
      .then(result => { setCreators(result.items); setLoading(false); })
      .catch(err => { if (!controller.signal.aborted) { setError(errorText(err)); setLoading(false); } });
    return () => controller.abort();
  }, [refresh]);

  async function checkCreators() {
    setChecking(true); setError(''); setNotice('');
    try {
      const result = await api<{ items: Creator[]; missing: number }>('/creators?pending=true');
      setCreators(result.items);
      setNotice(`已比对已保存的清单，共 ${result.missing} 个视频还没有完整结果。`);
    } catch (err) { setError(errorText(err)); }
    finally { setChecking(false); }
  }
  async function importFile(file: File | undefined) {
    if (!file) return;
    setError('');
    try {
      if (file.size > 2 * 1024 * 1024) throw new Error('链接清单最大支持 2 MB，请拆分后导入。');
      const content = (await file.text()).replace(/^\uFEFF/, '');
      setUrls(value => [value.trim(), content.trim()].filter(Boolean).join('\n'));
      setNotice(`已导入 ${file.name}。可以在左侧删除本轮不需要的视频链接。`);
      urlsInput.current?.focus();
    } catch (err) { setError(errorText(err)); }
  }
  async function start() {
    setError(''); setBusy(true);
    try {
      const inputs = [...uniqueUrls];
      if (video) {
        if (video.size > 512 * 1024 * 1024) throw new Error('本地视频最大支持 512 MiB。');
        setNotice(`正在上传 ${video.name}…`);
        const uploaded = await api<{ url: string }>(`/videos/import?name=${encodeURIComponent(video.name)}`, {
          method: 'POST', headers: { 'Content-Type': 'video/mp4' }, body: video,
        });
        inputs.push(uploaded.url);
        setNotice(`已导入 ${video.name}，正在安排任务…`);
      }
      if (stage === 'agent') { await fullRefresh(inputs); return; }
      const options: Record<string, unknown> = { no_screenshot: !screenshots, max_recipe_steps: steps, max_step_images: images, require_llm: requireLlm,
        ...(provider ? { llm_provider: provider, no_llm_summary: provider === 'none' } : {}),
        ...(model.trim() && ['codex', 'openai'].includes(provider) ? { [provider === 'codex' ? 'codex_model' : 'openai_model']: model.trim() } : {}),
        ...(whisper.trim() ? { whisper_model: whisper.trim() } : {}) };
      const task = await post<TaskSummary>('/tasks', { kind: 'generation', urls: inputs, target_stage: stage, create_only: createOnly, creator_name: creatorName.trim() || null, options });
      const reuseNotice = task.reused ? `&reused=${task.status === 'completed' ? 'completed' : 'pending'}` : '';
      navigate(`/tasks?kind=generation&id=${encodeURIComponent(task.id)}${reuseNotice}`);
    } catch (err) { setNotice(''); setError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function fullRefresh(inputs?: string[]) {
    setError(''); setBusy(true);
    try {
      const task = await post<TaskSummary>('/tasks/full-refresh', inputs ? { urls: inputs } : {});
      if (task.status === 'completed' && task.total === 0) {
        setNotice('核对完毕，所选清单没有需要新增的做法。'); return;
      }
      navigate(`/tasks?kind=${task.kind}&id=${encodeURIComponent(task.id)}`);
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }
  async function refreshCreator(value: string) {
    setError(''); setBusy(true);
    try {
      const task = await post<TaskSummary>('/creators/refresh', { url: value });
      navigate(`/tasks?kind=${task.kind}&id=${encodeURIComponent(task.id)}`);
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  return <div className="adm-page">
    {!focused?.guide && <header className="adm-page-head"><div><p className="adm-eyebrow">把好手艺，留在自家厨房</p><h1>采集与生成</h1><p className="adm-muted">导入烹饪视频，自动整理字幕、用料和做法。长任务在后台进行。</p></div><button className="adm-btn secondary" onClick={() => navigate('/tasks')}>查看任务进度</button></header>}
    {error && <div role="alert" className="adm-error">{error}</div>}{notice && <div role="status" className="adm-notice">{notice}</div>}
    {focused?.guide && <CreatorGuide key={focused.id} name={focused.name} guide={focused.guide}
      busy={busy} checking={checking} check={() => void checkCreators()} additions={focused.additions}
      close={() => navigate('/import')} load={selected => {
        const added = selected.filter(url => !uniqueUrls.includes(url));
        setUrls([urls.trim(), ...added].filter(Boolean).join('\n'));
        if (!uniqueUrls.length) setCreatorName(focused.name);
        else if (creatorName !== focused.name) setCreatorName('');
        setError('');
        setNotice(`已加入 ${added.length} 条链接，保留已填写的内容。确认后再开始整理。`);
        urlsInput.current?.focus();
        urlsInput.current?.scrollIntoView({ block: 'center' });
      }}/>}
    {creatorId && !loading && !focused?.guide && !error && <p className="adm-notice">暂时无法读取这份选集，请在下方核对已保存的清单。</p>}
    <div className="adm-import-grid"><form className="adm-panel" onSubmit={event => { event.preventDefault(); void start(); }}>
      <h2>从视频开始</h2><label className="adm-field">视频链接（一行一个）<textarea ref={urlsInput} value={urls} onChange={event => setUrls(event.target.value)} placeholder={'https://www.bilibili.com/video/BV…\nhttps://www.douyin.com/video/…\n也可粘贴抖音分享文案'} required={!video} /></label>
      <p className="adm-muted">支持 B 站视频、BV 号、b23.tv 和抖音公开视频、v.douyin.com 短链。已填写 {uniqueUrls.length} 条，重复链接会合并，分 P 分别保留。</p>
      <p className="adm-muted">抖音需可免登录播放。没有可用字幕和口播时，会尝试识别画面文字。请核对用量和步骤。</p>
      <label className="adm-import-file">或者导入已有链接清单<input type="file" accept=".txt,text/plain" onChange={event => { void importFile(event.target.files?.[0]); event.target.value = ''; }} /></label>
      <label className="adm-import-file">添加本地 MP4 视频<input type="file" accept=".mp4,video/mp4" disabled={busy} onChange={event => { setVideo(event.target.files?.[0]); event.target.value = ''; }} /></label>
      <p className="adm-muted">仅上传有权使用的视频，最大 512 MiB。原视频保存在服务器，供重试和选图使用。</p>
      {video && <div className="adm-actions"><span>{video.name}</span><button type="button" className="adm-text-button" disabled={busy} onClick={() => setVideo(undefined)}>移除</button></div>}
      <div className="adm-form-grid"><label className="adm-field">整理到哪一步<select value={stage} onChange={event => setStage(event.target.value)}><option value="agent">自动整理、核对并更新菜单</option><option value="recipe">仅生成菜谱与配图</option><option value="raw">先采集原始资料：来源与字幕</option></select></label>{stage !== "agent" && <label className="adm-field">作者名称（可选）<input value={creatorName} maxLength={200} placeholder="默认使用视频作者名称" onChange={event => setCreatorName(event.target.value)} /></label>}</div>
      {stage === 'agent' ? <p className="adm-notice">使用当前厨房的模型和选图设置。跳过已有完整结果和已排除的视频，逐道整理做法、核对来源并同步菜单。</p> : <>
      <details><summary>生成设置</summary><div className="adm-form-grid">
        <label className="adm-field">文本模型服务<select value={provider} onChange={event => setProvider(event.target.value)}><option value="">使用当前设置</option><option value="opencode">OpenCode</option><option value="codex">Codex CLI</option><option value="openai">OpenAI API</option><option value="local">本地命令</option><option value="none">仅使用规则提取</option></select></label>
        {['codex', 'openai'].includes(provider) && <label className="adm-field">模型名称<input value={model} onChange={event => setModel(event.target.value)} placeholder="留空沿用当前设置" /></label>}
        <label className="adm-field">无字幕时的转写模型<input value={whisper} onChange={event => setWhisper(event.target.value)} placeholder="留空使用当前设置，如 small" /></label>
        <label className="adm-field">关键步骤数<input type="number" min="4" max="12" value={steps} onChange={event => setSteps(Number(event.target.value))} /></label>
        <label className="adm-field">步骤图片数<input type="number" min="1" max="4" value={images} onChange={event => setImages(Number(event.target.value))} /></label></div>
        <label className="adm-task-check"><input type="checkbox" checked={screenshots} onChange={event => setScreenshots(event.target.checked)} />生成步骤图片</label>
        <label className="adm-task-check"><input type="checkbox" checked={requireLlm} onChange={event => setRequireLlm(event.target.checked)} />模型失败时保留失败状态，便于重试</label>
      </details>
      <label className="adm-task-check"><input type="checkbox" checked={createOnly} onChange={event => setCreateOnly(event.target.checked)} />先保存为待执行任务，稍后开始</label></>}
      <div className="adm-actions"><button type="submit" className="adm-btn primary" disabled={busy || (!video && !uniqueUrls.length)}>{busy ? '正在安排…' : stage !== 'agent' && createOnly ? `保存 ${uniqueUrls.length + Number(!!video)} 条待执行任务` : `开始整理 ${uniqueUrls.length + Number(!!video)} 个视频`}</button></div>
    </form>
      <aside><section className="adm-panel"><h2>跟进常看的 UP 主</h2><p className="adm-muted">B 站主页可直接更新。抖音使用已核对的作品清单，可按菜名挑选视频。</p>
        <form onSubmit={event => { event.preventDefault(); void refreshCreator(creatorUrl); }}><label className="adm-field">B 站 UP 主主页<input type="url" value={creatorUrl} onChange={event => setCreatorUrl(event.target.value)} placeholder="https://space.bilibili.com/123456/video" required /></label><div className="adm-actions"><button className="adm-btn secondary" type="submit" disabled={busy || !creatorUrl.trim()}>后台更新链接清单</button></div></form>
        <div className="adm-actions"><button className="adm-btn primary" type="button" disabled={busy} onClick={() => void fullRefresh()}>{busy ? '正在安排…' : '处理新增视频并更新数据库'}</button></div><p className="adm-muted">按已保存的 UP 主清单查找尚未生成的菜谱，AI 逐道核对用料、调料和步骤，整理做法并判断能否照做，再处理封面和菜单同步。使用 Codex 时可结合每道菜最多 6 张已有步骤截图上的字幕。</p></section>
        <section className="adm-panel"><div className="adm-task-card-head"><h2>已保存的链接清单</h2><button className="adm-btn small" disabled={checking || !creators.length || busy} onClick={() => void checkCreators()}>{checking ? "比对中…" : "检查缺少的菜谱"}</button><button disabled={checking} className="adm-btn small" onClick={() => setRefresh(value => value + 1)}>刷新</button></div>
          {loading ? <p className="adm-muted">正在读取清单…</p> : !creators.length ? <div className="adm-empty"><p>还没有保存的 UP 主。填写主页即可建立第一份清单。</p></div> : <div className="adm-creator-list">{creators.map(creator => <div className="adm-creator-item" key={creator.id}><strong>{creator.name}</strong><p className="adm-muted">{creator.count} 个视频{creator.updated_at ? ` · ${new Date(creator.updated_at).toLocaleDateString('zh-CN')} 更新` : ''}</p>{creator.complete === false && <p className="adm-notice">上次抓取未完整，建议重新更新。</p>}{creator.missing !== undefined && <p>尚无完整结果 {creator.missing} 个</p>}
            {creator.guide?.collection && <p>《{creator.guide.collection.name}》{creator.guide.collection.total} 集 · 主页补充 {creator.count - creator.guide.collection.total} 条</p>}
            <div className="adm-actions">
              {creator.guide && <button className="adm-btn small secondary" onClick={() => navigate("/import?creator=" + encodeURIComponent(creator.id))}>挑选视频</button>}
              {!!creator.additions?.length && <button className="adm-btn primary small" disabled={busy} onClick={() => {
                setUrls(creator.additions!.join('\n')); setCreatorName(creator.name); setStage("agent");
                setNotice(`已载入 ${creator.name} 缺少的 ${creator.missing} 条链接。检查后点开始整理。`); urlsInput.current?.focus();
              }}>只载入缺少的</button>}
              <button className="adm-btn secondary small" onClick={() => { setUrls(creator.urls.join('\n')); setCreatorName(creator.name); setNotice(`已载入 ${creator.count} 条链接；可在文本框中删除不需要的视频。`); urlsInput.current?.focus(); }}>载入清单</button>{creator.source_url?.startsWith("https://space.bilibili.com/") && <button className="adm-btn small" disabled={busy} onClick={() => void refreshCreator(creator.source_url!)}>更新</button>}</div></div>)}</div>}
        </section></aside>
    </div>
  </div>;
}
