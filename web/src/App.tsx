import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  menuRecipes, mergeChanges, optimisticallyAddQuantity, optimisticallySetDishStage,
  pendingActionKey, synchronizeBatch, detailBatch, fillDetails, frequentDishes, retainDetails, type MenuPage,
} from "./sync";
import QuestionPanel from "./QuestionPanel";
import { Home, Library, Mine, Readiness, type Tab, type OpenDish } from "./Cookbook";
import { useKitchen, type Kitchen } from "./useKitchen";
import { localDate, newUuid, type Filter, type Sort } from "./kitchen";
import { Icon, Stars } from "./RecipeControls";
import { Shopping } from "./Shopping";
import CookMode from "./CookMode";
import { RecipeSupplies } from "./RecipeSupplies";
import FinalEditor from "./FinalEditor";
import { RemoveCandidate, RemovalNotice, type Removal } from "./RecipeCandidates";
import PortableRecipe from "./PortableRecipe";
import "./kitchen.css";
import { initialMenuQuery, type OrderCategory } from "./menu";
import { RecipeContent } from "./RecipeContent";
import Planner from './Planner';
import KitchenTimers, { type ShowTimers } from './KitchenTimers';
import { createSnapshotWriter, recordDelta } from "./persistence";
import { cacheImage, readImage, trimOnOpen, upgradeImages } from "./imageCache";
import { accessRequest, notifyAccessChanged } from "./access";
import type { Recipe, Selection, MealPhase, Meal, Practice, Plan, Pair, Device, Branding, Operation, QueuedOperation, SyncPayload } from "./sync";

const DB_NAME = "bili-recipe-lan";
const OUTBOX_STORE = "outbox_v3";
const CAPABILITIES = ["recipe", "practice_log", "meal_plan", "meal_order", "meal_selection", "meal_dish_state"];
const CAPABILITY_KEY = CAPABILITIES.slice().sort().join(",");
let databasePromise: Promise<IDBDatabase> | undefined;

async function kitchenFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const response = await fetch(input, { ...init, credentials: "same-origin", cache: "no-store" });
  if (response.status === 401 || response.status === 403) {
    // Unlocking the cached UI requires a fresh access check, independently of
    // the long-lived device token. Preserve that device across password logins.
    window.dispatchEvent(new Event("access:ordering-denied"));
    if (response.headers.get("X-Kitchen-Access") === "denied") {
      throw new Error("点餐访问权限已变化，请重新登录或联系管理员。");
    }
  }
  return response;
}

function openDb(): Promise<IDBDatabase> {
  if (databasePromise) return databasePromise;
  databasePromise = new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, 5);
    request.onupgradeneeded = () => {
      const database = request.result;
      if (!database.objectStoreNames.contains("state")) database.createObjectStore("state");
      if (!database.objectStoreNames.contains('recipes')) {
        const recipes = database.createObjectStore('recipes', { keyPath: 'id' });
        const state = request.transaction!.objectStore('state');
        const legacy = state.get('recipes');
        legacy.onsuccess = () => {
          for (const recipe of legacy.result || []) recipes.put(recipe);
          state.delete('recipes');
        };
      }
      if (!database.objectStoreNames.contains("assets")) database.createObjectStore("assets");
      if (!database.objectStoreNames.contains(OUTBOX_STORE)) {
        const outbox = database.createObjectStore(OUTBOX_STORE, { keyPath: "sequence", autoIncrement: true });
        outbox.createIndex("op_id", "op_id", { unique: true });
        if (database.objectStoreNames.contains("outbox")) {
          const legacy = request.transaction!.objectStore("outbox");
          const cursor = legacy.openCursor();
          cursor.onsuccess = () => {
            if (!cursor.result) return;
            outbox.add({ ...cursor.result.value, queued_at: Date.now() });
            cursor.result.continue();
          };
        }
      }
      upgradeImages(database, request.transaction!);
    };
    request.onsuccess = () => {
      request.result.onversionchange = () => { request.result.close(); databasePromise = undefined; };
      trimOnOpen(request.result, OUTBOX_STORE);
      resolve(request.result);
    };
    request.onerror = () => reject(request.error);
  }).catch(error => { databasePromise = undefined; throw error; });
  return databasePromise;
}

async function readState<T>(key: string, fallback: T): Promise<T> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const request = database.transaction("state").objectStore("state").get(key);
    request.onsuccess = () => resolve((request.result as T | undefined) ?? fallback);
    request.onerror = () => reject(request.error);
  });
}

async function writeState(key: string, value: unknown): Promise<void> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction("state", "readwrite");
    transaction.objectStore("state").put(value, key);
    transaction.oncomplete = () => resolve(); transaction.onerror = () => reject(transaction.error);
  });
}

let savedById = new Map<string, Recipe>();

async function readRecipes(): Promise<Recipe[]> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const request = database.transaction('recipes').objectStore('recipes').getAll();
    request.onsuccess = () => {
      savedById = new Map(request.result.map(recipe => [recipe.id, recipe]));
      resolve(request.result);
    };
    request.onerror = () => reject(request.error);
  });
}

async function writeSnapshot(entries: [string, unknown][]): Promise<void> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(['state', 'recipes'], 'readwrite');
    let next = savedById;
    transaction.oncomplete = () => { savedById = next; resolve(); };
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error || new Error("缓存写入已中断"));
    try {
      for (const [key, value] of entries) {
        if (key === 'recipes') {
          const changes = recordDelta(savedById, value as Recipe[]);
          const records = transaction.objectStore('recipes');
          for (const item of changes.puts) records.put(item);
          for (const id of changes.deletes) records.delete(id);
          next = changes.next;
        } else transaction.objectStore('state').put(value, key);
      }
    }
    catch (error) { transaction.abort(); reject(error); }
  });
}

async function deleteState(key: string): Promise<void> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction("state", "readwrite");
    transaction.objectStore("state").delete(key);
    transaction.oncomplete = () => resolve(); transaction.onerror = () => reject(transaction.error);
  });
}

async function queue(operation: Operation): Promise<void> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(OUTBOX_STORE, "readwrite");
    const store = transaction.objectStore(OUTBOX_STORE);
    const existing = store.index("op_id").getKey(operation.op_id);
    existing.onsuccess = () => {
      const record: QueuedOperation = { ...operation, queued_at: Date.now() };
      if (existing.result !== undefined) record.sequence = Number(existing.result);
      store.put(record);
    };
    transaction.oncomplete = () => resolve(); transaction.onerror = () => reject(transaction.error);
  });
}

async function queued(limit?: number): Promise<QueuedOperation[]> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const request = database.transaction(OUTBOX_STORE).objectStore(OUTBOX_STORE).getAll(undefined, limit);
    request.onsuccess = () => resolve(request.result as QueuedOperation[]); request.onerror = () => reject(request.error);
  });
}

async function dequeue(id: string): Promise<void> {
  const database = await openDb();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction(OUTBOX_STORE, "readwrite");
    const store = transaction.objectStore(OUTBOX_STORE);
    const existing = store.index("op_id").getKey(id);
    existing.onsuccess = () => { if (existing.result !== undefined) store.delete(existing.result); };
    transaction.oncomplete = () => resolve(); transaction.onerror = () => reject(transaction.error);
  });
}

async function cacheAsset(digest: string, blob: Blob, pending = false): Promise<void> {
  return cacheImage(await openDb(), OUTBOX_STORE, digest, blob, pending);
}

async function cachedAsset(digest: string): Promise<Blob | undefined> {
  return readImage(await openDb(), digest);
}

