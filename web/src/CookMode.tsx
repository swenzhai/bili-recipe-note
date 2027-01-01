import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { cookSignature, scaled, stepSupplies, timerLabel, timerOptions, type Progress } from "./kitchen";
import { EvidenceText, safeSourceUrl } from "./RecipeContent";
import { Icon } from "./RecipeControls";
import type { Recipe } from "./sync";
import type { ShowTimers } from "./KitchenTimers";
import "./cook.css";

function useScreenLock() {
  const [enabled, setEnabled] = useState(true);
  const [kept, setKept] = useState(false);
  const supported = !!navigator.wakeLock;
  useEffect(() => {
    if (!supported || !enabled) return;
    let lock: WakeLockSentinel | undefined, stopped = false, waiting = false;
    async function request() {
      if (document.hidden || waiting || (lock && !lock.released)) return;
      waiting = true;
      try {
        const acquired = await navigator.wakeLock.request("screen");
        if (stopped) { await acquired.release(); return; }
        lock = acquired;
        setKept(true);
        lock.addEventListener("release", () => { if (!stopped && lock === acquired) setKept(false); });
      } catch { if (!stopped) setKept(false); }
      finally { waiting = false; }
    }
    void request();
    document.addEventListener("visibilitychange", request);
    return () => {
      stopped = true;
      document.removeEventListener("visibilitychange", request);
      void lock?.release().catch(() => {});
    };
  }, [supported, enabled]);
  if (!supported) return null;
  return <button className="wakeToggle" aria-pressed={kept && enabled} onClick={() => {
    setKept(false); setEnabled(value => !value);
  }}>{enabled ? kept ? "已常亮" : "未获得常亮权限" : "屏幕常亮"}</button>;
}

export function Supplies({ recipe, multiplier = 1, checked, toggle }: {
  recipe: Recipe; multiplier?: number; checked?: string[]; toggle?: (id: string) => void;
}) {
  return <div className="cookSupplies">
    {(["ingredients", "seasonings"] as const).map(section => recipe[section]?.length ?
      <div key={section}><b>{section === "ingredients" ? "主要食材" : "调料"}</b>
        {recipe[section]?.map((item, i) => {
          const id = section + i;
          const raw = item.amount || "";
          const amount = scaled(raw, multiplier);
          return <label key={id} className={checked?.includes(id) ? "isChecked" : ""}>
            {toggle && <input type="checkbox" checked={checked?.includes(id) || false} onChange={() => toggle(id)}/>}
            <span>{item.name || "用料"}{(item.stage || item.note) && <small>{[item.stage,item.note].filter(Boolean).join(" · ")}</small>}</span>
            {!!amount && <strong>{amount}{multiplier !== 1 && amount === raw && <small>原方</small>}</strong>}
          </label>;
        })}
      </div> : null)}
  </div>;
}

function stepLink(recipe: Recipe, time?: number) {
  const address = safeSourceUrl(recipe.source_url);
  if (!address) return;
  const link = new URL(address);
  if (typeof time === "number" && Number.isFinite(time) && time >= 0 && /(^|\.)bilibili\.com$/i.test(link.hostname)) {
    link.searchParams.set("t", String(Math.floor(time)));
    return { href: link.href, timed: true };
  }
  return { href: link.href, timed: false };
}

