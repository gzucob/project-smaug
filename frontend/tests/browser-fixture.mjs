import { createRequire } from "node:module";
import { writeFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { chromium } from "playwright";
import { createServer, normalizePath } from "../../website/node_modules/vite/dist/node/index.js";

const qualityRequire = createRequire(new URL("../../scripts/quality/package.json", import.meta.url));
const { createInstrumenter } = qualityRequire("istanbul-lib-instrument");

export async function measureBrowser(reportPath, root, testPage, config = {}) {
  const reports = {};
  const src = `${normalizePath(resolve(root, "src"))}/`;
  const instrument = {
    name: "smaug-test-coverage",
    enforce: "pre",
    transform(source, id) {
      if (!id.startsWith(src) || !/\.[cm]?[jt]sx?$/.test(id) || id.includes(".test.")) return;
      const parserPlugins = id.endsWith(".tsx") ? ["typescript", "jsx"] : ["typescript"];
      const instrumenter = createInstrumenter({ parserPlugins, produceSourceMap: true });
      return { code: instrumenter.instrumentSync(source, id), map: instrumenter.lastSourceMap() };
    },
  };
  const server = await createServer({
    ...config,
    root,
    cacheDir: resolve(dirname(reportPath), "vite-cache"),
    logLevel: "error",
    server: { host: "127.0.0.1", port: 0, watch: { ignored: ["**/*"] } },
    plugins: [instrument, ...(config.plugins ?? [])],
  });

  try {
    await server.listen();
    const { port } = server.httpServer.address();
    const browser = await launchBrowser();
    try {
      await testPage({
        browser,
        url: `http://127.0.0.1:${port}${server.config.base}`,
        async collect(page) {
          const results = await page.evaluate(() => globalThis.__coverage__);
          for (const [path, file] of Object.entries(results ?? {})) {
            const previous = reports[path];
            if (!previous) reports[path] = file;
            else for (const [id, hits] of Object.entries(file.s)) previous.s[id] += hits;
          }
        },
      });
    } finally {
      await browser.close();
    }
    if (!Object.keys(reports).length) throw new Error("Browser returned no source coverage");
    await writeFile(reportPath, JSON.stringify(reports));
  } finally {
    await server.close();
  }
}

async function launchBrowser() {
  try {
    return await chromium.launch();
  } catch (error) {
    if (process.platform !== "win32" || !String(error).includes("Executable doesn't exist")) throw error;
    return chromium.launch({ channel: "msedge" });
  }
}
