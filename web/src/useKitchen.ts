import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { OwnerContext } from "./AccessGate";
import { blankMeta, kitchenMeta, type KitchenState, type Meta, type Preference, type Progress } from "./kitchen";
import type { Device, Practice, Recipe } from "./sync";

function read<T>(key: string, fallback: T): T {
  try { return JSON.parse(localStorage.getItem(key) || "null") ?? fallback; } catch { return fallback; }
}

function persist(key: string, value: unknown) {
  try {
    if (Object.keys(value as object).length) localStorage.setItem(key, JSON.stringify(value));
    else localStorage.removeItem(key);
    return true;
  } catch { return false; }
}

type Changes = Record<string, Preference & { epoch?: string }>;

export function useKitchen(device: Device | null, recipes: Recipe[], practices: Practice[], favorites: string[],
  request: typeof fetch, flash: (message: string) => void) {
  const owner = useContext(OwnerContext);
  const [data, setData] = useState<KitchenState | null>(null);
  const [failure, setFailure] = useState(false);
  const [pending, setPending] = useState<Changes>({});
  const [progress, setProgress] = useState<Record<string, Progress>>({});
  const generation = useRef(0);
  const [reload, setReload] = useState(0);
  const message = useRef(flash);
  message.current = flash;
  const profile = device ? (owner ? "owner:" : "device:") + device.id : "";
  const queueKey = "kitchen-preferences:" + profile;
  const progressKey = "kitchen-progress:" + profile;
  const queue = useRef<Changes>({});
  const syncRef = useRef(() => {});
  const [ready, setReady] = useState("");
  useEffect(() => {
    setData(null); setFailure(false); setReady("");
    if (!device) { setProgress({}); setPending({}); queue.current = {}; return; }
    const epoch = ++generation.current;
    let stamp = "", active = true, running = false, requested = false;
    const controller = new AbortController();
    const headers = { Authorization: "Bearer " + device.token, "Content-Type": "application/json" };
    queue.current = read(queueKey, {});
    setPending({ ...queue.current });
    setProgress(read(progressKey, {}));
    async function refresh() {
      if (!active || epoch !== generation.current) return;
      if (running) { requested = true; return; }
      running = true;
      try {
        const response = await request("/api/v1/kitchen?since=" + encodeURIComponent(stamp),
          { headers, signal: controller.signal });
        if (!response.ok) throw new Error();
        const result = await response.json();
        if (!active) return;
        if (result.owner !== owner) {
          window.dispatchEvent(new Event("access:changed"));
          return;
        }
        if (result.patch) {
          stamp = result.stamp;
          setData(old => old && ({ ...old, stamp: result.stamp, preferences: { ...old.preferences, ...result.patch } }));
        } else if (!result.unchanged) { stamp = result.stamp; setData(result); }
        setReady(profile);
        for (const [id, next] of Object.entries(queue.current)) {
          const saved = await request("/api/v1/kitchen/" + encodeURIComponent(id), {
            method: "PUT", headers, body: JSON.stringify({ ...next, owner }), signal: controller.signal,
          });
          if (!active) return;
          if (saved.ok) {
            const pref = await saved.json() as Preference;
            if (!active) return;
            setData(old => old && ({ ...old, preferences: { ...old.preferences, [id]: pref } }));
            if (queue.current[id] !== next) {
              queue.current[id] = { ...queue.current[id], version: pref.version };
              requested = true;
            } else delete queue.current[id];
          } else if ([404, 409, 422].includes(saved.status)) {
            delete queue.current[id];
            stamp = ""; requested = true;
            message.current(saved.status === 409 ? "偏好已在别处更新，请核对后重新选择。" : "菜谱暂不可用，未更改偏好。");
          } else throw new Error();
          setPending({ ...queue.current });
          persist(queueKey, queue.current);
        }
        setFailure(false);
      } catch {
        if (active) setFailure(true);
      } finally {
        running = false;
        if (requested && active) { requested = false; void refresh(); }
      }
    }
    syncRef.current = refresh;
    void refresh();
    const check = () => { if (!document.hidden) void refresh(); };
    const interval = window.setInterval(check, 20000);
    window.addEventListener("focus", check);
    window.addEventListener("online", check);
    return () => {
      active = false;
      controller.abort();
      window.clearInterval(interval);
      window.removeEventListener("focus", check);
      window.removeEventListener("online", check);
    };
  }, [device, owner, profile, queueKey, progressKey, request, reload]);

  const current = profile && profile === ready ? data : null;
  const map = useMemo(() => kitchenMeta(recipes, current ? { ...current,
    preferences: { ...current.preferences, ...pending } } : null, practices, favorites),
    [recipes, current, practices, favorites, pending]);
  const meta = useCallback((id: string) => map.get(id) || blankMeta, [map]);
  const update = (id: string, changes: Partial<Pick<Preference, "rating" | "wanted">>) => {
    if (!current) { flash("正在读取个人偏好，请稍后重试"); return; }
    const { rating, wanted, version } = queue.current[id] || meta(id);
    const next = { ...queue.current, [id]: { rating, wanted, version, epoch: current.epoch, ...changes } };
    setPending({ ...next });
    queue.current = next;
    if (!persist(queueKey, next)) flash("本机存储不可用，请等待同步再关闭页面");
    void syncRef.current();
  };
  const remember = useCallback((id: string, value?: Progress) => {
    setProgress(previous => {
      const next = { ...previous };
      if (value) next[id] = value; else delete next[id];
      // Keep interrupted cooks, not a permanent copy of the whole cookbook.
      const compact = Object.fromEntries(Object.entries(next).sort((a,b) => b[1].at - a[1].at).slice(0, 20));
      persist(progressKey, compact);
      return compact;
    });
  }, [progressKey]);
  return { owner, meta, update, ready: !!current, failure, pending: Object.keys(pending).length,
    progress, remember, refresh: () => syncRef.current(), retry: () => setReload(v => v + 1) };
}

export type Kitchen = {
  owner: boolean; meta: (id: string) => Meta;
  update: (id: string, changes: Partial<Pick<Preference, "rating" | "wanted">>) => void;
  ready: boolean; failure: boolean; pending: number;
  progress: Record<string, Progress>; remember: (id: string, value?: Progress) => void;
  refresh: () => void; retry: () => void;
};
