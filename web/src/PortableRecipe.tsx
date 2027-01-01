import { useEffect, useState } from "react";
import { localDate } from "./kitchen";
import { downloadName, offlinePage, portableImages } from "./offline";
import type { Recipe } from "./sync";

export default function PortableRecipe({ recipe, load, warning }: {
  recipe: Recipe; load: (digest: string) => Promise<Blob | undefined>; warning: string;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<{ data: Blob; note: string }>();
  const [url, setUrl] = useState("");
  useEffect(() => {
    if (!result) return;
    const link = URL.createObjectURL(result.data);
    setUrl(link);
    return () => URL.revokeObjectURL(link);
  }, [result]);
  if (recipe.summary_only || !recipe.steps?.length) return null;
  async function prepare() {
    setBusy(true); setError("");
    try {
      const { images, total } = await portableImages(recipe, load);
      const html = offlinePage(recipe, images, warning, localDate());
      setResult({ data: new Blob([html], { type: "text/html;charset=utf-8" }),
        note: total ? "已附 " + images.size + " / " + total + " 张图片" : "仅文字" });
    } catch { setError("生成失败，请重试"); }
    finally { setBusy(false); }
  }
  if (url && result) return <a download={downloadName(recipe.title)} href={url}>
    保存到本机 · {result.note} ↓
  </a>;
  return <button title="保存后可离线查看，文件不会随菜单更新" disabled={busy} onClick={() => void prepare()}>
    {busy ? "准备图片中…" : error || "生成离线版"}</button>;
}
