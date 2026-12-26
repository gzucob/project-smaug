import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { measureBrowser } from "../../frontend/tests/browser-fixture.mjs";
import { githubURL, installerName } from "../src/downloads.ts";

const website = fileURLToPath(new URL("../", import.meta.url));
const version = "2026.11.28-aaaaaaaaaaaa";
const filename = installerName(version);
const asset = `${githubURL}/releases/download/${version}/${filename}`;

await measureBrowser(process.argv[2], website, async ({ browser, url, collect }) => {
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  let respond;
  const releaseReady = new Promise((done) => { respond = done; });
  await page.route("**/release.json", async (route) => {
    await releaseReady;
    await route.fulfill({ json: { version, assets: { [filename]: asset, [filename + ".sha256"]: asset + ".sha256" } } });
  });

  await page.goto(url);
  await page.getByRole("button", { name: "Verificando versão…" }).waitFor();
  respond();
  const download = page.getByRole("link", { name: "Baixar Smaug (.zip)" });
  await download.waitFor();
  assert.equal(await download.getAttribute("href"), asset);
  assert.equal(await page.getByRole("link", { name: "Verificar SHA-256" }).getAttribute("href"), asset + ".sha256");
  const system = page.getByRole("combobox", { name: /^Sistema/ });
  await system.selectOption("windows");
  await page.getByText(".\\install-windows.bat full").waitFor();
  await system.selectOption("macos");
  await page.getByText("sh install-macos.command full").waitFor();
  await page.getByRole("radio", { name: "Backend" }).check();
  await system.selectOption("linux");
  await page.getByText("sh install-linux.sh backend").waitFor();
  assert.equal(await download.getAttribute("href"), asset);
  await collect(page);
  await page.close();

  const failure = await browser.newPage();
  failure.setDefaultTimeout(8000);
  await failure.route("**/release.json", (route) => route.fulfill({ status: 503 }));
  await failure.goto(url);
  await failure.getByRole("button", { name: "Instalador indisponível" }).waitFor();
  assert.equal(await failure.getByRole("link", { name: /Baixar Smaug/ }).count(), 0);
  await collect(failure);
  await failure.close();
});
