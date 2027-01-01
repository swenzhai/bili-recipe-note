import { useEffect, useMemo, useState, type ReactNode } from "react";
import { MENU_PAGE_SIZE, ORDER_CATEGORIES, createMenuIndex, recipeOrderCategories, type OrderCategory } from "./menu";
import { menuSearchName, suggest, type Household } from "./planning";
import { discover, sessionDrafts, localDate, matchesFilter, parseQuery, queryMatches, sortDishes, type Filter, type Meta, type Sort } from "./kitchen";
import FinalEditor from "./FinalEditor";
import { RemovedRecipes } from "./RecipeCandidates";
import QuestionPanel from "./QuestionPanel";
import { Icon, Stars } from "./RecipeControls";
import type { Kitchen } from "./useKitchen";
import type { Practice, Recipe } from "./sync";

export type Tab = "home" | "menu" | "meal" | "mine" | "planner";
export type OpenDish = (id: string, view?: "detail" | "cook" | "practice") => void;
type Picture = (recipe: Recipe) => ReactNode;
type Shared = {
  recipes: Recipe[]; kitchen: Kitchen; picture: Picture; open: OpenDish;
  go: (tab: Tab, filter?: Filter, sort?: Sort) => void;
};
type Browse = Shared & {
  canOrder: boolean; add: (id: string) => void; quantity: (id: string) => number;
  query: string; search: (query: string) => void; filter: Filter; setFilter: (filter: Filter) => void;
  sort: Sort; setSort: (sort: Sort) => void; category: OrderCategory; setCategory: (value: OrderCategory) => void;
};
const menuIndex = createMenuIndex(menuSearchName);
const options: [Filter, string][] = [
  ["all", "全部"], ["ready", "可照做"], ["wanted", "想做"], ["5", "5 星"], ["top", "4 星以上"],
  ["unrated", "未评级"], ["untried", "想做未做"], ["cooked", "做过"], ["regular", "拿手菜"], ["missed", "好久没做"], ["changes", "我的修改"], ["reference", "仅供参考"],
  ["4", "4 星"], ["3", "3 星"], ["2", "2 星"], ["1", "1 星"],
];

export function Readiness({ recipe, meta }: { recipe: Recipe; meta: Meta }) {
  if (recipe.kitchen_conflicts?.length) return <span className="statusLabel reference">底稿有更新</span>;
  if (recipe.kitchen_edition) return <span className="statusLabel edited">家用版{meta.verdict === "reference" && " · 底稿仅供参考"}</span>;
  if (!meta.verdict) return <span className="statusLabel neutral">未评估</span>;
  return <span className={"statusLabel " + meta.verdict}>{meta.verdict === "ready" ? "可照做" : "仅供参考"}</span>;
}

function ListCard({ recipe, props }: { recipe: Recipe; props: Browse }) {
  const { kitchen, picture, open, canOrder, add, quantity } = props;
  const { id, title } = recipe;
  const meta = kitchen.meta(id);
  const count = quantity(id);
  return <article className="menuCard">
    <button className="menuPhoto" aria-label={"查看" + title + "详情"} onClick={() => open(id)}>
      {picture(recipe)}
      {recipe.cover_source_kind === "ai_generated" && <small>AI 示意图</small>}
    </button>
    <div className="menuIntro">
      <button className="menuText" onClick={() => open(id)}>
        <b>{title}</b>
        <span>{[recipe.creator_name || recipe.uploader || recipe.category, recipe.total_time].filter(Boolean).join(" · ")}</span>
        <span className="menuFlags"><Readiness recipe={recipe} meta={meta}/>{!!meta.times && <small>做过 {meta.times} 次</small>}</span>
      </button>
      <Stars title={title} rating={meta.rating} disabled={!kitchen.ready} set={rating => kitchen.update(id, { rating })}/>
    </div>
    <div className="menuActions">
      <button aria-label={title + " 想做"} aria-pressed={meta.wanted} disabled={!kitchen.ready}
        onClick={() => kitchen.update(id, { wanted: !meta.wanted })}><Icon name="ribbon" filled={meta.wanted}/></button>
      {count > 0 && <small>{count} 份</small>}
      <button className="addDish" title="加入本餐" disabled={!canOrder} aria-label={"添加" + title}
        onClick={() => add(id)}><Icon name="plus" size={22}/></button>
    </div>
  </article>;
}

