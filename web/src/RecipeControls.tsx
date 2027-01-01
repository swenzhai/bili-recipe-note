import { useEffect, useState } from "react";
import { api, ApiError, errorMessage } from "./admin/api";
import { emptyPreference, ratingHints, type Preference } from "./kitchen";
import "./controls.css";

const icons = {
  home: "M3 10 12 3l9 7v10h-6v-6H9v6H3z",
  book: "M12 6Q7 3 2 5v15q5-2 10 1 5-3 10-1V5q-5-2-10 1v15",
  meal: "M2 17h20M4 17a8 8 0 0 1 16 0M5 20h14M12 8V5m-1 0h2",
  person: "M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21a8 7 0 0 1 16 0",
  clock: "M21 14a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM12 10v4l3 2M10 2h4M19 6l1-1",
  ribbon: "M6 3h12v18l-6-4-6 4z",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0ZM15 15l6 6",
  plus: "M5 12h14M12 5v14",
  calendar: "M3 5h18v16H3zM7 3v4m10-4v4M3 10h18M7 14h3m4 0h3m-10 3h3",
  edit: "M4 16 17 3l4 4L8 20l-5 1zM14 6l4 4M12 21h9",
  exclude: "M3 3l18 18M10 5a12 12 0 0 1 12 7 14 14 0 0 1-3 4M6 6a16 16 0 0 0-4 6 12 12 0 0 0 16 6M10 10a3 3 0 0 0 4 4",
  star: "m12 2 3.1 6.35L22 9.4l-5 4.92L18.17 21 12 17.78 5.83 21 7 14.32 2 9.4l6.9-1.05z",
  arrow: "M4 12h16m-6-6 6 6-6 6",
  back: "m15 5-7 7 7 7",
  close: "M6 6l12 12m0-12L6 18",
  shuffle: "M3 6h3c5 0 7 12 12 12h3m-3-3 3 3-3 3M3 18h3q2 0 4-3m4-6q1-3 4-3h3m-3-3 3 3-3 3",
  play: "M8 4v16l12-8Z",
  check: "m4 13 5 5L20 6",
};
export function Icon({ name, size = 20, filled = false }: { name: keyof typeof icons; size?: number; filled?: boolean }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill={filled ? "currentColor" : "none"} aria-hidden="true"
    stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" strokeLinecap="round"><path d={icons[name]}/></svg>;
}

export function Stars({ title, rating, set, disabled = false, large = false }: {
  title: string; rating: number; set: (n: number) => void; disabled?: boolean; large?: boolean;
}) {
  return <div className={"tasteStars" + (large ? " isLarge" : "")} role="group" aria-label={title + "的喜爱程度"}>
    {[1,2,3,4,5].map(value => <button key={value} type="button" disabled={disabled} className={value <= rating ? "lit" : ""}
      title={ratingHints[value]} aria-label={title + " " + value + " 星"} aria-pressed={rating === value}
      onClick={() => set(value === rating ? 0 : value)}>
      <Icon name="star" filled={value <= rating} size={large ? 26 : 18}/>
    </button>)}
    {large && <span>{ratingHints[rating]}{rating > 0 && <button type="button" disabled={disabled} onClick={() => set(0)}>清除</button>}</span>}
  </div>;
}

export function OwnerPreference({ id, title, initial, large = false, refresh }: {
  id: string; title: string; initial?: Preference; large?: boolean; refresh?: () => void;
}) {
  const [pref, setPref] = useState(initial || emptyPreference);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => setPref(initial || emptyPreference), [id, initial]);
  async function change(part: Partial<Preference>) {
    setBusy(true); setError("");
    try {
      const value = await api<Preference>("/recipes/" + encodeURIComponent(id) + "/preference", {
        method: "PUT", body: JSON.stringify({ ...pref, ...part, owner: true }),
      });
      setPref(value); refresh?.();
    } catch (cause) {
      setError(errorMessage(cause));
      if (cause instanceof ApiError && cause.status === 409) {
        try {
          const latest = await api<{ preference?: Preference }>("/recipes/" + encodeURIComponent(id));
          setPref(latest.preference || emptyPreference);
          refresh?.();
        } catch { setError("偏好已更新，请刷新页面后再选择。"); }
      }
    } finally { setBusy(false); }
  }
  return <div className="ownerPreference">
    <Stars title={title} rating={pref.rating} set={rating => void change({ rating })} disabled={busy} large={large}/>
    <button type="button" className="tasteWant" title="想做" aria-label={title + " 想做"} aria-pressed={pref.wanted}
      disabled={busy} onClick={() => void change({ wanted: !pref.wanted })}>
      <Icon name="ribbon" filled={pref.wanted} size={17}/>{large && (pref.wanted ? "已想做" : "想做")}
    </button>
    {error && <small role="alert">{error}</small>}
  </div>;
}
