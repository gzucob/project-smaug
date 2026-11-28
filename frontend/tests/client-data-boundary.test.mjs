import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const script = fileURLToPath(new URL("../scripts/check-client-data-boundary.mjs", import.meta.url));

function run(root) {
  const result = spawnSync(process.execPath, [script, ...(root ? [root] : [])], { encoding: "utf8" });
  assert.ifError(result.error);
  return result;
}

test("the product client graph passes the checked-in data boundary", () => {
  const result = run();
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /Client data boundary passed \([1-9]\d* client entrypoints checked\)/);
});

test("the boundary detects network calls and transitive server imports and reports bad configuration", (t) => {
  const root = mkdtempSync(join(tmpdir(), "smaug-client-boundary-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const tsconfig = join(root, "tsconfig.json");
  writeFileSync(tsconfig, JSON.stringify({ compilerOptions: { paths: { "@/*": ["./src/*"] } } }));
  const files = {
    "src/page.tsx": `"use strict"; "use client"; export * from "./helper";`,
    "src/helper.ts": `
      export type Shape = import("./types").Shape;
      void import("@/lib/api");
      require("./other"); require("./other");
      fetch("/api/private"); globalThis.fetch("/api/private");
      axios("/api/private"); ky.get("/api/private");
      navigator.sendBeacon("/api/private"); new WebSocket("ws://localhost");
    `,
    "src/types.ts": "export type Shape = { ticker: string };",
    "src/other.ts": "import './helper';",
    "src/lib/api.ts": "export const api = '/';",
    "src/not-source.txt": "fetch()",
  };
  for (const [name, contents] of Object.entries(files)) {
    const path = join(root, name);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, contents);
  }

  const violations = run(root);
  assert.equal(violations.status, 1);
  for (const message of [
    "reaches", "src/lib/api.ts", "contains fetch()", "contains globalThis.fetch()",
    "contains axios()", "contains ky.get()", "contains navigator.sendBeacon()",
    "contains new WebSocket()",
  ]) {
    assert.ok(violations.stderr.includes(message), violations.stderr);
  }

  writeFileSync(tsconfig, '{"compilerOptions":');
  const invalid = run(root);
  assert.equal(invalid.status, 1);
  assert.ok(invalid.stderr.trim());
  assert.doesNotMatch(invalid.stderr, /boundary violations/);
});