export function Library(props: Browse) {
  const { recipes, kitchen, query, search, filter, setFilter, sort, setSort, category, setCategory } = props;
  const [limit, setLimit] = useState(MENU_PAGE_SIZE);
  const choices: [Filter, string][] = kitchen.owner ? [...options, ["conflict", "对照底稿"]]
    : options.map(([key,label]) => [key, key === "changes" ? "家用版" : label]);
  const parsed = useMemo(() => parseQuery(query, menuSearchName), [query]);
  const { items, counts } = useMemo(() => {
    const counts = new Map<OrderCategory, number>();
    const selected: Recipe[] = [];
    for (const recipe of recipes) {
      if (!matchesFilter(filter, recipe, kitchen.meta(recipe.id))) continue;
      const entry = menuIndex(recipe);
      if (!queryMatches(parsed, entry.search, recipe, kitchen.meta(recipe.id))) continue;
      for (const c of ["全部" as const, ...entry.categories]) counts.set(c, (counts.get(c) || 0) + 1);
      if (category === "全部" || entry.categories.includes(category)) selected.push(recipe);
    }
    return { items: sortDishes(selected, sort, kitchen.meta), counts };
  }, [recipes, kitchen.meta, filter, category, parsed, sort]);
  useEffect(() => { setLimit(MENU_PAGE_SIZE); }, [query, category, filter, sort]);

  return <>
    <div className="libraryHead">
      <label className="searchBar"><Icon name="search"/><input type="search" aria-label="搜菜谱"
        value={query} onChange={event => search(event.target.value)} placeholder="搜菜名、食材、作者或 30 分钟以内"/></label>
      <div className="libraryOptions">
        <select value={category} aria-label="菜品分类" onChange={e => setCategory(e.target.value as OrderCategory)}>
          {ORDER_CATEGORIES.filter(c => counts.get(c) || c === "全部" || c === category).map(c =>
            <option key={c} value={c}>{c === "全部" ? "全部分类" : c} · {counts.get(c) || 0}</option>)}
        </select>
        <select value={sort} aria-label="菜谱排序" onChange={e => setSort(e.target.value as Sort)}>
          <option value="title">默认排序</option><option value="rating">喜爱优先</option>
          <option value="recent">最近更新</option><option value="cooked">最近做过</option>
        </select>
        <span>{items.length} 道</span>
      </div>
      <div className="quickFilters" aria-label="快捷筛选">
        <select className="filterSelect" aria-label="全部筛选条件" value={filter} onChange={event => setFilter(event.target.value as Filter)}>
          {choices.map(([key, label]) => <option value={key} key={key}>{key === "all" ? "筛选" : label}</option>)}
        </select>
        {choices.slice(0, 8).map(([key, label]) =>
        <button key={key} aria-pressed={filter === key} onClick={() => setFilter(filter === key ? "all" : key)}>
          {key === "5" && <Icon name="star" size={14} filled/>}{label}
        </button>)}</div>
    </div>
    {!!parsed.max && <p className="hint">按已标注的总用时筛选，未注明或只有最低用时的菜谱不参与。</p>}
    {(!props.canOrder) && <p className="syncHint">本餐已开始准备，仍可浏览菜谱和单独下厨。</p>}
    <div className="menuGrid">{items.slice(0, limit).map(recipe => <ListCard key={recipe.id} recipe={recipe} props={props}/>)}</div>
    {!items.length && <div className="empty"><p>没有符合这些条件的菜谱。</p>
      <button className="lightButton" onClick={() => { search(""); setCategory("全部"); setFilter("all"); }}>清除筛选</button>
    </div>}
    {items.length > limit && <button className="loadMore" onClick={() => setLimit(limit + MENU_PAGE_SIZE)}>查看更多 · 还剩 {items.length - limit} 道</button>}
  </>;
}

