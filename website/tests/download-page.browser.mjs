import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { measureBrowser } from "../../frontend/tests/browser-fixture.mjs";
import { githubURL, installerName } from "../src/downloads.ts";

const website = fileURLToPath(new URL("../", import.meta.url));
const version = "2026.11.28-aaaaaaaaaaaa";
const filename = installerName(version);
const asset = `${githubURL}/releases/download/${version}/${filename}`;

await measureBrowser(process.argv[2], website, async ({ browser, url, collect }) => {
  const page = await browser.newPage({ userAgent: "Windows NT 10.0" });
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
  assert.equal(await page.locator("select, input[type=radio]").count(), 0);
  assert.equal(await page.locator("code").textContent(), ".\\install-windows.bat");
  await page.getByText(/Abra o PowerShell/).waitFor();
  await collect(page);
  await page.close();

  for (const [userAgent, command] of [
    ["Macintosh", "sh install-macos.command"],
    ["X11; Linux", "sh install-linux.sh"],
    ["Android; Linux", null],
    ["unknown", null],
  ]) {
    const device = await browser.newPage({ userAgent });
    await device.route("**/release.json", (route) => route.fulfill({ json: { version, assets: { [filename]: asset, [filename + ".sha256"]: asset + ".sha256" } } }));
    await device.goto(url);
    const link = device.getByRole("link", { name: "Baixar Smaug (.zip)" });
    assert.equal(await link.getAttribute("href"), asset);
    if (command) assert.equal(await device.locator("code").textContent(), command);
    else {
      assert.equal(await device.locator("code").count(), 0);
      await device.getByRole("link", { name: /Consulte os comandos/ }).waitFor();
    }
    await collect(device);
    await device.close();
  }

  const failure = await browser.newPage();
  failure.setDefaultTimeout(8000);
  await failure.route("**/release.json", (route) => route.fulfill({ status: 503 }));
  await failure.goto(url);
  await failure.getByRole("button", { name: "Instalador indisponível" }).waitFor();
  assert.equal(await failure.getByRole("link", { name: /Baixar Smaug/ }).count(), 0);
  await collect(failure);
  await failure.close();
});