const pendingAssets = new Map<string, Promise<Blob | undefined>>();
function loadAsset(digest: string, server: string, token: string, size: number): Promise<Blob | undefined> {
  const cacheKey = `${digest}:${size}`;
  const key = `${server}:${token}:${cacheKey}`;
  const existing = pendingAssets.get(key);
  if (existing) return existing;
  const request = (async () => {
    const cached = await cachedAsset(cacheKey).catch(() => undefined);
    if (cached) return cached;
    if (!navigator.onLine) return await cachedAsset(digest) || await cachedAsset(`${digest}:${size === 320 ? 800 : 320}`);
    const response = await kitchenFetch(`${server}/api/v1/assets/${digest}?size=${size}`, { headers: { Authorization: `Bearer ${token}` } });
    if (!response.ok) return undefined;
    const blob = await response.blob();
    void cacheAsset(cacheKey, blob).catch(() => undefined);
    return blob;
  })().finally(() => pendingAssets.delete(key));
  pendingAssets.set(key, request);
  return request;
}

function mealOp(action: string, meal: Meal | null, extra: Partial<Operation> = {}): Operation {
  return { op_id: newUuid(), entity_type: "meal_selection", action, order_id: meal?.order.id, epoch: meal?.order.epoch, phase: meal?.order.phase, ...extra };
}

function recipeThumbnail(recipe?: Recipe): string | undefined {
  if (!recipe) return undefined;
  return recipe?.cover_image_sha256
    || recipe?.assets?.find(asset => asset.kind === "recipe_cover")?.sha256;
}


