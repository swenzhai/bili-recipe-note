import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { cookSignature, stepAmounts, timerLabel, timerOptions, type Progress } from "./kitchen";
import { EvidenceText, safeSourceUrl } from "./RecipeContent";
import { RecipeSupplies } from "./RecipeSupplies";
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
  const compatible = initial?.signature === signature && Number.isInteger(initial.index)
    && initial.index >= 0 && initial.index < steps.length && initial.multiplier > 0 && initial.multiplier <= 50;
  const [index, setIndex] = useState(compatible ? initial.index : 0);
  const [amount, setAmount] = useState(compatible ? initial.multiplier : multiplier || 1);
  const [changed, setChanged] = useState(Boolean(initial && !compatible));
  const [note, setNote] = useState(typeof initial?.note === "string" ? initial.note : "");
  const [record, setRecord] = useState(false);
  const [options, setOptions] = useState(false);
  const [atSupplies, setAtSupplies] = useState(false);
  const [ending, setEnding] = useState(false);
  const stayOn = useScreenLock();
  const dialog = useRef<HTMLDialogElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const method = useRef<HTMLElement>(null);
  const list = useRef<HTMLOListElement>(null);
  const save = useRef(remember);
  save.current = remember;
  const hasSupplies = Boolean(recipe.ingredients?.length || recipe.seasonings?.length);
  const notes = recipe.uncertain_points || [];
  const matches = useMemo(() => steps.map(step => stepAmounts(recipe, step, amount)), [recipe, steps, amount]);
  const source = safeSourceUrl(recipe.source_url);

  // The pantry and every step live in one scroller. Looking up an ingredient must not reset the bookmark.
  function showMethod() {
    const target = index ? list.current?.children[index] : method.current;
    if (target instanceof HTMLElement && content.current) {
      content.current.scrollTop = target.offsetTop - 10;
    }
    setAtSupplies(false);
  }
  function trackPosition() {
    const body = content.current;
    if (!body || !list.current || !method.current) return;
    const top = body.scrollTop + 28;
    const inSupplies = top < method.current.offsetTop && body.scrollTop + body.clientHeight < body.scrollHeight - 1;
    setAtSupplies(inSupplies);
    if (inSupplies) return;
    const rows = list.current.children;
    // Near the end a resumed step may fit on screen but cannot reach the very top.
    if (body.scrollTop + body.clientHeight >= body.scrollHeight - 1 && (rows[index] as HTMLElement).offsetTop > top) return;
    let visible = 0;
    while (visible + 1 < rows.length && (rows[visible + 1] as HTMLElement).offsetTop <= top) visible++;
    setIndex(visible);
  }
  useLayoutEffect(() => {
    const el = dialog.current;
    const old = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    el?.showModal();
    showMethod();
    return () => { el?.close(); document.body.style.overflow = old; };
  }, []);
  useEffect(() => {
    if (!ending) save.current({ signature, at: Date.now(), multiplier: amount, index, note });
  }, [index, amount, signature, note, ending]);

  return <dialog className="cookDialog" aria-label={"正在做" + recipe.title} ref={dialog}
    onCancel={event => { event.preventDefault(); close(); }}>
    <div className="cookStage">
      <div className="cookTop">
        <button onClick={close} aria-label="暂离烹饪"><Icon name="back"/></button>
        {other?.length && choose
          ? <button className="cookTitle" onClick={() => setOptions(o => !o)} aria-expanded={options}>{recipe.title} ⌄</button>
          : <strong className="cookTitle">{recipe.title}</strong>}
        <button onClick={() => timers()}><Icon name="clock" size={17}/>计时</button>
      </div>
      {options && choose && <section className="cookOptions">
        <b>切换菜谱</b>{other?.map(item =>
          <button key={item.id} onClick={() => choose(item.id)}>{item.title} <Icon name="arrow" size={16}/></button>)}
      </section>}
      {changed && <button className="cookNotice" onClick={() => setChanged(false)}>菜谱有变动，已从第一步开始。知道了</button>}
      {warning && <p className="cookNotice">{warning}</p>}
      <div ref={content} className="cookContent" onScroll={trackPosition}>
        {hasSupplies && <section className="cookPantry" aria-label="全菜用料">
          <div className="cookScale"><b>调整份量</b>
            <button aria-label="减少半份" disabled={amount <= 0.5} onClick={() => setAmount(amount - 0.5)}>−</button>
            <span>{amount} 倍</span><button aria-label="增加半份" disabled={amount >= 50} onClick={() => setAmount(amount + 0.5)}>＋</button>
          </div>
          {amount !== 1 && <p className="cookCaption">仅换算清单中明确的数字。步骤、附注与其他用量按原方保留。</p>}
          <RecipeSupplies recipe={recipe} multiplier={amount}/>
        </section>}
        <section className="cookMethod" ref={method} aria-label="全部做法">
          <div className="cookMethodHeading"><strong>做法 · 共 {steps.length} 步</strong>{stayOn}</div>
          {recipe.prep_items?.map((text,i) => <p className="cookTip" key={i}>{text}</p>)}
          <ol className="cookSteps" ref={list}>
            {steps.map((step, i) => {
              const link = stepLink(recipe, step.start_time);
              const times = timerOptions(step);
              const photo = image(i);
              return <li className="cookStep" key={i}>
                <h2><span aria-hidden="true">{i+1}</span>{step.title || "第 " + (i + 1) + " 步"}
                  {link?.timed && <a href={link.href} target="_blank" rel="noreferrer" aria-label={`回看第 ${i+1} 步`}>回看 ↗</a>}
                </h2>
                {photo && !step.screenshot_page && <div className="cookImage">{photo}</div>}
                {step.action && <p className="cookAction">{step.action}</p>}
                {(step.heat || step.duration) && <p className="cookCaption">{[step.heat,step.duration].filter(Boolean).join(" · ")}</p>}
                {step.tips && <p className="cookTip">{step.tips}</p>}
                {photo && !!step.screenshot_page && <div className="cookBookImage">{photo}<small>原书第 {step.screenshot_page} 页</small></div>}
                {!!matches[i].length && <p className="cookMatches"><small>全菜用量{amount !== 1 && " × " + amount}</small>
                  {matches[i].join("　")}</p>}
                {!!times.length && <div className="cookTimes">
                  {times.map(seconds => <button key={seconds} onClick={() => timers({
                    label: recipe.title + " · " + (step.title || "第" + (i + 1) + "步"), seconds,
                  })}><Icon name="clock" size={16}/>计时 {timerLabel(seconds)}</button>)}
                </div>}
              </li>;
            })}
          </ol>
        </section>
        {log && <p className="cookTip">上次心得　{log}</p>}
        {!!notes.length && <details className="cookNotes"><summary>整理说明 · {notes.length}</summary>
          {notes.map((text, i) => <p key={i}><EvidenceText text={text}/></p>)}</details>}
        {source && <a className="cookSource" href={source} target="_blank" rel="noreferrer">查看原视频 ↗</a>}
      </div>
      {record && <textarea autoFocus value={note} rows={3} maxLength={2000} aria-label="下厨随手记"
        placeholder="这次实际用了多少？下次想怎么调？" onChange={e => setNote(e.target.value)}/>}
      <div className="cookBottom">
        {hasSupplies && <button onClick={() => {
          if (atSupplies) showMethod();
          else { content.current?.scrollTo(0, 0); setAtSupplies(true); }
        }}>{atSupplies ? "回到做法" : "看用料"}</button>}
        <button onClick={() => setRecord(r => !r)}>
          <Icon name="edit" size={16}/>{record ? "收起" : note ? "已记" : "随手记"}
        </button>
        <button className="cookNext" onClick={() => { setEnding(true); save.current(); finish(note); }}>做好了</button>
      </div>
    </div>
  </dialog>;
}
