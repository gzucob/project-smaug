import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { coverageGaps, runCoverage } from "./js_coverage.mjs";

function fixture(t) {
  const cwd = mkdtempSync(join(tmpdir(), "smaug-coverage-fixture-"));
  t.after(() => rmSync(cwd, { recursive: true, force: true }));
  const numbers = Array.from({ length: 20 }, (_, index) => index + 1);
  const measured = join(cwd, "measured.ts");
  writeFileSync(measured, numbers.map((number) => `console.log(${number});`).join("\n"));
  writeFileSync(join(cwd, "unloaded.tsx"), "export const view = <span />;\n");
  writeFileSync(join(cwd, "types.d.mts"), "export declare const label: string;\n");
  writeFileSync(join(cwd, "ignored.test.mjs"), "throw new Error('test source');\n");
  const suite = { label: "Fixture", cwd, sources: ["**/*"], tests: ["*.test.mjs"] };
  const coverage = (hits) => ({
    [measured]: {
      statementMap: Object.fromEntries(numbers.map((line) => [line, { start: { line } }])),
      s: Object.fromEntries(numbers.map((line) => [line, Number(line <= hits)])),
    },
  });
  return { suite, coverage };
}

test("uses exact coverage and counts source files missing from the report", (t) => {
  const { suite, coverage } = fixture(t);
  assert.deepEqual(coverageGaps(suite, coverage(17)), [
    `${join(suite.cwd, "measured.ts")}: 17/20 executable lines`,
    `${join(suite.cwd, "unloaded.tsx")}: 0/1 executable lines`,
  ]);
  assert.deepEqual(coverageGaps(suite, coverage(20)), [
    `${join(suite.cwd, "unloaded.tsx")}: 0/1 executable lines`,
  ]);
});

test("requires passing suites, reports gaps and cleans temporary reports", (t) => {
  const { suite, coverage } = fixture(t);
  const diagnostics = t.mock.method(console, "log", () => {});
  let reportDir;
  const collect = (report) => (_node, args, options) => {
    assert.equal(options.cwd, suite.cwd);
    assert.ok(args.includes("--all"));
    reportDir = args[args.indexOf("--report-dir") + 1];
    mkdirSync(reportDir);
    writeFileSync(join(reportDir, "coverage-final.json"), JSON.stringify(report));
    return { status: 0 };
  };
  assert.equal(runCoverage([suite], collect(coverage(18))), 0);
  assert.ok(diagnostics.mock.calls.some(({ arguments: [message] }) => /unloaded\.tsx: 0\/1/.test(message)));
  assert.equal(existsSync(reportDir), false);
  rmSync(join(suite.cwd, "unloaded.tsx"));
  assert.equal(runCoverage([suite], collect(coverage(18))), 0);
  assert.equal(runCoverage([suite], () => ({ status: 1 })), 1);
  assert.throws(() => runCoverage([suite], () => ({ error: new Error("spawn failed") })), {
    message: "spawn failed",
  });
});

test("combines browser and Node line hits and fails when the browser regression fails", (t) => {
  const { suite, coverage } = fixture(t);
  t.mock.method(console, "log", () => {});
  suite.browser = "tests/controls.browser.mjs";
  rmSync(join(suite.cwd, "unloaded.tsx"));
  const fromNode = coverage(10);
  const fromBrowser = coverage(18);
  for (const file of Object.values(fromBrowser)) {
    for (const id of Object.keys(file.s)) {
      if (Number(id) <= 10) file.s[id] = 0;
    }
  }

  function runner(browserStatus) {
    return (_node, args) => {
      if (args[0] === suite.browser) {
        if (browserStatus === 0) writeFileSync(args[1], JSON.stringify(fromBrowser));
        return { status: browserStatus };
      }
      const report = args[args.indexOf("--report-dir") + 1];
      mkdirSync(report);
      writeFileSync(join(report, "coverage-final.json"), JSON.stringify(fromNode));
      return { status: 0 };
    };
  }

  assert.equal(runCoverage([suite], runner(0)), 0);
  assert.deepEqual(coverageGaps(suite, fromNode, fromBrowser), [
    `${join(suite.cwd, "measured.ts")}: 18/20 executable lines`,
  ]);
  assert.equal(runCoverage([suite], runner(1)), 1);
});
