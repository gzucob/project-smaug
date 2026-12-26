import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

test("a failed source archive stops the gate before any checks", () => {
  const temporary = mkdtempSync(join(tmpdir(), "smaug-node-gate-test-"));
  try {
    const fakeTar = join(temporary, "tar");
    writeFileSync(fakeTar, "#!/bin/sh\nexit 42\n");
    chmodSync(fakeTar, 0o755);
    const result = spawnSync("sh", [fileURLToPath(new URL("./node_gate.sh", import.meta.url))], {
      env: { ...process.env, PATH: `${temporary}:${process.env.PATH}` },
      encoding: "utf8",
    });
    assert.equal(result.status, 42);
    assert.doesNotMatch(result.stdout, /typecheck|build|Product frontend/);
  } finally {
    rmSync(temporary, { recursive: true, force: true });
  }
});
