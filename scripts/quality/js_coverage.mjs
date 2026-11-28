import { globSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { extname, join, resolve } from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import instrumentation from "istanbul-lib-instrument";

const root = fileURLToPath(new URL("../../", import.meta.url));
const c8 = fileURLToPath(new URL("./node_modules/c8/bin/c8.js", import.meta.url));
const extensions = [".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx", ".cts", ".mts"];
const excluded = ["**/node_modules/**", "**/*.test.*", "**/*.d.ts", "**/*.d.cts", "**/*.d.mts"];
const suites = [
  {
    label: "Product frontend",
    cwd: join(root, "frontend"),
    sources: ["src/**", "scripts/**", "*.config.*"],
    tests: ["tests/*.test.mjs"],
    browser: "tests/client-controls.browser.mjs",
  },
  {
    label: "Distribution website",
    cwd: join(root, "website"),
    sources: ["src/**", "scripts/**", "*.config.*"],
    tests: ["src/downloads.test.ts", "scripts/prepare-release.test.mjs"],
    browser: "tests/download-page.browser.mjs",
  },
  {
    label: "Installer interface",
    cwd: join(root, "installer"),
    sources: ["ui/**"],
    tests: ["tests/*.test.cjs"],
  },
  {
    label: "Quality tooling",
    cwd: join(root, "scripts", "quality"),
    sources: ["**/*"],
    tests: ["*.test.mjs"],
  },
];

export function coverageGaps(suite, ...reports) {
  const measured = reports.map((report) => new Map(
    Object.entries(report).map(([path, file]) => [resolve(path), file]),
  ));
  const failures = [];
  const sources = globSync(suite.sources, { cwd: suite.cwd, exclude: excluded });
  for (const source of sources.sort()) {
    const extension = extname(source);
    if (!extensions.includes(extension)) continue;
    const path = resolve(suite.cwd, source);
    const parserPlugins = ["typescript"];
    if (![".ts", ".cts", ".mts"].includes(extension)) parserPlugins.push("jsx");
    const instrumenter = instrumentation.createInstrumenter({ parserPlugins });
    instrumenter.instrumentSync(readFileSync(path, "utf8"), path);
    const statements = Object.values(instrumenter.lastFileCoverage().statementMap);
    const executable = new Set(statements.map(({ start }) => start.line));
    const covered = new Set();
    for (const report of measured) {
      const file = report.get(path);
      for (const [id, { start }] of Object.entries(file?.statementMap ?? {})) {
        if (executable.has(start.line) && file.s[id] > 0) {
          covered.add(start.line);
        }
      }
    }
    if (covered.size < executable.size) {
      failures.push(`${path}: ${covered.size}/${executable.size} executable lines`);
    }
  }
  return failures;
}

export function runCoverage(selected = suites, spawn = spawnSync) {
  const reports = mkdtempSync(join(tmpdir(), "smaug-js-coverage-"));
  let failed = false;
  try {
    for (const [index, suite] of selected.entries()) {
      console.log(suite.label);
      const report = join(reports, String(index));
      const result = spawn(process.execPath, [
        c8, "--all", "--reporter=json", "--report-dir", report,
        "--temp-directory", join(report, "v8"),
        ...extensions.flatMap((extension) => ["--extension", extension]),
        ...suite.sources.flatMap((glob) => ["--include", glob]),
        ...excluded.flatMap((glob) => ["--exclude", glob]),
        process.execPath, "--test", ...suite.tests,
      ], { cwd: suite.cwd, stdio: "inherit" });
      if (result.error) throw result.error;
      if (result.status !== 0) {
        failed = true;
        continue;
      }
      const files = [JSON.parse(readFileSync(join(report, "coverage-final.json"), "utf8"))];
      if (suite.browser) {
        const browserReport = join(report, "browser.json");
        const browser = spawn(process.execPath, [suite.browser, browserReport], {
          cwd: suite.cwd, stdio: "inherit",
        });
        if (browser.error) throw browser.error;
        if (browser.status !== 0) {
          failed = true;
          continue;
        }
        files.push(JSON.parse(readFileSync(browserReport, "utf8")));
      }
      for (const gap of coverageGaps(suite, ...files)) {
        console.log(gap);
      }
    }
  } finally {
    rmSync(reports, { recursive: true, force: true });
  }
  return Number(failed);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exitCode = runCoverage();
}