export default function App() {
  const [hydrated, setHydrated] = useState(false);
  const [device, setDevice] = useState<Device | null>(null);
  const [pair, setPair] = useState<Pair | null>(null);
  const [recipes, setRecipes] = useState<Recipe[]>([]);
  const [favorites, setFavorites] = useState<string[]>([]);
  const [filter, setFilter] = useState<Filter>("all");
  const [sort, setSort] = useState<Sort>("title");
  const [view, setView] = useState<"detail" | "cook" | "practice">("detail");
  const [meal, setMeal] = useState<Meal | null>(null);
  const [practices, setPractices] = useState<Practice[]>([]);
  const [plans, setPlans] = useState<Plan[]>([]);
  const [cursor, setCursor] = useState(0);
  const [page, setPage] = useState<MenuPage>();
  const pageRef = useRef<MenuPage | undefined>(undefined);
  const [online, setOnline] = useState(navigator.onLine);
  const [notice, setNotice] = useState("");
  const [removal, setRemoval] = useState<{ item: Removal; warning?: string }>();
  const [pendingActions, setPendingActions] = useState<Set<string>>(new Set());
  const [query, setQuery] = useState(() => initialMenuQuery(location.search));
  const [selectedCategory, setSelectedCategory] = useState<OrderCategory>("全部");
  const [tab, setTab] = useState<Tab>(() => {
    const requested = new URLSearchParams(location.search).get("view");
    return requested === "mine" || requested === "meal" || requested === "menu" || requested === "planner" ? requested : "home";
  });
  const [dirtyPlan, setDirtyPlan] = useState(false);
  const showTimers = useRef<ShowTimers>(() => {});
  function navigate(next: Tab, preset?: Filter, by?: Sort) {
    if (tab === next || (dirtyPlan && !window.confirm('放弃未保存的家庭计划修改？'))) return;
    setRemoval(undefined);
    if (next === "menu" && preset) {
      setSelectedCategory("全部"); setFilter(preset); setQuery(""); setSort(by || "title");
    }
    setDirtyPlan(false);
    setTab(next);
    window.scrollTo(0, 0);
  }
  const [deviceName, setDeviceName] = useState("");
  const [joinEnabled, setJoinEnabled] = useState(true);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected = recipes.find(recipe => recipe.id === selectedId && recipe.published !== false) || null;
  useEffect(() => { if (selectedId && !selected) setSelectedId(null); }, [selectedId, selected]);
  const openDish: OpenDish = (id, mode = "detail") => {
    if (!selectedId) window.history.pushState({ kitchenDish: true }, "");
    setRemoval(undefined);
    setSelectedId(id); setView(mode);
  };
  const closeDish = () => {
    setSelectedId(null); setView("detail");
    if (window.history.state?.kitchenDish) window.history.back();
  };
  useEffect(() => {
    const pop = () => { setSelectedId(null); setView("detail"); };
    window.addEventListener("popstate", pop);
    return () => window.removeEventListener("popstate", pop);
  }, []);
  const [syncStatus, setSyncStatus] = useState<"loading" | "ready" | "error">("loading");
  const [branding, setBranding] = useState<Branding>({ name: "Chef Zhai", subtitle: "家庭厨房", has_logo: false });
  const mealRef = useRef<Meal | null>(null);
  const cursorRef = useRef(0);
  const restoreEpoch = useRef('');
  const syncing = useRef(false);
  const syncRequested = useRef(false);
  const deferred = useRef(new Set<string>());
  const [deferredCount, setDeferredCount] = useState(0);
  const realtime = useRef(false);
  const pendingActionsRef = useRef<Set<string>>(new Set());
  const persistSnapshot = useRef(createSnapshotWriter(writeSnapshot));
  const server = location.origin;
  const flash = (message: string) => { setNotice(message); window.setTimeout(() => setNotice(""), 2800); };

  useEffect(() => {
    const encoded = new URLSearchParams(location.search).get("pairing");
    if (encoded) { try { setPair(JSON.parse(decodeURIComponent(encoded)) as Pair); } catch { flash("配对链接无效"); } }
    void Promise.all([
      readState<Pair | null>("pair", null), readState<Device | null>("device", null), readRecipes(),
      readState<Meal | null>("meal", null), readState<Practice[]>("practices", []), readState<Plan[]>("plans", []),
      readState<number>("cursor", 0), readState<string>("capability_key", ""), readState<MenuPage | undefined>("menu_page", undefined),
      readState<string>('restore_epoch', ''), readState<string[]>('favorites', []),
    ]).then(([savedPair, savedDevice, savedRecipes, savedMeal, savedPractices, savedPlans, savedCursor, key, savedPage, savedEpoch, savedFavorites]) => {
      setFavorites(savedFavorites);
      restoreEpoch.current = savedEpoch;
      if (savedPair) setPair(savedPair); if (savedDevice) setDevice(savedDevice);
      setRecipes(savedRecipes); mealRef.current = savedMeal; setMeal(savedMeal); setPractices(savedPractices); setPlans(savedPlans);
      const restoredCursor = key === CAPABILITY_KEY ? savedCursor : 0;
      cursorRef.current = restoredCursor; setCursor(restoredCursor);
      if (key === CAPABILITY_KEY && !restoredCursor) { pageRef.current = savedPage; setPage(savedPage); }
      setHydrated(true);
    }).catch(() => { setHydrated(true); flash("本机缓存暂时无法读取，正在连接服务器"); });
    void kitchenFetch("/api/v1/health").then(response => response.json()).then(health => setJoinEnabled(Boolean(health.self_join_enabled))).catch(() => undefined);
    void kitchenFetch("/api/v1/branding").then(response => response.ok ? response.json() : null).then(value => { if (value?.name) setBranding(value as Branding); }).catch(() => undefined);
    const updateOnline = () => setOnline(navigator.onLine);
    window.addEventListener("online", updateOnline); window.addEventListener("offline", updateOnline);
    return () => { window.removeEventListener("online", updateOnline); window.removeEventListener("offline", updateOnline); };
  }, []);

  useEffect(() => { if (pair) void writeState("pair", pair); }, [pair]);
  useEffect(() => { if (device) void writeState("device", device); }, [device]);
  useEffect(() => {
    if (!hydrated) return;
    void persistSnapshot.current({ recipes, favorites, meal, practices, plans, cursor, menu_page: page, capability_key: CAPABILITY_KEY, restore_epoch: restoreEpoch.current })
      .catch(() => flash("本机缓存暂时无法保存，重新打开后将再次同步"));
  }, [recipes, favorites, meal, practices, plans, cursor, page, hydrated]);

  const markPending = useCallback((operation: Partial<Operation>, pending: boolean) => {
    const key = pendingActionKey(operation);
    if (!key) return;
    const updated = new Set(pendingActionsRef.current);
    if (pending) updated.add(key); else updated.delete(key);
    pendingActionsRef.current = updated;
    setPendingActions(updated);
  }, []);

  useEffect(() => {
    if (!device) return;
    void queued().then(operations => {
      const restored = new Set(operations.map(pendingActionKey).filter((key): key is string => Boolean(key)));
      pendingActionsRef.current = restored;
      setPendingActions(restored);
    });
  }, [device]);

  const sync = useCallback(async () => {
    if (!device || !server) return;
    if (syncing.current) { syncRequested.current = true; return; }
    syncing.current = true;
    syncRequested.current = false;
    let resync = false;
    try {
      const result = await synchronizeBatch({
        cursor: cursorRef.current,
        page: pageRef.current,
        queued: async limit => (await queued(limit + deferred.current.size)).filter(item => !deferred.current.has(item.op_id)).slice(0, limit),
        uploadPhoto: async operation => {
          const digest = String(operation.payload?.photo_sha256 || "");
          if (!digest) return;
          const photo = await cachedAsset(digest);
          if (photo) {
            const uploaded = await kitchenFetch(`${server}/api/v1/assets/${digest}`, { method: "PUT", headers: { Authorization: `Bearer ${device.token}`, "Content-Type": photo.type }, body: photo });
            if (!uploaded.ok) throw new Error("实践照片上传失败");
          }
        },
        requestPage: async (nextCursor, operations, continuation) => {
          const response = await kitchenFetch(`${server}/api/v1/sync`, { method: "POST", headers: { Authorization: `Bearer ${device.token}`, "Content-Type": "application/json" }, body: JSON.stringify({ cursor: nextCursor, operations, capabilities: CAPABILITIES, prefer_summaries: true, restore_epoch: restoreEpoch.current, menu_page: nextCursor ? undefined : continuation || {} }) });
          if (response.status === 422 && continuation) { pageRef.current = undefined; setPage(undefined); resync = true; }
          if (response.status === 401) { await deleteState("device"); setDevice(null); throw new Error("设备已被撤销，请重新加入"); }
          if (!response.ok) throw new Error("同步失败");
          return await response.json() as SyncPayload;
        },
        effects: { queue, dequeue, markPending, flash, prompt: (message, initial) => window.prompt(message, initial), newUuid,
          deferConflict: id => { deferred.current.add(id); setDeferredCount(deferred.current.size); } },
        onPage: ({ changes, bootstrap, mealSnapshot, nextCursor, nextPage, restoreEpoch: epoch }) => {
          if (epoch !== undefined) restoreEpoch.current = epoch;
          pageRef.current = nextPage; setPage(nextPage);
          cursorRef.current = nextCursor; setCursor(nextCursor);
          setRecipes(current => mergeChanges<Recipe>(current, changes, "recipe", bootstrap));
          setPractices(current => mergeChanges<Practice>(current, changes, "practice_log", bootstrap));
          setPlans(current => mergeChanges<Plan>(current, changes, "meal_plan", bootstrap));
          if (mealSnapshot !== undefined) { mealRef.current = mealSnapshot; setMeal(mealSnapshot); }
        },
      });
      const { nextCursor } = result;
      resync = result.resync;
      cursorRef.current = nextCursor;
      setCursor(nextCursor);
      setSyncStatus("ready");
    } catch (error) { setSyncStatus("error"); if (navigator.onLine) flash(error instanceof Error ? error.message : "同步失败"); }
    finally {
      syncing.current = false;
      if (resync || syncRequested.current) {
        syncRequested.current = false;
        window.setTimeout(() => void sync(), 0);
      }
    }
  }, [device, server, markPending]);

  const kitchen = useKitchen(device, recipes, practices, favorites, kitchenFetch, flash);
  const [detailRetry, setDetailRetry] = useState(0);
  const [detailError, setDetailError] = useState(false);
  const pinned = useMemo(() => [
    ...Object.keys(kitchen.progress), ...frequentDishes(practices),
    ...recipes.filter(r => kitchen.meta(r.id).wanted || kitchen.meta(r.id).rating === 5).slice(0, 60).map(r => r.id),
  ], [kitchen.meta, kitchen.progress, practices, recipes]);
  useEffect(() => {
    if (!selectedId || !selected || selected.summary_only) return;
    const now = Date.now();
    setRecipes(current => current.map(item => item.id === selectedId ? { ...item, viewed_at: now } : item));
  }, [selectedId, selected?.menu_revision, selected?.summary_only]);
  useEffect(() => {
    const trimmed = retainDetails(recipes, pinned, meal, selectedId);
    if (trimmed !== recipes) setRecipes(current => current === recipes ? trimmed : current);
  }, [recipes, pinned, meal, selectedId]);
  const detailIds = useMemo(() => detailBatch(recipes, selectedId, meal, pinned).join(','), [recipes, selectedId, meal, pinned]);
  useEffect(() => {
    if (!device || !detailIds || !online) return;
    const controller = new AbortController();
    let retry: number | undefined;
    const timer = window.setTimeout(async () => {
      try {
        const ids = detailIds.split(',');
        const response = await kitchenFetch(`${server}/api/v1/recipes/details`, {
          method: 'POST', signal: controller.signal, headers: { Authorization: `Bearer ${device.token}`, 'Content-Type': 'application/json' }, body: JSON.stringify({ ids }),
        });
        if (!response.ok) throw new Error();
        const { items } = await response.json() as { items: Recipe[] };
        if (controller.signal.aborted) return;
        setRecipes(current => fillDetails(current, items));
        setDetailError(false);
        if (items.length !== ids.length || items.some(detail => !recipes.some(item => item.id === detail.id && item.menu_revision === detail.menu_revision))) {
          void sync();
          throw new Error();
        }
      } catch {
        if (controller.signal.aborted) return;
        setDetailError(true);
        retry = window.setTimeout(() => setDetailRetry(count => count + 1), 5000);
      }
    }, selectedId ? 0 : 150);
    return () => { controller.abort(); window.clearTimeout(timer); window.clearTimeout(retry); };
  }, [device, detailIds, online, selectedId, server, sync, detailRetry]);

  useEffect(() => {
    if (!device || meal) return;
    const retry = window.setTimeout(() => void sync(), 1000);
    return () => window.clearTimeout(retry);
  }, [device, meal, sync]);

  useEffect(() => {
    if (!device) return;
    void sync();
    const polling = window.setInterval(() => { if (!realtime.current && navigator.onLine) void sync(); }, 3000);
    let stopped = false; let reconnectDelay = 1000;
    const controller = new AbortController();
    let reconnectTimer: number | undefined;
    const connect = async () => {
      try {
        const response = await kitchenFetch(`${server}/api/v1/events`, { headers: { Authorization: `Bearer ${device.token}` }, signal: controller.signal });
        if (response.status === 401) { await deleteState("device"); setDevice(null); stopped = true; throw new Error(); }
        if (!response.ok || !response.body) throw new Error();
        realtime.current = true; reconnectDelay = 1000;
        const reader = response.body.getReader();
        while (!stopped) { const item = await reader.read(); if (item.done) break; if (item.value) void sync(); }
      } catch { /* A disconnected stream uses the same reconnect path as a clean EOF. */ }
      finally {
        realtime.current = false;
        if (!stopped) { const delay = reconnectDelay; reconnectDelay = Math.min(30000, reconnectDelay * 2); reconnectTimer = window.setTimeout(connect, delay); }
      }
    };
    void connect();
    return () => { stopped = true; realtime.current = false; controller.abort(); window.clearTimeout(reconnectTimer); window.clearInterval(polling); };
  }, [device, server, sync]);

  async function pairDevice() {
    if (!deviceName.trim()) return;
    try {
      const response = await kitchenFetch(`${server}/api/v1/join`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ device_name: deviceName.trim() }) });
      if (!response.ok) throw new Error(response.status === 403 ? "管理员暂时关闭了新设备加入" : "加入失败，请确认服务器仍在运行");
      const result = await response.json(); setDevice({ id: result.device_id, name: result.device_name || deviceName.trim(), token: result.access_token });
      history.replaceState({}, "", "/"); flash("加入成功，正在同步菜谱");
    } catch (error) { flash(error instanceof Error ? error.message : "加入失败"); }
  }

  async function logoutOrdering() {
    try {
      await accessRequest("/ordering/logout", { method: "POST" });
      // An administrator session also authorizes the ordering page. Explicit
      // logout must lock both roles on a shared browser.
      await accessRequest("/admin/logout", { method: "POST" });
      window.dispatchEvent(new Event("access:ordering-denied"));
      notifyAccessChanged();
    } catch (error) { flash(error instanceof Error ? error.message : "退出失败，请重试"); }
  }

  async function enqueue(operation: Operation, mealBound = true) {
    try {
      let ready = operation;
      if (mealBound && (!ready.order_id || ready.epoch === undefined)) {
        let currentMeal = mealRef.current;
        if (!currentMeal) {
          const response = await kitchenFetch(`${server}/api/v1/sync`, { method: "POST", headers: { Authorization: `Bearer ${device?.token || ""}`, "Content-Type": "application/json" }, body: JSON.stringify({ cursor: cursorRef.current, operations: [], capabilities: ["meal_order"] }) });
          if (response.status === 401) { await deleteState("device"); setDevice(null); throw new Error("设备已被撤销，请重新加入"); }
          if (!response.ok) throw new Error("暂时无法打开共享本餐");
          const payload = await response.json() as SyncPayload;
          currentMeal = payload.meal || null;
          if (currentMeal) { mealRef.current = currentMeal; setMeal(currentMeal); }
        }
        if (!currentMeal) throw new Error("共享本餐尚未准备好，请稍后再试");
        ready = { ...ready, order_id: currentMeal.order.id, epoch: currentMeal.order.epoch };
      }
      const actionKey = pendingActionKey(ready);
      if (actionKey && pendingActionsRef.current.has(actionKey)) return;
      markPending(ready, true);
      await queue(ready);
      if (device) {
        let optimistic = optimisticallyAddQuantity(mealRef.current, ready, device);
        optimistic = optimisticallySetDishStage(optimistic, ready);
        mealRef.current = optimistic;
        setMeal(optimistic);
      }
      void sync();
    } catch (error) {
      markPending(operation, false);
      if (!mealBound) throw error;
      flash(error instanceof Error ? error.message : "点菜失败，请重试");
    }
  }

  const availableRecipes = useMemo(() => menuRecipes(recipes), [recipes]);
  const totalQuantity = (recipeId: string) => meal?.selections.filter(item => item.recipe_id === recipeId).reduce((sum, item) => sum + item.quantity, 0) || 0;
  const isOrdering = !meal?.order.phase || meal.order.phase === "ordering";
  const isChef = Boolean(meal?.order.chef_device_id && meal.order.chef_device_id === device?.id);

  const brandLockup = <div className="brandLockup">{branding.has_logo && branding.logo_url ? <img className="brandLogo" src={branding.logo_url} alt={branding.name} /> : <div className="brandLogoFallback">{branding.name.toUpperCase()}</div>}<div><span className="eyebrow">{branding.name}</span><small>{branding.subtitle}</small></div></div>;
  if (!hydrated) return <main className="pairing">{brandLockup}<p role="status">正在打开家庭厨房…</p></main>;
  if (!device) return <main className="pairing">{brandLockup}<h1>加入 {branding.name} {branding.subtitle}</h1><p>首次使用只需取一个设备名称，以后打开这个网址会自动进入家庭餐桌。</p>{joinEnabled ? <><input value={deviceName} onChange={event => setDeviceName(event.target.value)} placeholder="例如：小王的手机" autoFocus /><button onClick={() => void pairDevice()}>进入家庭厨房</button></> : <p className="hint">管理员暂时关闭了新设备加入。已加入的设备仍可正常使用。</p>}{notice && <div className="notice">{notice}</div>}</main>;

  const shared = {
    kitchen, recipes: availableRecipes, open: openDish, go: navigate,
    picture: (recipe: Recipe) => <DishThumbnail recipe={recipe} server={server} token={device.token}/>,
  };
  const add = (id: string) => void enqueue(mealOp("add_quantity", meal, { recipe_id: id, quantity: 1 }));
  const tabs = [
    ["home", "首页", "home"], ["menu", "菜谱", "book"], ["meal", "本餐", "meal"], ["mine", "我的", "person"],
  ] as const;
  const headline = { home: "", menu: "菜谱库", planner: "家庭计划", mine: "我的厨房",
    meal: isOrdering ? "家庭点餐" : isChef ? "主厨烹饪台" : "本餐进度" }[tab];
  const count = new Set(meal?.selections.map(s => s.recipe_id)).size;
  return <main className={"shell kitchenShell tab-" + tab}>
    <header className="kitchenHeader">
      {tab === "home" ? brandLockup : <h1>{headline}</h1>}
      <div className="kitchenTopActions">
        {!online && <small className="offline">断线重试</small>}
        {tab === "home" && <button aria-label="搜索菜谱" onClick={() => { navigate("menu","all"); requestAnimationFrame(() => document.querySelector<HTMLInputElement>(".searchBar input")?.focus()); }}><Icon name="search"/></button>}
        {tab !== "planner" && <button aria-label="打开家庭计划" onClick={() => navigate("planner")}><Icon name="calendar"/></button>}
      </div>
    </header>
    {deferredCount > 0 && <button onClick={() => { deferred.current.clear(); setDeferredCount(0); void sync(); }}>处理 {deferredCount} 条待确认心得</button>}
    {detailError && detailIds && <button onClick={() => setDetailRetry(count => count + 1)}>部分做法暂未加载，点击重试</button>}
    {syncStatus === "loading" && <p className="syncHint" role="status">{recipes.length ? "可以先选菜，其余菜谱正在加载…" : "正在载入菜谱…"}</p>}
    {syncStatus === "error" && <p className="syncHint" role="status">同步中断，已保留本机数据。<button onClick={() => void sync()}>重试同步</button></p>}
    {kitchen.failure && <p className="syncHint" role="status">偏好暂未同步，{kitchen.pending || 0} 项待重试。<button onClick={kitchen.retry}>重试</button></p>}
    <div className="content">
      {tab === "home" && <Home {...shared} token={device.token} request={kitchenFetch}/>}
      {tab === "mine" && <Mine {...shared} refresh={() => { void sync(); kitchen.refresh(); }} name={device.name} practices={practices} logout={() => void logoutOrdering()}/>}
      {tab === "menu" && <Library {...shared} query={query} search={setQuery} category={selectedCategory}
        setCategory={setSelectedCategory} filter={filter} setFilter={setFilter} sort={sort} setSort={setSort}
        canOrder={isOrdering} add={add} quantity={totalQuantity}/>}
      {tab === "planner" && <Planner recipes={availableRecipes} preference={kitchen.meta} request={kitchenFetch} server={server} token={device.token}
        dirty={dirtyPlan} setDirty={setDirtyPlan} canOrder={isOrdering && !!meal} open={id => openDish(id)} order={add}/>}
      {tab === "meal" && <MealView meal={meal} recipes={recipes} plans={plans} device={device} server={server}
        enqueue={enqueue} pendingActions={pendingActions} onRetry={() => void sync()} onOpenRecipe={openDish}
        inventory={() => navigate("planner")} browse={() => navigate("menu")}
        onClear={() => meal && window.confirm("确定清空共享本餐？") && void enqueue({ ...mealOp("clear_order", meal), entity_type: "meal_order" })} />}
    </div>
    <nav aria-label="厨房导航">{tabs.flatMap(([key,label,icon]) => [
      key === "meal" && <div key="timer" className="navTimer"><KitchenTimers key={device.id} deviceId={device.id} newId={newUuid} register={showTimers}/></div>,
      <button key={key} aria-current={tab === key ? "page" : undefined} className={tab === key ? "active" : ""} onClick={() => navigate(key)}>
        <Icon name={icon} size={22}/>{label}{key === "meal" && count > 0 && <small>{count}</small>}
      </button>])}
    </nav>
    {selected && <RecipeDetail key={selected.id} kitchen={kitchen} mode={view} setMode={setView}
      removed={(item, warning) => {
        closeDish(); setRemoval({ item, warning }); void sync(); kitchen.refresh();
      }}
      other={availableRecipes.filter(r => r.id !== selected.id && (kitchen.progress[r.id] || totalQuantity(r.id)))}
      choose={id => openDish(id, "cook")} reload={() => { void sync(); kitchen.refresh(); }}
      timers={preset => showTimers.current(preset)} recipe={selected}
      practices={practices.filter(item => item.recipe_id === selected.id)} server={server} token={device.token}
      close={closeDish} canOrder={isOrdering} quantity={totalQuantity(selected.id)}
      add={() => add(selected.id)} submit={operation => enqueue(operation, false)}
      completeStage={isChef && tab === "meal" && meal?.order.phase === "cooking" && totalQuantity(selected.id) &&
        !meal.dish_states.find(s => s.recipe_id === selected.id)?.cook_completed
        ? () => void enqueue({ ...mealOp("set_dish_stage_completed", meal, { recipe_id: selected.id, stage: "cooking", completed: true }), entity_type: "meal_dish_state" })
        : undefined}/>}
    {removal && kitchen.owner ? <RemovalNotice key={removal.item.removed_at} {...removal}
      close={() => setRemoval(undefined)} restored={message => {
        setRemoval(undefined); flash(message); void sync(); kitchen.refresh();
      }}/> : notice && <div className="notice" role="status">{notice}</div>}
  </main>;
}

