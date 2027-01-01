import type { Recipe } from "./sync";

// A portable copy contains only the requested dish. It cannot request URLs, run scripts or unlock the app.
function escapeHtml(text: unknown) {
  return String(text ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

export function downloadName(title: string) {
  const safe = title.replace(/[^\p{L}\p{N} _-]/gu, "").trim().slice(0,60);
  return (safe || "随身菜谱") + ".html";
}

export function offlinePage(recipe: Recipe, images: Map<string, string>, warning: string, date: string) {
  if (recipe.summary_only || !recipe.steps?.length) throw new Error("请先载入完整步骤");
  const title = escapeHtml(recipe.title);
  const escapeLine = (fields: unknown[]) => fields.filter(Boolean).map(escapeHtml).join(" · ");
  const image = (key?: string) => {
    const data = key && images.get(key);
    return data && /^data:image\/(?:jpeg|webp|png);base64,[a-z0-9+/]+=*$/i.test(data)
      ? '<img alt="" src="' + data + '">' : "";
  };
  const materials = (label: string, items: Recipe["ingredients"]) => !items?.length ? "" :
    "<h2>" + label + "</h2><ul>" + items.map(i =>
      "<li><b>" + escapeHtml(i.name) + "</b>　" + escapeLine([i.amount,i.stage,i.note]) + "</li>").join("") + "</ul>";
  const list = (label: string, lines?: string[]) => lines?.length ?
    "<h2>" + label + "</h2><ul>" + lines.map(line => "<li>" + escapeHtml(line) + "</li>").join("") + "</ul>" : "";
  return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title>
<style>body{font:18px/1.65 system-ui,sans-serif;background:#fffdf7;color:#172f27;max-width:680px;margin:auto;padding:24px;overflow-wrap:anywhere}h1,h2{line-height:1.3}small{color:#5c655f}aside{background:#f4e9d4;padding:12px;border-radius:12px;margin:16px 0}img{display:block;max-width:100%;border-radius:14px;margin:16px auto}ul{padding-left:20px}li{margin-bottom:8px}section{border-top:1px solid #dcded6;page-break-inside:avoid;margin-top:24px}section p{font-size:21px;white-space:pre-line}h3{color:#1f5440}</style></head>
<body><small>随身菜谱 · ${escapeHtml(date)} 保存 · 仅此副本，不自动更新</small>
<h1>${title}</h1><p>${escapeLine([recipe.creator_name || recipe.uploader, recipe.total_time, recipe.servings])}</p>
${warning ? "<aside>" + escapeHtml(warning) + "</aside>" : ""}
${image(recipe.cover_image_sha256)}${recipe.cover_source_kind === "ai_generated" && images.has(recipe.cover_image_sha256 || "") ? "<small>封面为 AI 示意图</small>" : ""}
${materials("食材",recipe.ingredients)}${materials("调料",recipe.seasonings)}
${list("准备",recipe.prep_items)}${list("整理说明",recipe.uncertain_points)}
${list("原片说明", [...(recipe.frame_notes || []),...(recipe.transcript_notes || [])].map(n => n.text))}
${recipe.steps.map((step,i) => `<section><h3>${i+1} / ${recipe.steps!.length}　${escapeHtml(step.title)}</h3><p>${escapeHtml(step.action)}</p>
<b>${escapeLine([step.heat,step.duration])}</b>${image(step.image_sha256)}<div>${escapeHtml(step.tips)}</div></section>`).join("")}
${list("小贴士", recipe.summary_tips)}</body></html>`;
}

export async function portableImages(recipe: Recipe, load: (digest: string) => Promise<Blob | undefined>) {
  const images = new Map<string,string>();
  const ids = new Set([recipe.cover_image_sha256, ...(recipe.steps || []).map(s => s.image_sha256)].filter(
    (key): key is string => !!key && /^[a-f0-9]{64}$/.test(key)));
  let remaining = 6 * 1024 * 1024;
  for (const digest of [...ids].slice(0,12)) {
    try {
      const blob = await load(digest);
      if (!blob || !blob.size || blob.size > remaining || !/^image\/(?:jpeg|png|webp)$/.test(blob.type)) continue;
      const data = await new Promise<string>((resolve,reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result)); reader.onerror = reject; reader.readAsDataURL(blob);
      });
      images.set(digest, data); remaining -= blob.size;
    } catch { /* Keep a readable text copy when an image can't be loaded. */ }
  }
  return { images, total: ids.size };
}

type Purchase = { name: string; stocked: boolean; spice: boolean; amount: string; incomplete: boolean };

export function groceryText(items: Purchase[], checked: boolean[]) {
  return ["需要购买", "检查调料", "家中已有"].map((group,i) => {
    const rows = items.flatMap((item,j) => (item.stocked ? 2 : item.spice ? 1 : 0) === i ?
      [[checked[j] ? "☑" : "☐", item.name, item.amount, item.incomplete ? "（另有用量未注明）" : ""].filter(Boolean).join(" ")] : []);
    return rows.length ? [group,...rows].join("\n") : "";
  }).filter(Boolean).join("\n\n");
}
