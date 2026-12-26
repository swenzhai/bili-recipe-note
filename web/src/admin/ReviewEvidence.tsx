import { useState } from 'react';
import { safeUrl } from './api';
import type { RecipeDetail, RecipeDocument } from './types';

type Cue = { text: string; start?: number; start_time?: number };

function TimeLink({ source, start }: { source?: string; start?: number | null }) {
  if (typeof start !== 'number' || !Number.isFinite(start) || start < 0) return null;
  const seconds = Math.floor(start);
  if (!source) return <small>{seconds} 秒</small>;
  const link = new URL(source);
  link.searchParams.set('t', String(seconds));
  return <a href={link.href} target="_blank" rel="noreferrer">{seconds} 秒 ↗</a>;
}

function Reading({ dish, source, search }: { dish: RecipeDocument; source?: string; search: string }) {
  const rows = [
    ...[...(dish.ingredients || []), ...(dish.seasonings || [])].map(item => ({
      title: item.name, content: item.amount, start: item.source_time, evidence: item.evidence,
    })),
    ...(dish.steps || []).map((item, i) => ({
      title: `${i + 1}. ${item.title || '步骤'}`, content: item.action, start: item.start_time, evidence: item.evidence,
    })),
  ].filter(row => [row.title, row.content, row.evidence].some(field => field?.includes(search)));
  return <>
    <h4>{dish.title}</h4>
    {(dish.uncertain_points || []).map((question, i) => <p className="adm-notice" key={i}>{question}</p>)}
    {rows.map((row, i) => <div className="adm-transcript-line" key={i}>
      <strong>{row.title}</strong> <TimeLink source={source} start={row.start}/>
      {row.content && <p>{row.content}</p>}
      {row.evidence && <details><summary>查看引用</summary><p>{row.evidence}</p></details>}
    </div>)}
    {!rows.length && <p className="adm-muted">{search ? '没有匹配的整理条目。' : '目前仅有证据缺口说明。'}</p>}
  </>;
}

export function ReadingSources({ data, search = '' }: { data: RecipeDetail; search?: string }) {
  const source = safeUrl(data.recipe.source_url);
  const labels = { archive: '同源存档字幕', frame: '画面字幕', observation: '画面观察' };
  const rows = (data.reading_sources || []).filter(row =>
    [row.text, ...row.used_by, row.page != null ? String(row.page) : ''].some(value => value.includes(search)));
  return <>
    {rows.map((row, i) => <div className="adm-transcript-line" key={i}>
      <strong>{row.kind === 'page' ? `原书第 ${row.page} 页` : labels[row.kind]}</strong>{' '}
      <TimeLink source={source} start={row.start}/>
      {row.url && <a href={row.url} target="_blank" rel="noreferrer" aria-label="放大查看原始依据">
        <img className="adm-source-image" src={row.url} alt={row.kind === 'page' ? '书页摘图' : '原片截图'} loading="lazy"/>
      </a>}
      <p>{row.text}</p>
      {row.used_by.length > 0 && <small>用于{row.used_by.join('、')}</small>}
    </div>)}
    {!rows.length && <p className="adm-muted">没有匹配的补充依据。</p>}
  </>;
}

export function EvidencePanel({ data, quotes = [] }: { data: RecipeDetail; quotes?: Cue[] }) {
  const cues: Cue[] = Array.isArray(data.transcript)
    ? data.transcript.filter(line => typeof line?.text === 'string') : [];
  const source = safeUrl(data.recipe.source_url);
  const kinds = [
    ['transcript', '原始字幕'],
    ...(quotes.length ? [['quotes', '分类引文']] : []),
    ...(data.reading_recipe ? [['reading', '整理稿']] : []),
    ...(data.reading_sources?.length ? [['sources', '补充依据']] : []),
  ];
  const [mode, setMode] = useState(!cues.length && data.reading_sources?.length ? 'sources' : 'transcript');
  const [search, setSearch] = useState('');
  const selected = kinds.some(([key]) => key === mode) ? mode : 'transcript';
  const matches = (selected === 'quotes' ? quotes : cues).filter(line => line.text.includes(search.trim()));
  return <aside className="adm-panel adm-transcript">
    <div className="adm-source-picker">
      <div className="adm-actions" role="group" aria-label="切换核对资料">
        {kinds.map(([key, label]) => <button key={key} aria-pressed={selected === key}
          className={`adm-btn small ${selected === key ? 'primary' : 'secondary'}`}
          onClick={() => { setMode(key); setSearch(''); }}>{label}</button>)}
      </div>
      <input aria-label="搜索核对资料" placeholder="搜索当前资料" value={search} onChange={event => setSearch(event.target.value)}/>
    </div>
    {selected === 'reading' || selected === 'sources' ? <>
      <p className="adm-muted">整理稿和补充依据仅供对照。人工核对仍针对原稿，画面或书页依据请写入核对说明。</p>
      {selected === 'reading' && data.reading_recipe
        ? <Reading dish={data.reading_recipe} source={source} search={search.trim()}/>
        : <ReadingSources data={data} search={search.trim()}/>}
    </> : <>
      {matches.map((line, i) => <div key={i} className="adm-transcript-line">
        <TimeLink source={source} start={line.start ?? line.start_time}/><p>{line.text}</p>
      </div>)}
      {!matches.length && <p className="adm-muted">{!cues.length ? '没有可用的同目录字幕，请核对原始资料。' : '没有匹配的字幕。'}</p>}
    </>}
  </aside>;
}
