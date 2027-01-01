import { useEffect, useMemo, useState } from "react";
import { mealSupplies } from "./planning";
import { groceryText } from "./offline";
import type { Recipe } from "./sync";

type Props = {
  order: string; dishes: { recipe: Recipe; multiple: number }[];
  request: typeof fetch; token: string; server: string; inventory: () => void;
};

export function Shopping({ order, dishes, request, token, server, inventory }: Props) {
  const [pantry, setPantry] = useState("");
  const [error, setError] = useState(false);
  const [exported, setExported] = useState("");
  const [checked, setChecked] = useState<string[]>(() => {
    try {
      const old = JSON.parse(localStorage.getItem("kitchen-basket") || "{}");
      return old.order === order && Array.isArray(old.checked) ? old.checked : [];
    } catch { return []; }
  });
  useEffect(() => {
    const controller = new AbortController();
    request(server + "/api/v1/household", { headers: { Authorization: "Bearer " + token }, signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error();
        setPantry((await response.json()).pantry || "");
      }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [request,server,token]);
  const supplies = useMemo(() => mealSupplies(dishes, pantry), [dishes, pantry]);
  const key = (item: typeof supplies[number]) => JSON.stringify([item.name, item.amount, item.sources, item.incomplete]);
  const done = (item: typeof supplies[number]) => checked.includes(key(item));
  function toggle(id: string) {
    const ids = new Set(supplies.map(key));
    const next = (checked.includes(id) ? checked.filter(k => k !== id) : [...checked,id]).filter(k => ids.has(k));
    setChecked(next);
    try { localStorage.setItem("kitchen-basket", JSON.stringify({ order, checked: next })); } catch { /* in memory */ }
  }
  const text = groceryText(supplies, supplies.map(done));
  async function copy() {
    try { await navigator.clipboard.writeText(text); setExported("已复制清单"); }
    catch { setExported("长按下方文字即可复制"); }
  }
  if (!supplies.length) return <p className="hint">这餐还没有可用的用料清单，请核对详细步骤。</p>;
  return <section className="shopping">
    <div className="kickerRow"><h2>采购清单</h2><button onClick={inventory}>管理库存 →</button></div>
    <small>{supplies.filter(done).length} / {supplies.length} 项已核对 · 仅在本机勾选</small>
    <div className="practiceShortcuts">
      <button onClick={() => void copy()}>复制清单</button>
      <a download="本餐采购清单.txt" href={"data:text/plain;charset=utf-8," + encodeURIComponent(text)}>存到本机 ↓</a>
    </div>
    {!!exported && <small role="status">{exported}</small>}
    {exported.startsWith("长按") && <textarea readOnly aria-label="采购清单文字" value={text} onFocus={e => e.target.select()}/>}
    {error && <p>库存暂不可用，已列出全部用料。</p>}
    {["需要购买","检查调料","家中已有"].map((label,i) => {
      const entries = supplies.filter(item => (item.stocked ? 2 : item.spice ? 1 : 0) === i);
      if (!entries.length) return null;
      return <div key={label}><h3>{label}</h3>
        {entries.map(item => <label key={key(item)} className={done(item) ? "isChecked" : ""}>
          <input type="checkbox" checked={done(item)} onChange={() => toggle(key(item))}/>
          <span>{item.name}<small>{item.sources.join("、")}</small></span>
          <b>{item.amount}{item.incomplete && <small>另有用量未注明</small>}</b>
        </label>)}
      </div>;
    })}
  </section>;
}
