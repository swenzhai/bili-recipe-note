import { useEffect, useRef, useState } from 'react';
import { remaining, restoreTimers, toggleTimer, type Timer } from './timers';

export type ShowTimers = (preset?: { seconds: number; label: string }) => void;

export default function KitchenTimers({ deviceId, newId, register }: {
  deviceId: string; newId: () => string; register: { current: ShowTimers };
}) {
  const key = `kitchen-timers:${deviceId}`;
  const [timers, setTimers] = useState<Timer[]>(() => {
    try { return restoreTimers(localStorage.getItem(key)); } catch { return []; }
  });
  const [now, setNow] = useState(Date.now);
  const [label, setLabel] = useState('');
  const [minutes, setMinutes] = useState('');
  const [seconds, setSeconds] = useState('');
  const [storageError, setStorageError] = useState(false);
  const panel = useRef<HTMLDialogElement>(null);
  const audio = useRef<AudioContext | null>(null);
  const announced = useRef(new Set<string>());
  useEffect(() => {
    register.current = preset => {
      if (preset && preset.seconds > 0 && preset.seconds <= 86400) start(preset.label.slice(0, 40), preset.seconds * 1000);
      if (!panel.current?.open) panel.current?.showModal();
    };
  });
  useEffect(() => () => { void audio.current?.close(); audio.current = null; }, []);
  useEffect(() => {
    const receive = (event: StorageEvent) => { if (event.key === key) setTimers(restoreTimers(event.newValue)); };
    window.addEventListener('storage', receive);
    return () => window.removeEventListener('storage', receive);
  }, [key]);
  function update(next: Timer[]) {
    setTimers(next);
    setNow(Date.now());
    try {
      if (next.length) localStorage.setItem(key, JSON.stringify(next));
      else localStorage.removeItem(key);
      setStorageError(false);
    } catch { setStorageError(true); }
  }
  useEffect(() => {
    if (!timers.length) return;
    const tick = () => setNow(Date.now());
    const timer = window.setInterval(tick, 500);
    document.addEventListener('visibilitychange', tick);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', tick); };
  }, [timers.length]);
  useEffect(() => {
    const due = timers.filter(timer => !remaining(timer, now) && !announced.current.has(timer.id));
    if (!due.length) return;
    due.forEach(timer => announced.current.add(timer.id));
    if (!panel.current?.open) panel.current?.showModal();
    const context = audio.current;
    if (context?.state === 'running') {
      const beep = context.createOscillator();
      const volume = context.createGain();
      volume.gain.value = 0.15;
      beep.connect(volume).connect(context.destination);
      beep.start();
      beep.stop(context.currentTime + 0.6);
    }
  }, [now, timers]);
  function start(name: string, milliseconds: number) {
    update([...timers, { id: newId(), label: name, deadline: Date.now() + milliseconds }]);
    if (window.AudioContext) {
      try { audio.current ??= new AudioContext(); void audio.current.resume().catch(() => {}); } catch { /* Visual alarm still works. */ }
    }
  }
  const duration = (Number(minutes) * 60 + Number(seconds)) * 1000;
  return <>
    <button className="kitchenTimerButton" aria-label="烹饪计时器" title="烹饪计时器" onClick={() => panel.current?.showModal()}>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true"><circle cx="12" cy="14" r="8.5"/><path d="M12 10v4l3 2M10 2h4M19 6l1-1"/></svg>
      {timers.length > 0 && <small>{timers.length}</small>}
    </button>
    <dialog className="timerPanel" ref={panel} aria-label="烹饪计时器">
      <div className="planRow"><h2>烹饪计时器</h2><button onClick={() => panel.current?.close()}>收起</button></div>
      {timers.map(timer => {
        const left = Math.ceil(remaining(timer, now) / 1000);
        return <div key={timer.id} className="planRow"><b>{timer.label}</b>
          {left ? <span>{Math.floor(left / 60)}:{String(left % 60).padStart(2, '0')}</span> : <strong role="alert">时间到</strong>}
          {!!left && <button onClick={() => update(timers.map(item => item === timer ? toggleTimer(item, Date.now()) : item))}>{timer.paused ? '继续' : '暂停'}</button>}
          <button onClick={() => update(timers.filter(item => item !== timer))}>{left ? '取消' : '完成'}</button>
        </div>;
      })}
      <form onSubmit={event => {
        event.preventDefault();
        if (!duration || !label.trim()) return;
        start(label.trim(), duration);
        setLabel(''); setMinutes(''); setSeconds('');
      }}>
        <input required aria-label="计时名称" maxLength={40} placeholder="炖煮、腌制、蒸制…" value={label} onChange={event => setLabel(event.target.value)}/>
        <div className="planFields"><label>分<input type="number" min="0" max="1440" value={minutes} onChange={event => setMinutes(event.target.value)}/></label>
          <label>秒<input type="number" min="0" max="59" value={seconds} onChange={event => setSeconds(event.target.value)}/></label></div>
        <button disabled={!label.trim() || duration <= 0}>开始计时</button>
      </form>
      <small>请保持页面开启。锁屏或后台可能延迟提醒，声音取决于浏览器权限。</small>
      {storageError && <p role="alert">浏览器无法保存计时，刷新后会丢失。</p>}
    </dialog>
  </>;
}