function MealView({ meal, recipes, inventory, browse, plans, device, server, enqueue, pendingActions, onClear, onRetry, onOpenRecipe }: { meal: Meal | null; recipes: Recipe[]; plans: Plan[]; device: Device; server: string; enqueue: (operation: Operation, mealBound?: boolean) => Promise<void>; pendingActions: Set<string>; onClear: () => void; onRetry: () => void; inventory: () => void; browse: () => void; onOpenRecipe: OpenDish }) {
  const [history, setHistory] = useState<Meal[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState("");
  const openHistory = async () => {
    setHistoryOpen(true); setHistoryLoading(true); setHistoryError("");
    try {
      const response = await kitchenFetch(`${server}/api/v1/meal-history`, { headers: { Authorization: `Bearer ${device.token}` } });
      if (!response.ok) throw new Error("历史本餐加载失败");
      const payload = await response.json() as { meals?: Meal[] };
      setHistory(payload.meals || []);
    } catch (error) { setHistoryError(error instanceof Error ? error.message : "历史本餐加载失败"); }
    finally { setHistoryLoading(false); }
  };
  if (!meal) return <div className="empty mealLoading"><p>正在打开共享本餐…</p><button onClick={onRetry}>立即重试</button></div>;
  const phase = meal.order.phase || "ordering";
  const isChef = Boolean(meal.order.chef_device_id && meal.order.chef_device_id === device.id);
  const grouped = new Map<string, Selection[]>();
  meal.selections.forEach(item => grouped.set(item.recipe_id, [...(grouped.get(item.recipe_id) || []), item]));
  const dishes = [...grouped.entries()];
  const phases: { id: MealPhase; label: string }[] = [
    { id: "ordering", label: "点餐" }, { id: "prep", label: "备餐" },
    { id: "cooking", label: "烹饪" }, { id: "serving", label: "上桌" },
  ];
  const currentIndex = phases.findIndex(item => item.id === phase);
  const completionKey = phase === "prep" ? "prep_completed" : phase === "cooking" ? "cook_completed" : "served";
  const completedCount = phase === "ordering" ? 0 : dishes.filter(([recipeId]) => Boolean(meal.dish_states.find(item => item.recipe_id === recipeId)?.[completionKey])).length;
  const stageComplete = dishes.length > 0 && completedCount === dishes.length;
  const nextIncomplete = phase === "ordering" ? undefined : dishes.find(([recipeId]) => !meal.dish_states.find(item => item.recipe_id === recipeId)?.[completionKey]);
  const transitionAction = phase === "serving" ? "complete_order" : "advance_meal_phase";
  const transitionPending = pendingActions.has(pendingActionKey({ ...meal.order, order_id: meal.order.id, action: transitionAction }) || "");
  const clearPending = pendingActions.has(pendingActionKey({ ...meal.order, order_id: meal.order.id, action: "clear_order" }) || "");
  const planPending = pendingActions.has(pendingActionKey({ ...meal.order, order_id: meal.order.id, action: "load_plan" }) || "");
  const savePlan = () => {
    const name = prompt("套餐名称"); if (!name || !grouped.size) return;
    const items = dishes.map(([recipeId, selections]) => ({ recipe_id: recipeId, title: recipes.find(recipe => recipe.id === recipeId)?.title || recipeId, servings_multiplier: selections.reduce((sum, item) => sum + item.quantity, 0), note: selections.map(item => item.note).filter(Boolean).join("；") }));
    void enqueue({ op_id: newUuid(), entity_type: "meal_plan", action: "upsert", payload: { id: newUuid(), name, guest_count: 1, child_count: 0, occasion: "家庭用餐", notes: "", items } }, false);
  };
  const advance = () => {
    if (phase === "ordering" && !window.confirm(`确认以本设备认领主厨，并开始准备这 ${dishes.length} 道菜？开始后其他参与者只能查看菜单和进度。`)) return;
    void enqueue({ ...mealOp("advance_meal_phase", meal), entity_type: "meal_order" });
  };
  const finish = () => {
    if (window.confirm("所有菜都已上桌，确认完成并归档本餐？")) {
      void enqueue({ ...mealOp("complete_order", meal), entity_type: "meal_order" });
    }
  };
  const focusNextIncomplete = () => {
    if (!nextIncomplete) return;
    document.getElementById(`meal-dish-${nextIncomplete[0]}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
  };

  return <>
    <section className="phasePanel">
      <div className="phaseHeader"><span>Chef Zhai · 第 {meal.order.epoch} 餐</span><div>{phase !== "ordering" && <b>{isChef ? "主厨模式" : "访客只读"} · {completedCount} / {dishes.length}</b>}<button onClick={() => void openHistory()}>历史</button></div></div>
      <ol className="phaseSteps">{phases.map((item, index) => <li className={index < currentIndex ? "complete" : index === currentIndex ? "active" : ""} key={item.id}><i>{index < currentIndex ? "✓" : index + 1}</i><span>{item.label}</span></li>)}</ol>
      {phase === "prep" && <p>{isChef ? "逐道核对食材和准备事项。所有菜完成备餐后，再统一进入烹饪。" : "您的点单已经完成，主厨正在备餐。您可以继续查看每道菜和实时进度。"}</p>}
      {phase === "cooking" && <p>{isChef ? "按菜谱步骤烹制。每道菜完成后标记，整桌完成再进入上桌。" : "主厨正在烹饪。菜单和烹饪步骤可查看，完成状态由主厨更新。"}</p>}
      {phase === "serving" && <p>{isChef ? "逐道确认摆盘上桌。全部上桌后，本餐将归档保存。" : "菜品正在陆续上桌，您可以在这里查看最新进度。"}</p>}
    </section>

    {phase === "ordering" && <>
      <div className="mealActions"><span>{dishes.length} 道菜</span><button onClick={savePlan}>存套餐</button><button disabled={clearPending} onClick={onClear}>{clearPending ? "清空中…" : "清空"}</button></div>
      {plans.length > 0 && <select className="search" disabled={planPending} defaultValue="" onChange={event => { if (event.target.value) void enqueue({ ...mealOp("load_plan", meal, { plan_id: event.target.value }), entity_type: "meal_order" }); event.currentTarget.value = ""; }}><option value="">{planPending ? "正在载入套餐…" : "载入已保存套餐…"}</option>{plans.map(plan => <option value={plan.id} key={plan.id}>{plan.name}</option>)}</select>}
    </>}

    {!dishes.length && <div className="empty"><p>本餐还没选菜。</p><button className="lightButton" onClick={browse}>去菜谱库挑一挑</button></div>}
    {dishes.map(([recipeId, selections]) => {
      const recipe = recipes.find(item => item.id === recipeId);
      const state = meal.dish_states.find(item => item.recipe_id === recipeId);
      const completed = phase !== "ordering" && Boolean(state?.[completionKey]);
      const quantity = selections.reduce((sum, item) => sum + item.quantity, 0);
      const stagePending = phase !== "ordering" && pendingActions.has(pendingActionKey({ ...meal.order, order_id: meal.order.id, action: "set_dish_stage_completed", stage: phase, recipe_id: recipeId }) || "");
      return <article id={`meal-dish-${recipeId}`} className={`mealDish ${completed ? "stageDone" : ""}`} key={recipeId}>
        <DishThumbnail recipe={recipe} server={server} token={device.token} />
        <div className="mealDishBody">
          <div className="dishHeading"><div><h2>{recipe ? <button className="mealRecipeLink" onClick={() => onOpenRecipe(recipe.id)}>{recipe.title} <span>详情 ›</span></button> : recipeId}</h2><strong>{quantity.toFixed(1)} 份</strong></div>{phase !== "ordering" && (isChef ? <div className="dishStageAction">{completed && <span>本阶段已完成</span>}<button disabled={stagePending} className={`stageToggle ${completed ? "done" : ""}`} onClick={() => void enqueue({ ...mealOp("set_dish_stage_completed", meal, { recipe_id: recipeId, stage: phase, completed: !completed }), entity_type: "meal_dish_state" })}>{stagePending ? "同步中…" : completed ? "撤销完成" : phase === "prep" ? "备餐完成" : phase === "cooking" ? "烹饪完成" : "已上桌"}</button></div> : <span className={`guestDishStatus ${completed ? "done" : ""}`}>{completed ? "已完成" : "主厨进行中"}</span>)}</div>
          {phase === "ordering" && selections.map(item => <div className="person" key={item.device_id}><small>{item.device_name} {item.quantity} 份{item.note ? ` · ${item.note}` : ""}</small><button onClick={() => void enqueue(mealOp("add_quantity", meal, { recipe_id: recipeId, device_id: item.device_id, quantity: -.5 }))}>−</button><button onClick={() => void enqueue(mealOp("add_quantity", meal, { recipe_id: recipeId, device_id: item.device_id, quantity: .5 }))}>＋</button><button onClick={() => void enqueue(mealOp("remove_selection", meal, { recipe_id: recipeId, device_id: item.device_id }))}>×</button><input defaultValue={item.note} placeholder="备注" onBlur={event => void enqueue(mealOp("set_note", meal, { recipe_id: recipeId, device_id: item.device_id, note: event.target.value }))} /></div>)}
          {phase === "cooking" && <div className="stageContent"><h3>烹饪步骤</h3>{!!recipe?.steps?.length && <button className="lightButton" onClick={() => onOpenRecipe(recipe.id, "cook")}>烹饪模式</button>}{recipe?.steps?.length ? <details className="cookingSteps" open={!completed}><summary>共 {recipe.steps.length} 步</summary><ol>{recipe.steps.map((step, index) => <li key={index}><b>{step.title || `第 ${index + 1} 步`}</b><span>{step.action || "按菜谱完成此步骤"}</span>{(step.heat || step.duration) && <small>{[step.heat, step.duration].filter(Boolean).join(" · ")}</small>}</li>)}</ol></details> : <p>暂无详细步骤，请按已有菜谱说明完成。</p>}</div>}
          {phase === "serving" && <div className="stageContent servingInfo">{recipe && <button className="lightButton" onClick={() => onOpenRecipe(recipe.id, "practice")}>记下这次做法</button>}<p>共 {quantity.toFixed(1)} 份 · {selections.map(item => item.device_name).join("、")}</p>{selections.some(item => item.note) && <small>{selections.map(item => item.note).filter(Boolean).join("；")}</small>}</div>}
        </div>
        {phase === "prep" && <div className="stageContent">
          <h3>准备事项</h3>
          {recipe?.prep_items?.length
            ? <ul>{recipe.prep_items.map((item, index) => <li key={index}>{item}</li>)}</ul>
            : <p>暂无单独备餐事项，请按食材清单准备。</p>}
          {recipe && <details open={!completed}>
            <summary>查看食材和调料</summary>
            <RecipeSupplies recipe={recipe} multiplier={quantity}/>
          </details>}
        </div>}
        {phase === "ordering" && <div className="controls"><button onClick={() => void enqueue(mealOp("add_quantity", meal, { recipe_id: recipeId, quantity: 1 }))}>我也要</button></div>}
      </article>;
    })}

    {dishes.length > 0 && (phase === "ordering" || phase === "prep") &&
      <Shopping key={meal.order.id + ":" + meal.order.epoch} order={meal.order.id + ":" + meal.order.epoch} server={server}
        inventory={inventory} request={kitchenFetch} token={device.token} dishes={dishes.flatMap(([id, rows]) => {
          const recipe = recipes.find(r => r.id === id);
          return recipe ? [{ recipe, multiple: rows.reduce((n,x) => n + x.quantity, 0) }] : [];
        })}/>}
    {dishes.length > 0 && (phase === "ordering" || isChef ? <div className="phaseFooter"><button disabled={transitionPending} className={phase !== "ordering" && !stageComplete ? "findNextAction" : "primaryAction"} onClick={phase !== "ordering" && !stageComplete ? focusNextIncomplete : phase === "serving" ? finish : advance}>{transitionPending ? "正在同步阶段…" : phase !== "ordering" && !stageComplete ? `去完成 · ${recipes.find(item => item.id === nextIncomplete?.[0])?.title || "下一道菜"}` : phase === "ordering" ? "我是主厨 · 完成点餐并开始备餐" : phase === "prep" ? "全部备好 · 进入烹饪" : phase === "cooking" ? "全部完成 · 进入上桌" : "全部上桌 · 完成本餐"}</button>{phase !== "ordering" && !stageComplete && <small>还需完成 {dishes.length - completedCount} 道菜，点击可直接定位</small>}</div> : <div className="guestFooter"><b>您的点单已完成</b><span>主厨正在更新本餐进度 · {completedCount} / {dishes.length} 道完成</span></div>)}
    {historyOpen && <div className="modal historyModal"><div><button className="close" onClick={() => setHistoryOpen(false)}>×</button><h1>历史本餐</h1>{historyLoading && <div className="empty">正在加载…</div>}{historyError && <p className="historyError">{historyError}</p>}{!historyLoading && !historyError && !history.length && <div className="empty">还没有已完成的本餐。</div>}{history.map(archived => {
      const archivedDishes = new Map<string, Selection[]>(); archived.selections.forEach(item => archivedDishes.set(item.recipe_id, [...(archivedDishes.get(item.recipe_id) || []), item]));
      return <article className="historyMeal" key={archived.order.id}><h2>{archived.order.completed_at ? new Date(archived.order.completed_at).toLocaleString() : "已完成本餐"}</h2><small>{archivedDishes.size} 道菜 · {new Set(archived.selections.map(item => item.device_id)).size} 位参与者</small>{[...archivedDishes.entries()].map(([recipeId, selections]) => <div key={recipeId}><button className="mealRecipeLink" disabled={!recipes.some(r => r.id === recipeId)}
        onClick={() => { setHistoryOpen(false); onOpenRecipe(recipeId,"practice"); }}>{recipes.find(item => item.id === recipeId)?.title || "菜谱已下架"} · 心得</button><span>{selections.reduce((sum, item) => sum + item.quantity, 0).toFixed(1)} 份 · {selections.map(item => item.device_name).join("、")}</span></div>)}</article>;
    })}</div></div>}
  </>;
}

function RecipeDetail({ recipe, practices, server, token, close, removed, submit, canOrder, add, quantity, timers,
  kitchen, mode, setMode, other, choose, reload, completeStage }: {
  recipe: Recipe; practices: Practice[]; server: string; token: string; close: () => void;
  removed: (item: Removal, warning?: string) => void;
  submit: (operation: Operation) => Promise<void>; canOrder: boolean; add: () => void; quantity: number;
  timers: ShowTimers; kitchen: Kitchen; mode: "detail" | "cook" | "practice";
  setMode: (mode: "detail" | "cook" | "practice") => void; other: Recipe[]; choose: (id: string) => void;
  reload: () => void; completeStage?: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const practice = useRef<HTMLDetailsElement>(null);
  const stepsHeading = useRef<HTMLHeadingElement>(null);
  const [mounted, setMounted] = useState(false);
  const [editing, setEditing] = useState<{ focus?: string; seed?: string }>();
  const [removing, setRemoving] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [notice, setNotice] = useState("");
  const [entry, setEntry] = useState<Practice>();
  const [note, setNote] = useState(() => {
    try { return sessionStorage.getItem("practice:" + recipe.id) || ""; } catch { return ""; }
  });
  const meta = kitchen.meta(recipe.id);
  const cover = recipeThumbnail(recipe);
  const hasSteps = !!recipe.steps?.length;
  const [finishedDish, setFinishedDish] = useState(false);
  const isCooking = mode === "cook" && hasSteps && mounted;
  const image = (digest: string, alt: string) => <LazyAssetImage digest={digest} server={server} token={token} alt={alt}/>;
  const rememberNote = (value: string) => {
    setNote(value);
    try {
      if (value) sessionStorage.setItem("practice:" + recipe.id, value);
      else sessionStorage.removeItem("practice:" + recipe.id);
    } catch { /* The active form stays editable. */ }
  };
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const element = dialog.current;
    element?.showModal(); setMounted(true);
    return () => { element?.close(); previous?.focus({ preventScroll: true }); };
  }, []);
  useEffect(() => {
    if (mode === "practice" && mounted) {
      const id = requestAnimationFrame(() => practice.current?.scrollIntoView({block:"start"}));
      return () => cancelAnimationFrame(id);
    }
  }, [mode, mounted, recipe.summary_only]);
  useEffect(() => () => { window.dispatchEvent(new Event("kitchen:drafts")); }, []);
  function updatePractice(item: Practice) {
    setEntry(item); setNote(item.notes); practice.current?.scrollIntoView({block:"start"});
  }
  async function remove(item: Practice) {
    if (!confirm("删除这次家庭实践记录？")) return;
    try { await submit({ op_id: newUuid(), entity_type: "practice_log", entity_id: item.id,
      action: "delete", base_version: item.version, payload: { id: item.id } }); }
    catch { setSaveError("暂时无法保存修改"); }
  }
  async function savePractice(form: HTMLFormElement) {
    setSaving(true); setSaveError("");
    try {
      const data = new FormData(form); let photo_sha256: string | undefined; const photo = data.get("photo");
      if (photo instanceof File && photo.size) {
        const compressed = await compressPhoto(photo); const digest = [...new Uint8Array(await crypto.subtle.digest("SHA-256", await compressed.arrayBuffer()))].map(value => value.toString(16).padStart(2, "0")).join("");
        await cacheAsset(digest, compressed, true);
        if (navigator.onLine) {
          const uploaded = await kitchenFetch(`${server}/api/v1/assets/${digest}`, { method: "PUT", headers: { Authorization: `Bearer ${token}`, "Content-Type": compressed.type }, body: compressed });
          if (!uploaded.ok) throw new Error("照片上传失败");
        }
        photo_sha256 = digest;
      }
      const id = entry?.id || newUuid();
      const notes = String(data.get("notes") || "").trim();
      if (!notes) throw new Error("请写下这次的心得");
      await submit({ op_id: newUuid(), entity_type: "practice_log", entity_id: id, action: "upsert",
        base_version: entry?.version || 0, payload: { id, recipe_id: recipe.id, cooked_on: String(data.get("date")),
          outcome: "success", rating: Number(data.get("rating")) || undefined, notes, photo_sha256: photo_sha256 || entry?.photo_sha256 } });
      rememberNote(""); setEntry(undefined); setNotice("心得已记录，正在同步"); form.reset();
    } catch (error) { setSaveError(error instanceof Error ? error.message : "心得保存失败，请重试"); }
    finally { setSaving(false); }
  }
  return <>
    <dialog ref={dialog} className="modal recipeDialog" aria-labelledby="recipe-detail-title"
      onCancel={e => { e.preventDefault(); if (!saving) close(); }}
      onClick={e => { if (!saving && e.target === e.currentTarget) close(); }}>
      <div className="recipeDetail">
        <div className="detailToolbar">
          <button className="closeDetail" aria-label="关闭菜品详情" onClick={close} disabled={saving}><Icon name="back" size={18}/>返回</button>
          <div>
            {kitchen.owner && <button onClick={() => setEditing({ seed: note })}><Icon name="edit" size={16}/>改做法</button>}
            <button onClick={() => timers()}><Icon name="clock" size={17}/>计时</button>
            {kitchen.owner && <button aria-label="移出菜谱" onClick={() => setRemoving(true)}>
              <Icon name="exclude" size={17}/>移出</button>}
          </div>
        </div>
        <div className="detailBody">
          <div className="detailHeading">
            {cover && <div className="detailCover"><AuthenticatedImage digest={cover} server={server} token={token} size={320} alt={recipe.title}/></div>}
            <div className="dishIdentity">
              <h1 id="recipe-detail-title">{kitchen.owner ?
                <button className="renameDish" aria-label={"改菜名，" + recipe.title} onClick={() => setEditing({ focus: "title" })}>
                  {recipe.title}<Icon name="edit" size={16}/>
                </button> : recipe.title}</h1>
              <div className="detailByline"><Readiness recipe={recipe} meta={meta}/>
                <small>{recipe.creator_name || recipe.uploader}</small>
                {recipe.cover_source_kind === "ai_generated" && <small>AI 生成示意图 · 非实拍</small>}
              </div>
            </div>
            {hasSteps && !recipe.summary_only && <button type="button" className="jumpToMethod" aria-controls="dish-steps-heading"
              onClick={() => {
                stepsHeading.current?.focus({ preventScroll: true });
                stepsHeading.current?.scrollIntoView({ block: "start" });
              }}>看做法 <Icon name="arrow" size={16}/></button>}
          </div>
          <div className="dishMeta">{[recipe.category, recipe.cuisine, recipe.total_time, recipe.servings, recipe.difficulty].filter(Boolean)
            .map((value, i) => <span key={i}>{value}</span>)}</div>
          <Stars title={recipe.title} large rating={meta.rating} disabled={!kitchen.ready}
            set={rating => kitchen.update(recipe.id,{ rating })}/>
          {notice && <p className="cookTip" role="status">{notice}</p>}
          {kitchen.failure && <p role="status">偏好同步中断，恢复连接后会重试。</p>}
          {(meta.verdict === "reference" || meta.pending || !!recipe.kitchen_conflicts?.length) &&
            <div className="cookNotice">
              {recipe.kitchen_conflicts?.length ? "底稿有更新，仍保留你之前的修改。请核对做法。" :
                meta.verdict === "reference" ? "底稿仅供参考，开做前请查看整理说明。" : "原稿仍有疑点，已保留来源。"}
              {kitchen.owner && <a href={"/admin/recipes/" + encodeURIComponent(recipe.id)}>核对来源 ↗</a>}
            </div>}
          {recipe.summary_only ? <p role="status">正在加载详细做法，连接恢复后会自动重试…</p> :
            <RecipeContent compact recipe={recipe} renderImage={image} stepsHeading={stepsHeading}
              editStep={kitchen.owner ? index => setEditing({ focus: "steps" + index }) : undefined}
              editAmount={kitchen.owner ? focus => setEditing({ focus }) : undefined}/>}
          {meta.pending && kitchen.owner && <QuestionPanel id={recipe.id} refresh={reload}/>}
          <div className="practiceShortcuts">
            <button onClick={() => setMode("practice")}>记心得{meta.times ? " · 做过 " + meta.times + " 次" : ""}</button>
            <PortableRecipe key={[recipe.menu_revision,recipe.kitchen_edition,meta.verdict,meta.pending].join("-")} recipe={recipe}
              load={id => loadAsset(id, server, token, 800)}
              warning={recipe.kitchen_conflicts?.length ? "底稿已更新，请核对你之前的修改。" :
                meta.verdict === "reference" ? "底稿仅供参考，请对照原片核实做法。" :
                meta.pending || recipe.pending_item_ids?.length ? "原稿还有待核实的内容。" :
                !meta.verdict ? "尚未评估做法，请对照原片。" : ""}/>
          </div>
          {meta.last && <button className="lastPractice" onClick={() => setMode("practice")}>
            <b>上次心得 · {meta.last.cooked_on}</b><span>{meta.last.notes}</span>
          </button>}
          <details ref={practice} className="practiceDetails" open={mode === "practice"}
            onToggle={e => { if (e.currentTarget.open) setMode("practice"); else if (mode === "practice") setMode("detail"); }}>
            <summary>实践心得{practices.length ? " · " + practices.length : ""}<span>记录这次下厨</span></summary>
            {mode === "practice" && <>
              {finishedDish && <p className="cookTip">做好了！记下这次的变化，下次打开这道菜时就能看到。</p>}
              {notice && <p role="status">{notice}</p>}
              {recipe.uncertain_points?.filter(point => /实做|实践|试做/.test(point)).map((text,i) => <p key={i}>{text}</p>)}
              <form key={entry?.id || "new"} onSubmit={e => { e.preventDefault(); void savePractice(e.currentTarget); }}>
                <div className="practiceRow"><label>下厨日期<input name="date" type="date" defaultValue={entry?.cooked_on || localDate()} required/></label>
                  <label>这次效果<select name="rating" defaultValue={String(entry?.rating || "")}><option value="">先不打分</option>
                    {[5,4,3,2,1].map(n => <option key={n} value={n}>{n} 星</option>)}</select></label></div>
                <label>心得<textarea name="notes" maxLength={5000} placeholder="这次的用量、口感，下次想改的地方…"
                  value={note} onChange={e => entry ? setNote(e.target.value) : rememberNote(e.target.value)} required/></label>
                <small>心得与这次效果会分享给家人，不影响个人喜爱星级。</small>
                <label>照片<input name="photo" type="file" accept="image/jpeg,image/png,image/webp"/></label>
                {saveError && <p role="alert">{saveError}</p>}
                <button disabled={saving || !note.trim()}>{saving ? "正在保存…" : entry ? "保存修改" : "保存心得"}</button>
                {entry && <button type="button" onClick={() => { setEntry(undefined); setNote(""); }}>取消编辑</button>}
                {kitchen.owner && <button type="button" className="lightButton" onClick={() => setEditing({ seed: note })}>调整最终版用量</button>}
              </form>
              {practices.slice().sort((a,b) => b.cooked_on.localeCompare(a.cooked_on)).map(item =>
                <article key={item.id}><b>{item.cooked_on} · {"★".repeat(item.rating || 0)}</b>
                  <p>{item.notes}</p>{item.photo_sha256 && image(item.photo_sha256, "实践照片")}
                  <button onClick={() => updatePractice(item)}>编辑</button>{" "}
                  {kitchen.owner && <button onClick={() => setEditing({ seed: item.notes })}>调整用量</button>}{" "}
                  <button onClick={() => void remove(item)}>删除</button>
                </article>)}
            </>}
          </details>
        </div>
        <div className="detailOrder">
          <button className="wantDish" aria-pressed={meta.wanted} disabled={!kitchen.ready}
            onClick={() => kitchen.update(recipe.id,{wanted: !meta.wanted})}><Icon name="ribbon" filled={meta.wanted} size={17}/>想做</button>
          <button className="addMeal" onClick={() => { add(); setNotice("已请求加入本餐"); }} disabled={!canOrder}>
            {canOrder ? quantity ? "再加 · " + quantity + " 份" : "加入本餐" : "已锁单"}</button>
          <button disabled={!hasSteps} onClick={() => setMode("cook")}>{kitchen.progress[recipe.id] ? "继续烹饪" : "开始烹饪"}</button>
        </div>
      </div>
    </dialog>
    {isCooking && <CookMode recipe={recipe} key={recipe.id + ":" + recipe.menu_revision} timers={timers}
      multiplier={quantity || 1} other={other} choose={choose} initial={kitchen.progress[recipe.id]}
      remember={next => kitchen.remember(recipe.id,next)} image={i => {
        const step = recipe.steps?.[i];
        return step?.image_sha256 ? image(step.image_sha256, step.title || recipe.title) : null;
      }} warning={recipe.kitchen_conflicts?.length ? "底稿有更新，沿用家用版。" :
        meta.verdict === "reference" ? "仅供参考，请核对用量和操作。" : undefined}
      log={meta.last?.notes} close={() => setMode("detail")}
      finish={text => {
        if (text) rememberNote([note,text].filter(Boolean).join("\n"));
        setFinishedDish(true); setMode("practice"); completeStage?.();
      }}/>}
    {removing && kitchen.owner && <RemoveCandidate recipe={recipe} close={() => setRemoving(false)} removed={removed}/>}
    {editing && kitchen.owner && <FinalEditor id={recipe.id} focus={editing.focus} seed={editing.seed}
      close={() => setEditing(undefined)} saved={() => { setEditing(undefined); setNotice("最终版已保存，菜单正在更新"); reload(); }}/>}
  </>;
}

function LazyAssetImage({ digest, server, token, alt }: { digest: string; server: string; token: string; alt: string }) {
  const root = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    if (!("IntersectionObserver" in window)) { setVisible(true); return; }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setVisible(true); observer.disconnect(); }
    }, { rootMargin: "160px" });
    if (root.current) observer.observe(root.current);
    return () => observer.disconnect();
  }, []);
  return <div className="lazyImage" ref={root}>{visible && <AuthenticatedImage digest={digest} server={server} token={token} alt={alt} />}</div>;
}

function DishThumbnail({ recipe, server, token }: { recipe?: Recipe; server: string; token: string }) {
  const digest = recipeThumbnail(recipe);
  const root = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    if (!digest) return;
    if (!("IntersectionObserver" in window)) { setVisible(true); return; }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setVisible(true); observer.disconnect(); }
    }, { rootMargin: "240px" });
    if (root.current) observer.observe(root.current);
    return () => observer.disconnect();
  }, [digest]);
  return <div className={`dishThumbnail ${digest ? "" : "placeholder"}`} ref={root}>{digest && visible ? <AuthenticatedImage digest={digest} server={server} token={token} size={320} alt={recipe?.title || "菜品图片"} /> : !digest && <span aria-label="暂无人工确认封面">待选图</span>}</div>;
}

function AuthenticatedImage({ digest, server, token, alt = "实践照片", size = 800 }: { digest: string; server: string; token: string; alt?: string; size?: number }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    let active = true; let objectUrl = "";
    setUrl("");
    void (async () => {
      const blob = await loadAsset(digest, server, token, size);
      if (blob && active) { objectUrl = URL.createObjectURL(blob); setUrl(objectUrl); }
    })().catch(() => undefined);
    return () => { active = false; if (objectUrl) URL.revokeObjectURL(objectUrl); };
  }, [digest, server, token, size]);
  return url ? <img src={url} alt={alt} decoding="async" /> : null;
}

async function compressPhoto(file: File): Promise<Blob> {
  const bitmap = await createImageBitmap(file); const scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas"); canvas.width = Math.round(bitmap.width * scale); canvas.height = Math.round(bitmap.height * scale); canvas.getContext("2d")!.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  let quality = .88; let result: Blob | null = null;
  do { result = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", quality)); quality -= .1; } while (result && result.size > 5 * 1024 * 1024 && quality >= .38);
  if (!result || result.size > 5 * 1024 * 1024) throw new Error("照片压缩后仍超过 5 MiB"); return result;
}