export default function CookMode({ recipe, initial, multiplier, remember, other, choose, timers, image, finish, close, warning, log }: {
  recipe: Recipe; initial?: Progress; multiplier?: number; remember: (next?: Progress) => void;
  other?: Recipe[]; choose?: (id: string) => void; timers: ShowTimers;
  image: (index: number) => ReactNode; finish: (note: string) => void; close: () => void; warning?: string; log?: string;
}) {
  const steps = recipe.steps!;
  const signature = useMemo(() => cookSignature(recipe), [recipe]);
  const compatible = initial?.signature === signature && Array.isArray(initial.checked)
    && Number.isInteger(initial.index) && initial.index >= 0 && initial.multiplier > 0 && initial.multiplier <= 50;
  const [index, setIndex] = useState(() => compatible ? Math.min(initial.index, steps.length - 1) : 0);
  const [amount, setAmount] = useState(compatible ? initial.multiplier : multiplier || 1);
  const [checks, setChecks] = useState<string[]>(compatible ? initial.checked : []);
  const [changed, setChanged] = useState(Boolean(initial && !compatible));
  const [note, setNote] = useState(typeof initial?.note === "string" ? initial.note : "");
  const [record, setRecord] = useState(false);
  const [options, setOptions] = useState(false);
  const [pantry, setPantry] = useState(false);
  const [ending, setEnding] = useState(false);
  const stayOn = useScreenLock();
  const dialog = useRef<HTMLDialogElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const start = useRef<[number,number] | null>(null);
  const save = useRef(remember);
  save.current = remember;
  const step = steps[index];
  const link = stepLink(recipe, step.start_time);
  const times = timerOptions(step);
  const materials = stepSupplies(recipe, step);
  const finished = index === steps.length - 1;
  const notes = recipe.uncertain_points || [];
  useEffect(() => {
    const el = dialog.current;
    const old = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    el?.showModal();
    return () => { el?.close(); document.body.style.overflow = old; };
  }, []);
  useEffect(() => {
    if (!ending) save.current({ signature, at: Date.now(), multiplier: amount, index, checked: checks, note });
  }, [index, amount, checks, signature, note, ending]);
  useEffect(() => { content.current?.scrollTo(0, 0); }, [index, pantry]);
  function jump(next: number) {
    setOptions(false); setPantry(false);
    setIndex(Math.max(0, Math.min(steps.length - 1, next)));
  }
  function done() {
    setEnding(true); save.current(); finish(note);
  }
  return <dialog className="cookDialog" aria-label={"正在做" + recipe.title} ref={dialog}
    onCancel={event => { event.preventDefault(); close(); }}
    onKeyDown={e => {
      if (/INPUT|TEXTAREA|SELECT/.test((e.target as Element).tagName)) return;
      if (e.key === "ArrowRight") jump(index + 1);
      if (e.key === "ArrowLeft") jump(index - 1);
    }}>
    <div className="cookStage">
      <div className="cookTop">
        <button onClick={close} aria-label="暂离烹饪"><Icon name="back"/></button>
        <button className="cookTitle" onClick={() => setOptions(o => !o)} aria-expanded={options}>
          {recipe.title} <small>⌄</small></button>
        <button onClick={() => timers()}><Icon name="clock" size={17}/>计时</button>
      </div>
      <progress max={steps.length} value={index + 1}/>
      <div ref={content} className="cookContent"
        onTouchStart={e => {
          if ((e.target as Element).closest("button,input,textarea,select,a,summary")) return;
          start.current = e.touches.length === 1 ? [e.touches[0].clientX,e.touches[0].clientY] : null;
        }}
        onTouchCancel={() => { start.current = null; }}
        onTouchEnd={e => {
          const origin = start.current; start.current = null;
          if (!origin || e.changedTouches.length !== 1 || pantry || options || record) return;
          const dx = e.changedTouches[0].clientX - origin[0], dy = e.changedTouches[0].clientY - origin[1];
          if (Math.abs(dx) > Math.max(66, 1.6 * Math.abs(dy))) jump(index + (dx > 0 ? -1 : 1));
        }}>
        {options && <section className="cookOptions">
          {other?.length && choose ? <><b>切换菜谱</b>{other.map(item =>
            <button key={item.id} onClick={() => choose(item.id)}>{item.title} <Icon name="arrow" size={16}/></button>)}</> : null}
          <b>跳到步骤</b>
          {steps.map((s, i) => <button key={i} onClick={() => jump(i)}>{i + 1}　{s.title || s.action?.slice(0, 20)}</button>)}
        </section>}
        <div className="cookTabs">
          <button aria-pressed={!pantry} onClick={() => { setPantry(false); setOptions(false); }}>第 {index + 1} / {steps.length} 步</button>
          <button aria-pressed={pantry} onClick={() => { setPantry(true); setOptions(false); }}>备料 · {amount} 倍</button>
          {stayOn}
        </div>
        {changed && <button className="cookNotice" onClick={() => setChanged(false)}>菜谱有变动，已从第一步开始。知道了</button>}
        {warning && <p className="cookNotice">{warning}</p>}
        {pantry ? <>
          <div className="cookScale"><b>调整份量</b>
            <button aria-label="减少半份" disabled={amount <= 0.5} onClick={() => setAmount(amount - 0.5)}>−</button>
            <span>{amount} 倍</span><button aria-label="增加半份" disabled={amount >= 50} onClick={() => setAmount(amount + 0.5)}>＋</button>
          </div>
          {amount !== 1 && <p className="cookCaption">仅换算清单中明确的数字。步骤、附注与其它用量按原方保留。</p>}
          <Supplies recipe={recipe} multiplier={amount} checked={checks} toggle={id => setChecks(old => old.includes(id) ? old.filter(k => k !== id) : [...old,id])}/>
          {recipe.prep_items?.map((text,i) => <p key={i}>{text}</p>)}
        </> : <section className="cookStep" aria-live="polite">
          <h2>{step.title || "第 " + (index + 1) + " 步"}</h2>
          {!!step.action && <p className="cookAction">{step.action}</p>}
          {(step.heat || step.duration) && <p className="cookCaption">{[step.heat,step.duration].filter(Boolean).join(" · ")}</p>}
          {!!times.length && <div className="cookTimes">{times.map(seconds =>
            <button key={seconds} onClick={() => timers({ label: recipe.title + " · " + (step.title || "第" + (index + 1) + "步"), seconds })}>
              <Icon name="clock"/>计时 {timerLabel(seconds)}
            </button>)}</div>}
          {!!materials.length && <div className="cookMatches"><small>本步骤提到的用料 · 全菜用量{amount !== 1 && ` × ${amount}（只换算明确数字）`}</small>
            <p>{materials.map(m => [m.name,scaled(m.amount || "", amount),m.stage && "（" + m.stage + "）"].filter(Boolean).join(" ")).join("　")}</p></div>}
          {step.tips && <p className="cookTip">{step.tips}</p>}
          {link ? <a className="cookImage" href={link.href} target="_blank" rel="noreferrer">
            {image(index)}<small>{link.timed ? "回看这一步" : "查看原视频"} ↗</small>
          </a> : <div className="cookImage">{image(index)}</div>}
        </section>}
        {log && <p className="cookTip">上次心得　{log}</p>}
        {!!notes.length && <details className="cookNotes"><summary>整理说明 · {notes.length}</summary>
          {notes.map((text, i) => <p key={i}><EvidenceText text={text}/></p>)}</details>}
        {record && <textarea autoFocus value={note} rows={3} maxLength={2000} aria-label="下厨随手记"
          placeholder="这一步实际用了多少？下次想怎么调？" onChange={e => setNote(e.target.value)}/>}
      </div>
      <div className="cookBottom">
        <button onClick={() => jump(index - 1)} disabled={index === 0 || pantry}>上一步</button>
        <button onClick={() => { setRecord(r => !r); if (!record) requestAnimationFrame(() => content.current?.querySelector("textarea")?.scrollIntoView({ block: "center" })); }}>
          <Icon name="edit" size={16}/>{record ? "收起" : note ? "已记" : "随手记"}
        </button>
        <button className="cookNext" onClick={() => pantry ? setPantry(false) : finished ? done() : jump(index + 1)}>
          {pantry ? "回到步骤" : finished ? "做好了" : "下一步"}<Icon name={finished && !pantry ? "check" : "arrow"} size={18}/>
        </button>
      </div>
    </div>
  </dialog>;
}
