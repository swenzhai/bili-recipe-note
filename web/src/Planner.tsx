import { useEffect, useMemo, useState } from 'react';
import { recipeOrderCategories } from './menu';
import { planWeek, shoppingList, suggest, type Household, type Member } from './planning';
import type { Meal, Recipe } from './sync';
import './planning.css';

type Props = {
  preference: (id: string) => import('./kitchen').Meta;
  recipes: Recipe[]; request: typeof fetch; server: string; token: string; canOrder: boolean;
  open: (id: string) => void; order: (id: string) => void; dirty: boolean; setDirty: (dirty: boolean) => void;
};

function dateLabel(start: string, offset: number) {
  const date = new Date(`${start}T12:00:00`);
  date.setDate(date.getDate() + offset);
  return date.toLocaleDateString('zh-CN', { weekday: 'short', month: 'numeric', day: 'numeric' });
}

export default function Planner({ preference, recipes, request, server, token, canOrder, open, order, dirty, setDirty }: Props) {
  const [plan, setPlan] = useState<Household>();
  const [history, setHistory] = useState<Meal[]>([]);
  const [message, setMessage] = useState('');
  const [readyOnly, setReadyOnly] = useState(false);
  const [search, setSearch] = useState('');
  const [busy, setBusy] = useState(false);
  const [day, setDay] = useState(0);
  const endpoint = `${server}/api/v1/household`;
  const headers = { Authorization: `Bearer ${token}` };
  async function sync(save: boolean) {
    if (!save && dirty && !window.confirm('放弃未保存的修改，载入家庭共享计划？')) return;
    setBusy(true);
    try {
      const response = await request(endpoint, save ? { method: 'PUT', headers: { ...headers, 'Content-Type': 'application/json' }, body: JSON.stringify(plan) } : { headers });
      if (response.status === 409) return setMessage('家人已更新计划。当前修改仍在本页，请记录需要保留的内容后重新载入。');
      if (response.status === 422) return setMessage('请检查日期、人数和成员姓名。');
      if (!response.ok) throw new Error();
      setPlan(await response.json());
      setDirty(false);
      setMessage(save ? '家庭计划已保存' : '');
      if (!save) {
        try {
          const recent = await request(`${server}/api/v1/meal-history?limit=5`, { headers });
          if (!recent.ok) throw new Error();
          setHistory((await recent.json()).meals);
        } catch { setHistory([]); setMessage('暂时无法读取最近五餐。'); }
      }
    } catch { setMessage(save ? '未能保存，修改仍在本页。' : '无法载入家庭计划，请联网重试。'); }
    finally { setBusy(false); }
  }
  useEffect(() => { void sync(false); }, [server, token]);
  const avoid = plan ? [plan.avoid, ...plan.members.filter(member => member.attending).map(member => member.avoid)].join(' ').trim() : '';
  const [checked, setChecked] = useState<{ avoid: string; revisions: Map<string, number> }>();
  const latestRevision = useMemo(() => recipes.reduce((latest, item) => Math.max(latest, item.menu_revision || 0), 0), [recipes]);
  useEffect(() => {
    if (!avoid) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const response = await request(`${server}/api/v1/recipes/screen`, { method: 'POST', signal: controller.signal,
          headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }, body: JSON.stringify({ avoid }) });
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (!controller.signal.aborted) setChecked({ avoid, revisions: new Map(data.items) });
      } catch { if (!controller.signal.aborted) setMessage('忌口筛选暂时不可用，仅显示已下载详情的匹配菜谱。'); }
    }, 400);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [avoid, server, token, latestRevision, recipes.length]);
  const ranked = useMemo(() => plan ? suggest(recipes, plan, history, recipeOrderCategories,
    checked?.avoid === avoid ? checked.revisions : undefined, preference) : [], [recipes, plan, history, avoid, checked, preference]);
  // Keep explicitly chosen dishes visible even when their rating changes. The same avoid checks still apply.
  const byId = useMemo(() => {
    const chosen = new Set(plan?.days.flat());
    return new Map((plan ? suggest(recipes.filter(item => chosen.has(item.id)), plan, history, recipeOrderCategories,
      checked?.avoid === avoid ? checked.revisions : undefined, preference, true) : []).map(item => [item.recipe.id, item]));
  }, [recipes, plan, history, avoid, checked, preference]);
  if (!plan) return <section><p>{message || '正在载入家庭计划…'}</p>{!busy && <button onClick={() => void sync(false)}>重新载入</button>}</section>;
  const change = (patch: Partial<Household>) => { setPlan({ ...plan, ...patch }); setDirty(true); setMessage(''); };
  const editMember = (index: number, patch: Partial<Member>) => change({ members: plan.members.map((member, key) => key === index ? { ...member, ...patch } : member) });
  const updateDay = (ids: string[]) => change({ days: plan.days.map((items, index) => index === day ? ids : items) });
  const selected = plan.days[day];
  const results = ranked.filter(item => (!readyOnly || item.ready) && item.recipe.title.includes(search.trim()));
  const shopping = shoppingList(plan.days, recipes, plan.pantry);
  return <fieldset disabled={busy} className="planner">
    <div className="planRow"><button onClick={() => void sync(false)}>重新载入</button><button disabled={!dirty} onClick={() => void sync(true)}>{dirty ? '保存家庭计划' : '已同步'}</button></div>
    {message && <p role="status">{message}</p>}
    <section>
      <h2>今天吃什么</h2>
      <div className="planFields"><label>用餐人数<input type="number" min="1" max="24" value={plan.people || ''} onChange={event => change({ people: Number(event.target.value) })}/></label>
        <label>口味偏好<input value={plan.tastes} maxLength={300} placeholder="清淡、酸甜" onChange={event => change({ tastes: event.target.value })}/></label></div>
      <label>全家忌口<input value={plan.avoid} maxLength={300} placeholder="用逗号分隔" onChange={event => change({ avoid: event.target.value })}/></label>
      <details><summary>家庭成员 · {plan.members.filter(member => member.attending).length} 人参加</summary>
        {plan.members.map((member, index) => <div key={index} className="memberFields">
          <label><input type="checkbox" checked={member.attending} onChange={event => editMember(index, { attending: event.target.checked })}/> 参加用餐</label>
          {([['name', '称呼'], ['likes', '喜欢'], ['dislikes', '不喜欢'], ['avoid', '过敏或忌口']] as const).map(([key, label]) => <label key={key}>{label}<input maxLength={key === 'name' ? 40 : 300} value={member[key]} onChange={event => editMember(index, { [key]: event.target.value })}/></label>)}
          <button onClick={() => change({ members: plan.members.filter((_, key) => key !== index) })}>移除成员</button>
        </div>)}
        <button disabled={plan.members.length >= 24} onClick={() => change({ members: [...plan.members, { name: '', attending: true, likes: '', dislikes: '', avoid: '' }] })}>添加成员</button>
      </details>
      <small>所有点餐设备可查看这些设置。忌口仅按菜谱文字筛选，可能漏掉别名和未列出的配料，过敏者请逐项核实。</small>
      <label>冰箱和调料架<textarea maxLength={3000} placeholder="鸡蛋、番茄、盐" value={plan.pantry} onChange={event => change({ pantry: event.target.value })}/></label>
      <label><input type="checkbox" checked={readyOnly} onChange={event => setReadyOnly(event.target.checked)}/> 只看材料名都匹配的菜</label>
      <input aria-label="查找推荐菜" value={search} placeholder="按菜名查找" onChange={event => setSearch(event.target.value)}/>
      <div className="suggestions">{results.slice(0, 10).map(({ recipe, role, known, missing, liked, disliked, eaten }) => <div key={recipe.id}>
        <button className="planTitle" onClick={() => open(recipe.id)}>{recipe.title} ›</button>
        <small>{[role, recipe.servings, ...liked, disliked && '有成员不喜欢', eaten && '近五餐吃过'].filter(Boolean).join(' · ')}</small>
        <p>{!known ? '材料待核对' : missing.length ? `还缺 ${missing.join('、')}` : '材料名齐全，请核对余量'}</p>
        <div className="planRow"><button disabled={!canOrder} onClick={() => order(recipe.id)}>加入本餐</button>
          <button disabled={selected.includes(recipe.id) || selected.length >= 12} onClick={() => updateDay([...selected, recipe.id])}>{selected.includes(recipe.id) ? '已安排' : `加入${dateLabel(plan.start, day)}`}</button></div>
      </div>)}</div>
      {!results.length && <p>当前没有匹配的菜。有忌口时需等菜谱详情加载完成。</p>}
    </section>
    <section><h2>一周菜单</h2>
      <label>开始日期<input type="date" value={plan.start} onChange={event => event.target.value && change({ start: event.target.value })}/></label>
      <button disabled={!results.length || !plan.people} onClick={() => {
        if (!plan.days.some(items => items.length) || window.confirm('按当前筛选重新安排七天菜单？')) change({ days: planWeek(results, plan.people) });
      }}>搭配七天荤素和主食</button>
      <div className="weekStrip">{plan.days.map((ids, index) => <button key={index} aria-pressed={index === day} onClick={() => setDay(index)}>{dateLabel(plan.start, index)}<br/>{ids.length} 道</button>)}</div>
      {selected.map((id, index) => <div className="planRow" key={index}>
        <button className="planTitle" disabled={!byId.has(id)} onClick={() => open(id)}>{byId.get(id)?.recipe.title || '已下架、未同步或与忌口冲突'}</button>
        <button onClick={() => updateDay(selected.filter((_, key) => index !== key))}>移除</button></div>)}
      {!selected.length && <p>从推荐中选择想吃的菜，加入这一天。</p>}
    </section>
    <section><h2>一周采购清单</h2><small>每道按原配方一份累计，已备材料仍需核对余量。</small>
      {plan.days.flat().some(id => !byId.has(id)) && <p role="alert">计划含未同步、不可用或与忌口冲突的菜，请核对菜单后再采购。</p>}
      {shopping.map(item => <label className="planRow" key={`${item.name}-${item.amount}`}><input type="checkbox"/>{item.name}{item.stocked && '（已备）'}<b>{item.amount}</b></label>)}
    </section>
    <button disabled={!dirty} onClick={() => void sync(true)}>保存家庭计划</button>
  </fieldset>;
}
