import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { measureBrowser } from "../../frontend/tests/browser-fixture.mjs";
import { githubURL, installerName } from "../src/downloads.ts";

const website = fileURLToPath(new URL("../", import.meta.url));
const version = "2026.11.28-aaaaaaaaaaaa";
const filename = installerName("macos", "arm64", "backend");
const asset = `${githubURL}/releases/download/${version}/${filename}`;

await measureBrowser(process.argv[2], website, async ({ browser, url, collect }) => {
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  let respond;
  const releaseReady = new Promise((done) => { respond = done; });
  await page.route("**/release.json", async (route) => {
    await releaseReady;
    await route.fulfill({ json: { version, assets: { [filename]: asset } } });
  });

  await page.goto(url);
  await page.getByRole("button", { name: "Verificando versão…" }).waitFor();
  respond();
  await page.getByRole("button", { name: "Escolha sistema e arquitetura" }).waitFor();
  const system = page.getByRole("combobox", { name: /^Sistema/ });
  const architecture = page.getByRole("combobox", { name: /^Arquitetura/ });
  await system.selectOption("macos");
  await architecture.selectOption("arm64");
  await page.getByRole("button", { name: "Instalador indisponível" }).waitFor();
  await page.getByRole("radio", { name: "Backend" }).check();
  assert.equal(await page.getByRole("link", { name: "Baixar Smaug Backend" }).getAttribute("href"), asset);
  await page.getByText("API e MCP, sem interface web. Os mesmos dados nas duas versões.").waitFor();
  await system.selectOption("linux");
  assert.equal(await architecture.inputValue(), "");
  await collect(page);
  await page.close();

  const failure = await browser.newPage();
  failure.setDefaultTimeout(8000);
  await failure.route("**/release.json", (route) => route.fulfill({ status: 503 }));
  await failure.goto(url);
  await failure.getByRole("button", { name: "Instalador indisponível" }).waitFor();
  assert.equal(await failure.getByRole("link", { name: "downloads no GitHub" }).getAttribute("href"), `${githubURL}/releases/latest`);
  await collect(failure);
  await failure.close();
});
