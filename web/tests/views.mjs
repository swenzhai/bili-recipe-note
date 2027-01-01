import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import ts from "typescript";

// Render the same TSX component tree in the admin and family clients, including local Vite assets.
const src = new URL("../src/", import.meta.url);
registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL?.startsWith(src.href) && specifier.startsWith(".")) {
      for (const suffix of [".ts", ".tsx"]) {
        const file = new URL(specifier + suffix, context.parentURL);
        if (existsSync(file)) return { shortCircuit: true, url: file.href };
      }
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    if (!url.startsWith(src.href)) return next(url, context);
    const file = new URL(url);
    const result = source => ({ format: "module", shortCircuit: true, source });
    if (file.pathname.endsWith(".css")) return result("");
    if (file.pathname.endsWith(".svg")) return result("export default " + JSON.stringify(file.pathname.split("/").pop()));
    if (!file.pathname.endsWith(".tsx")) return next(url, context);
    return result(ts.transpileModule(readFileSync(file, "utf8"), {
      compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
    }).outputText);
  },
});
