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

// The reading prompt numbers original transcript cues from zero. Preserve indices during search.
export function questionLines(question: string, count: number): number[] {
  const indices = new Set<number>();
  for (const match of question.matchAll(/第([\d、至—到~～-]+)行/g)) {
    for (const group of match[1].split('、')) {
      const span = /^(\d+)(?:[至—到~～-](\d+))?$/.exec(group);
      if (!span) continue;
      const first = Number(span[1]), last = Number(span[2] ?? span[1]);
      if (last >= count || last < first) continue;
      for (let i = first; i <= last; i++) indices.add(i);
    }
  }
  return [...indices];
}

function CueLine({ line, index, source }: { line: Cue; index?: number; source?: string }) {
  return <div className="adm-transcript-line">
    {index !== undefined && <small>第{index}行 </small>}
    <TimeLink source={source} start={line.start ?? line.start_time}/><p>{line.text}</p>
  </div>;
}

export function ReadingQuestion({ text, cues, source }: { text: string; cues: Cue[]; source?: string }) {
  const lines = questionLines(text, cues.length).filter(index => typeof cues[index]?.text === 'string');
  return <div className="adm-notice">{text}
    {!!lines.length && <details>
      <summary>对照原始字幕（{lines.length} 行）</summary>
      {lines.map(index => <CueLine key={index} index={index} line={cues[index]} source={source}/>)}
    </details>}
  </div>;
}

function Reading({ dish, source, search, cues }: {
  dish: RecipeDocument; source?: string; search: string; cues: Cue[];
}) {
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
    {(dish.uncertain_points || []).map((question, i) =>
      <ReadingQuestion key={i} text={question} source={source} cues={cues}/>)}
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
  const notes = (data.frame_notes || []).filter(note =>
    [note.text, ...note.frames.flatMap(frame => [frame.caption, String(frame.page ?? '')])].some(value => value.includes(search)));
  return <>
    {notes.map((note, i) => <div key={`frame-${i}`} className="adm-transcript-line">
      <strong>{note.frames[0]?.page != null ? '对照原书' : '对照原片'}</strong><p>{note.text}</p>
      {note.frames.map((frame, pos) => {
        const image = frame.page != null
          ? data.supplemental_images?.find(item => item.index === frame.step && item.page === frame.page
            && frame.sha256 && item.sha256 === frame.sha256)
          : data.step_images?.find(item => item.index === frame.step);
        return <div key={pos}>
          <small>{frame.page != null && `PDF 第 ${frame.page} 页 · `}原稿第 {frame.step + 1} 步 · {frame.caption}</small>
          {image && <a href={image.url} target="_blank" rel="noreferrer" aria-label="放大查看原始依据">
            <img className="adm-source-image" src={image.url} alt={frame.page != null ? `第 ${frame.page} 页书页摘图` : `第 ${frame.step + 1} 步原片截图`} loading="lazy"/>
          </a>}
        </div>;
      })}
    </div>)}
    {rows.map((row, i) => <div className="adm-transcript-line" key={i}>
      <strong>{row.archived && '同源存档'}{row.kind === 'page' ? `原书第 ${row.page} 页` : labels[row.kind]}</strong>{' '}
      <TimeLink source={source} start={row.start}/>
      {row.url && <a href={row.url} target="_blank" rel="noreferrer" aria-label="放大查看原始依据">
        <img className="adm-source-image" src={row.url} alt={row.kind === 'page' ? '书页摘图' : '原片截图'} loading="lazy"/>
      </a>}
      <p>{row.text}</p>
      {row.used_by.length > 0 && <small>用于{row.used_by.join('、')}</small>}
    </div>)}
    {!rows.length && !notes.length && <p className="adm-muted">没有匹配的补充依据。</p>}
  </>;
}

export function EvidencePanel({ data, quotes = [] }: { data: RecipeDetail; quotes?: Cue[] }) {
  const cues: Cue[] = Array.isArray(data.transcript) ? data.transcript : [];
  const hasSources = Boolean(data.reading_sources?.length || data.frame_notes?.length);
  const source = safeUrl(data.recipe.source_url);
  const kinds = [
    ['transcript', '原始字幕'],
    ...(quotes.length ? [['quotes', '分类引文']] : []),
    ...(data.reading_recipe ? [['reading', '整理稿']] : []),
    ...(hasSources ? [['sources', '补充依据']] : []),
  ];
  const [mode, setMode] = useState(!cues.length && hasSources ? 'sources' : 'transcript');
  const [search, setSearch] = useState('');
  const selected = kinds.some(([key]) => key === mode) ? mode : 'transcript';
  const query = search.trim();
  const requested = selected === 'transcript' ? /^(?:#(\d+)|第(\d+)行)$/.exec(query) : null;
  const matches = (selected === 'quotes' ? quotes : cues).map((line, index) => ({ line, index }))
    .filter(({ line, index }) => typeof line?.text === 'string' && (requested
      ? index === Number(requested[1] || requested[2]) : line.text.includes(query)));
  return <aside className="adm-panel adm-transcript">
    <div className="adm-source-picker">
      <div className="adm-actions" role="group" aria-label="切换核对资料">
        {kinds.map(([key, label]) => <button key={key} aria-pressed={selected === key}
          className={`adm-btn small ${selected === key ? 'primary' : 'secondary'}`}
          onClick={() => { setMode(key); setSearch(''); }}>{label}</button>)}
      </div>
      <input aria-label="搜索核对资料" placeholder={selected === 'transcript' ? '搜索字幕或输入第12行' : '搜索当前资料'} value={search} onChange={event => setSearch(event.target.value)}/>
    </div>
    {selected === 'reading' || selected === 'sources' ? <>
      <p className="adm-muted">整理稿和补充依据仅供对照。人工核对仍针对原稿，画面或书页依据请写入核对说明。</p>
      {selected === 'reading' && data.reading_recipe
        ? <Reading dish={data.reading_recipe} source={source} search={query} cues={cues}/>
        : <ReadingSources data={data} search={search.trim()}/>}
    </> : <>
      {matches.map(({ line, index }) =>
        <CueLine key={index} line={line} index={selected === 'transcript' ? index : undefined} source={source}/>)}
      {!matches.length && <p className="adm-muted">{!cues.length ? '没有可用的同目录字幕，请核对原始资料。' : '没有匹配的字幕。'}</p>}
    </>}
  </aside>;
}