function Row({ item, open, label, picture }: { item: Recipe; open: () => void; label: string; picture: Picture }) {
  return <button className="journalRow" onClick={open}>
    {picture(item)}<span><strong>{item.title}</strong><small>{label || item.creator_name || item.uploader}</small></span>
    <Icon name="arrow" size={16}/>
  </button>;
}

export function Home({ recipes, kitchen, picture, open, go, token, request }: Shared & { token: string; request: typeof fetch }) {
  const [offset, setOffset] = useState(0);
  const [minutes, setMinutes] = useState(0);
  const [family, setFamily] = useState<{ plan: Household; allowed?: Map<string, number> }>();
  const [error, setError] = useState(false);
  const day = localDate();
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const headers = { Authorization: "Bearer " + token, "Content-Type": "application/json" };
    let busy = false;
    async function load() {
      if (busy) return;
      busy = true;
      try {
        const response = await request("/api/v1/household", { headers, signal });
        if (!response.ok) throw new Error();
        const plan: Household = await response.json();
        const avoid = [plan.avoid, ...plan.members.filter(m => m.attending).map(m => m.avoid)].join(" ").trim();
        let allowed: Map<string, number> | undefined;
        if (avoid) {
          const result = await request("/api/v1/recipes/screen", { method: "POST", headers, signal, body: JSON.stringify({ avoid }) });
          if (!result.ok) throw new Error();
          allowed = new Map((await result.json()).items);
        }
        if (!signal.aborted) { setFamily({ plan, allowed }); setError(false); }
      } catch { if (!signal.aborted) { setFamily(undefined); setError(true); } }
      finally { busy = false; }
    }
    void load();
    window.addEventListener("focus", load);
    return () => { controller.abort(); window.removeEventListener("focus", load); };
  }, [request, token]);
  const matches = useMemo(() => new Map((family ? suggest(recipes, family.plan, [], recipeOrderCategories, family.allowed) : [])
    .map(entry => [entry.recipe.id, entry])), [family, recipes]);
  const picks = useMemo(() => kitchen.ready && family ? discover(recipes, kitchen.meta, day, matches, minutes) : [],
    [recipes, kitchen.meta, kitchen.ready, day, matches, minutes, family]);
  const featured = picks[offset % picks.length];
  const resume = recipes.filter(r => kitchen.progress[r.id]).sort((a,b) => kitchen.progress[b.id].at - kitchen.progress[a.id].at);
  const recent = useMemo(() => sortDishes(recipes, "recent", kitchen.meta).slice(0, 4), [recipes, kitchen.meta]);
  const favorites = recipes.filter(r => kitchen.meta(r.id).wanted);
  const counts = recipes.filter(r => kitchen.meta(r.id).rating >= 4).length;
  return <div className="kitchenHome">
    {!!resume.length && <section className="resumeBox">
      <h2>继续下厨</h2>
      {resume.map(r => <Row key={r.id} item={r} picture={picture} open={() => open(r.id, "cook")}
        label={"上次做到第 " + (kitchen.progress[r.id].index + 1) + " 步"}/>)}
    </section>}
    <section>
      <div className="kickerRow"><h2>今天吃什么</h2>
        <div className="pickControls">
        <select value={minutes} aria-label="用时上限" onChange={event => { setMinutes(Number(event.target.value)); setOffset(0); }}>
          <option value={0}>不限时</option>{[15,30,60].map(n => <option key={n} value={n}>{n} 分钟内</option>)}
        </select>
        {picks.length > 1 && <button onClick={() => setOffset(n => n + 1)}><Icon name="shuffle" size={16}/>换一道</button>}
        </div>
      </div>
      {!!minutes && <small className="timeScope">按已标注的总用时推荐，未注明用时的菜暂不参与。</small>}
      {error && <p className="hint">暂时无法核对家庭计划和忌口，已暂停推荐，可以自行选菜。</p>}
      {family && !picks.length && kitchen.ready && !!recipes.length && <p className="hint">暂无符合条件的推荐，试试调整时间或家庭计划。</p>}
      {featured ? <div className="todayPick">
        <button className="pickPhoto" onClick={() => open(featured.recipe.id)} aria-label={"查看" + featured.recipe.title}>
          {picture(featured.recipe)}
          {featured.recipe.cover_source_kind === "ai_generated" && <small>AI 生成示意图</small>}
        </button>
        <div>
          <small>{featured.reason}</small>
          <button className="pickTitle" onClick={() => open(featured.recipe.id)}>{featured.recipe.title}</button>
          <p>{[featured.recipe.creator_name || featured.recipe.uploader, featured.recipe.total_time].filter(Boolean).join(" · ")}</p>
          <button className="pickStart" onClick={() => open(featured.recipe.id, kitchen.meta(featured.recipe.id).verdict === "ready" ? "cook" : "detail")}>
            {kitchen.meta(featured.recipe.id).verdict === "ready" ? "开始烹饪" : "查看做法"}<Icon name="arrow" size={16}/>
          </button>
        </div>
      </div> : <button className="lightButton" onClick={() => go("menu")}>去菜谱库挑一道</button>}
    </section>
    <div className="homeShortcuts">
      <button onClick={() => go("menu", "wanted")}><Icon name="ribbon"/>想做 <small>{favorites.length}</small></button>
      <button onClick={() => go("menu", "top", "rating")}><Icon name="star"/>高星菜 <small>{counts}</small></button>
      <button onClick={() => go("planner")}><Icon name="calendar"/>一周计划</button>
    </div>
    {picks.length > 1 && <section>
      <div className="kickerRow"><h2>再挑几道</h2><button onClick={() => go("menu", "ready")}>可照做 <Icon name="arrow" size={16}/></button></div>
      <div className="morePicks">{picks.filter(p => p !== featured).slice(0,6).map(({recipe, reason}) =>
        <button key={recipe.id} onClick={() => open(recipe.id)}>
          {picture(recipe)}<b>{recipe.title}</b>
          <small>{recipe.cover_source_kind === "ai_generated" ? "AI 示意图 · " : ""}{reason}</small>
        </button>)}</div>
    </section>}
    {!!recent.length && <section>
      <div className="kickerRow"><h2>最近更新</h2><button onClick={() => go("menu", "all", "recent")}>全部菜谱 <Icon name="arrow" size={16}/></button></div>
      {recent.map(r => <Row key={r.id} item={r} picture={picture} open={() => open(r.id)}
        label={[r.creator_name || r.uploader, r.total_time, r.cover_source_kind === "ai_generated" && "AI 示意图"].filter(Boolean).join(" · ")}/>)}
    </section>}
  </div>;
}

