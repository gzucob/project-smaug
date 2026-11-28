import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const sourceRoot = new URL("../src/", import.meta.url);
const fontStub = `data:text/javascript,${encodeURIComponent(
  "export const Geist = ({ variable }) => ({ variable }); export { Geist as Geist_Mono, Geist as Newsreader };",
)}`;

export const frontendHooks = registerHooks({
  resolve(specifier, context, next) {
    if (specifier.startsWith("@/")) {
      for (const extension of [".ts", ".tsx"]) {
        const target = new URL(specifier.slice(2) + extension, sourceRoot);
        if (existsSync(fileURLToPath(target))) return next(target.href, context);
      }
    }
    if (["next/link", "next/navigation", "next/server"].includes(specifier)) {
      return next(`${specifier}.js`, context);
    }
    if (specifier === "next/font/google") return next(fontStub, context);
    if (specifier === "./globals.css") return next("data:text/javascript,export {}", context);
    return next(specifier, context);
  },
  load(url, context, next) {
    if (!url.startsWith(sourceRoot.href) || !url.endsWith(".tsx")) return next(url, context);
    const file = fileURLToPath(url);
    const { outputText } = ts.transpileModule(readFileSync(file, "utf8"), {
      fileName: file,
      compilerOptions: {
        target: ts.ScriptTarget.ES2022,
        module: ts.ModuleKind.ESNext,
        jsx: ts.JsxEmit.ReactJSX,
        inlineSourceMap: true,
        inlineSources: true,
      },
    });
    return { format: "module", source: outputText, shortCircuit: true };
  },
});
