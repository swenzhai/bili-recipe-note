import { useState } from "react";
import { safeUrl } from "./api";
import "./creator-guide.css";

type Video = {
  title: string; url: string; episode?: number | null;
  chapter?: { start: number; duration: number };
};
export type Guide = {
  profile_url: string; collection?: { name: string; url: string; total: number }; videos: Video[];
};
type Filter = "all" | "series" | "extra" | "missing";

function time(seconds: number) {
  return [Math.floor(seconds / 60), seconds % 60].map(n => String(n).padStart(2, "0")).join(":");
}

export function matchingVideos(guide: Guide, query: string, filter: Filter, missing?: Set<string>) {
  const term = query.toLowerCase().trim();
  const episode = guide.collection && /^(?:第\s*)?(\d+)\s*集?$/.exec(term);
  const words = term.split(/\s+/);
  const list = guide.videos.filter(video => {
    if (episode && Number(episode[1]) !== video.episode) return false;
    if (filter === "series" && !video.episode) return false;
    if (filter === "extra" && video.episode) return false;
    if (filter === "missing" && !missing?.has(video.url)) return false;
    return !!episode || words.every(word => video.title.toLowerCase().includes(word));
  });
  return filter === "series" ? list.sort((a, b) => a.episode! - b.episode!) : list;
}

type Props = {
  guide: Guide; name: string; additions?: string[]; busy: boolean; checking: boolean;
  check: () => void; load: (urls: string[]) => void; close: () => void;
};

export default function CreatorGuide({ guide, name, additions, busy, checking, check, load, close }: Props) {
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(new Set<string>());
  const missing = additions ? new Set(additions) : undefined;
  const series = guide.collection;
  const filters: [Filter,string,number][] = [["all","全部",guide.videos.length]];
  if (series) {
    filters.push(["series","合集", series.total]);
    if (series.total < guide.videos.length) filters.push(["extra","主页补充",guide.videos.length - series.total]);
  }
  if (missing) filters.push(["missing","待整理",missing.size]);
  const active = filter === "missing" && !missing ? "all" : filter;
  const visible = matchingVideos(guide, query, active, missing);
  const all = !!visible.length && visible.every(v => selected.has(v.url));
  const chosen = guide.videos.filter(v => selected.has(v.url));
  function mark(videos: Video[], checked: boolean) {
    const next = new Set(selected);
    videos.forEach(v => { if (checked) next.add(v.url); else next.delete(v.url); });
    setSelected(next);
  }
  return <section className="adm-panel adm-video-guide" aria-label={name + "的抖音选集"}>
    <div className="adm-section-head">
      <div><p className="adm-eyebrow">抖音 · 已核对的做饭视频</p>
        <h1>{name}{series && ` · ${series.name}`}</h1></div>
      <div className="adm-actions">
        <a target="_blank" rel="noreferrer" href={`/?owner=1&view=menu&q=${encodeURIComponent(name)}`}>看已上架菜谱 ↗</a>
        {series && <a target="_blank" rel="noreferrer" href={safeUrl(series.url)}>原合集 ↗</a>}
        <a target="_blank" rel="noreferrer" href={safeUrl(guide.profile_url)}>作者主页 ↗</a>
        <button className="adm-btn small secondary" type="button" onClick={close}>收起</button>
      </div>
    </div>
    <p className="adm-muted">{series && "时间点仅供回看。"}勾选后载入链接，点「开始整理」按菜拆分。</p>
    <div className="guide-tools">
      <div className="adm-actions" role="group" aria-label="视频范围">
        {filters.map(([id,label,count]) => <button className="adm-btn small secondary" key={id}
          aria-pressed={id === active}
          onClick={() => setFilter(id)}>{label} {count}</button>)}
        <button className="adm-text-button" disabled={busy || checking} onClick={check}>
          {checking ? "比对中…" : missing ? "重新检查" : "检查缺少的菜谱"}</button>
      </div>
      <input type="search" aria-label="搜索菜名或集数" placeholder={series ? "搜索菜名或集数" : "搜索菜名"}
        value={query} onChange={event => setQuery(event.target.value)}/>
    </div>
    <div className="guide-list">
      {!visible.length && <p className="adm-muted">{active === "missing" && !missing?.size ? "当前清单没有缺少的做法。" : "没有匹配的视频，试试其他菜名。"}</p>}
      {visible.map(video => <div className="guide-row" key={video.url}>
        <label>
          <input type="checkbox" checked={selected.has(video.url)} onChange={event => mark([video], event.target.checked)}/>
          <span>{series && <small>{video.episode ? `第 ${video.episode} 集` : "主页补充"}</small>}
            <strong>{video.title}</strong>
            {video.chapter && <span className="guide-time">从 {time(video.chapter.start)} 看起 · <span>全长 {time(video.chapter.duration)}</span></span>}
            {missing && <small>{missing.has(video.url) ? "待整理" : "已处理或跳过"}</small>}
          </span>
        </label>
        <a href={safeUrl(video.url)} target="_blank" rel="noreferrer" aria-label={video.title + " · 打开抖音原片"}>原片 ↗</a>
      </div>)}
    </div>
    <div className="guide-foot">
      <div className="adm-actions">
        <button className="adm-text-button" disabled={!visible.length} onClick={() => mark(visible,!all)}>
          {all ? "取消当前选择" : "全选当前结果"} ({visible.length})</button>
        {chosen.length > 0 && <button className="adm-text-button" onClick={() => setSelected(new Set())}>清空选择</button>}
      </div>
      <button type="button" className="adm-btn primary" disabled={busy || !chosen.length}
        onClick={() => load(chosen.map(v => v.url))}>载入已选 {chosen.length} 条</button>
    </div>
  </section>;
}