export function Mine({ recipes, kitchen, picture, open, go, practices, logout, name, refresh }: Shared & {
  practices: Practice[]; refresh: () => void; logout: () => void; name: string;
}) {
  const [editing, setEditing] = useState("");
  const [removed, setRemoved] = useState(false);
  const [drafts, setDrafts] = useState<ReturnType<typeof sessionDrafts>>([]);
  useEffect(() => {
    const read = () => {
      try { setDrafts(sessionDrafts(sessionStorage, kitchen.owner)); }
      catch { setDrafts([]); }
    };
    read();
    window.addEventListener("kitchen:drafts", read);
    return () => window.removeEventListener("kitchen:drafts", read);
  }, [kitchen.owner]);
  const counts = new Array<number>(6).fill(0);
  const byId = new Map(recipes.map(r => [r.id, r]));
  for (const r of recipes) counts[kitchen.meta(r.id).rating]++;
  const logs = practices.filter(item => byId.has(item.recipe_id)).sort((a,b) => b.cooked_on.localeCompare(a.cooked_on));
  const conflicts = recipes.filter(r => r.kitchen_conflicts?.length).length;
  return <div className="mine">
    <section className="myProfile"><Icon name="person" size={34}/><div><b>{name}</b><small>
      {kitchen.owner ? "管理员 · 星级与想做清单跨设备同步" : "家庭成员 · 使用这台设备的个人偏好"}
    </small></div></section>
    {drafts.some(row => byId.has(row.id)) && <section className="mineLinks">
      <h2>继续上次修改</h2>
      <small>草稿只保留在当前标签页，保存后才会同步。</small>
      {drafts.filter(row => byId.has(row.id)).map(row =>
        <button key={row.id + row.final} onClick={() => row.final ? setEditing(row.id) : open(row.id, "practice")}>
          <span>{byId.get(row.id)?.title} · {row.final ? "最终版草稿" : "心得草稿"}</span><Icon name="arrow" size={17}/>
        </button>)}
    </section>}
    {editing && kitchen.owner && <FinalEditor id={editing} close={() => setEditing("")}
      saved={() => { setEditing(""); refresh(); }}/>}
    {removed && kitchen.owner && <RemovedRecipes close={() => setRemoved(false)} refresh={refresh}/>}
    <section className="ratingBoard"><h2>我的喜爱程度</h2>
      {[5,4,3,2,1,0].map(n => <button key={n} onClick={() => go("menu", n === 0 ? "unrated" : String(n) as Filter)}>
        <span>{n > 0 ? "★".repeat(n) : <small>未评级</small>}</span>
        <i><i style={{width: (counts[n] / Math.max(...counts, 1)) * 100 + "%"}}/></i><b>{counts[n]}</b>
      </button>)}
      <small>点星星即可评级，再点同一颗取消。1 星菜保留在库里，推荐时会跳过。</small>
    </section>
    {kitchen.owner && <QuestionPanel refresh={refresh} show={id => {
      if (byId.has(id)) open(id);
      else window.location.assign("/admin/recipes/" + encodeURIComponent(id));
    }}/>}
    <section className="mineLinks">
      <button onClick={() => go("menu","wanted")}>想做清单 <Icon name="arrow" size={17}/></button>
      <button onClick={() => go("menu","regular","rating")}>拿手菜 · 高星且至少两次效果好 <Icon name="arrow" size={17}/></button>
      <button onClick={() => go("menu","missed","cooked")}>一个月没做的高星菜 <Icon name="arrow" size={17}/></button>
      <button onClick={() => go("planner")}>家庭计划与库存 <Icon name="arrow" size={17}/></button>
      {kitchen.owner && <>
        <button onClick={() => go("menu","changes")}>修改过的菜谱 <Icon name="arrow" size={17}/></button>
        <button onClick={() => setRemoved(true)}>已移出的菜谱 <Icon name="arrow" size={17}/></button>
        {!!conflicts && <button onClick={() => go("menu","conflict")}>底稿变化，需核对家用版 · {conflicts} 道 <Icon name="arrow" size={17}/></button>}
      </>}
      {kitchen.owner && <><a href="/admin/tasks">处理进度 <Icon name="arrow" size={17}/></a>
        <a href="/admin/settings?tab=storage">存储与备份 <Icon name="arrow" size={17}/></a></>}
      <a href={kitchen.owner ? "/admin/" : "/?owner=1"}>{kitchen.owner ? "管理厨房与处理记录" : "管理员登录"}<Icon name="arrow" size={17}/></a>
    </section>
    <section><div className="kickerRow"><h2>家庭实践记录</h2>
      <button onClick={() => go("menu","cooked","cooked")}>做过的菜 <Icon name="arrow" size={16}/></button></div>
      {!logs.length && <p className="hint">做完一道菜，记下这次的用量和下次想改的地方。</p>}
      {logs.slice(0,12).map(log => <Row key={log.id} item={byId.get(log.recipe_id)!} picture={picture}
        label={[log.cooked_on, log.notes].filter(Boolean).join(" · ")} open={() => open(log.recipe_id, "practice")}/>)}
    </section>
    <details className="installKitchen">
      <summary>添加到主屏幕与离线查看</summary>
      <p>在手机浏览器打开厨房。iPhone 在 Safari 的分享菜单选择“添加到主屏幕”，安卓在浏览器菜单里选择“添加到主屏幕”或“安装”。</p>
      <p>出门前，在菜谱详情点“生成离线版”，再点“保存到本机”。本餐的采购清单也能单独下载。副本保存在本机，更新菜谱后需要重新保存。</p>
      <p>打开厨房需要能连上家庭服务器。已提交但未同步的星级和心得会在重新连接后重试。</p>
    </details>
    <button className="lightButton" onClick={logout}>退出登录</button>
  </div>;
}
