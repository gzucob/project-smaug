import assert from "node:assert/strict";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import react from "../../website/node_modules/@vitejs/plugin-react/dist/index.js";
import { measureBrowser } from "./browser-fixture.mjs";

const frontend = fileURLToPath(new URL("../", import.meta.url));
const config = {
  configFile: false,
  plugins: [react()],
  resolve: {
    alias: {
      "@": resolve(frontend, "src"),
      "next/link": resolve(frontend, "tests/browser-router.jsx"),
      "next/navigation": resolve(frontend, "tests/browser-router.jsx"),
    },
  },
};

await measureBrowser(process.argv[2], frontend, async ({ browser, url, collect }) => {
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  const fixture = (name) => `${url}tests/coverage-browser.html?fixture=${name}`;
  const waitForRoute = (path) => page.waitForFunction(
    (target) => document.documentElement.dataset.pushed === target, path,
  );

  const writes = [];
  let rejectDelete = true;
  await page.route("**/api/portfolio/PETR4", (route) => {
    const method = route.request().method();
    writes.push(method);
    return route.fulfill({ status: method === "DELETE" && rejectDelete ? 503 : 204 });
  });
  await page.goto(fixture("favorites"));
  await page.getByRole("button", { name: "Adicionar PETR4 aos favoritos" }).click();
  const remove = page.getByRole("button", { name: "Remover PETR4 dos favoritos" });
  await remove.click();
  await page.getByText("Não foi possível atualizar os favoritos. Tente novamente.").waitFor();
  assert.equal(await remove.getAttribute("aria-pressed"), "true");
  rejectDelete = false;
  await remove.click();
  await page.getByRole("button", { name: "Adicionar PETR4 aos favoritos" }).waitFor();
  assert.deepEqual(writes, ["POST", "DELETE", "DELETE"]);
  await page.getByRole("button", { name: "Atualizar favoritos do servidor" }).click();
  await remove.waitFor();
  assert.deepEqual(writes, ["POST", "DELETE", "DELETE"]);
  await collect(page);

  await page.goto(fixture("search"));
  const search = page.getByRole("combobox", { name: "Buscar por ticker ou nome da empresa" });
  await search.fill("petroleo");
  await page.getByRole("option", { name: /PETR4/ }).click();
  await waitForRoute("/ticker/PETR4");
  await search.fill("petr3");
  await page.locator("form").evaluate((form) => form.requestSubmit());
  await waitForRoute("/ticker/PETR3");
  await search.fill("aaaa3");
  await page.locator("form").evaluate((form) => form.requestSubmit());
  await waitForRoute("/ticker/AAAA3");
  await collect(page);

  await page.goto(fixture("explorer"));
  await page.getByRole("button", { name: /Próxima/ }).click();
  await page.getByRole("link", { name: /TST12/ }).waitFor();
  await page.getByRole("button", { name: /Anterior/ }).click();
  await page.getByRole("link", { name: /TST01/ }).waitFor();
  await page.getByRole("button", { name: "Filtrar por setor" }).click();
  await page.getByRole("option", { name: "Energia" }).click();
  await page.getByRole("link", { name: /TST12/ }).waitFor();
  await page.getByRole("textbox", { name: "Filtrar por ticker ou empresa" }).fill("não existe");
  await page.getByText("Nenhum ativo encontrado com esses filtros.").waitFor();
  await collect(page);

  let progress = {
    state: "running", enabled: true, stage: "calculating_indicators", issues: [],
    progress_current: 50, progress_total: 100, progress_unit: "tickers",
    last_successful_revision: "snapshot",
  };
  await page.route("**/api/data-revision", (route) => route.fulfill({ json: { revision: "new", progress } }));
  await page.goto(fixture("refresh"));
  await page.getByRole("button", { name: "Alternar atualização" }).waitFor();
  const revision = page.waitForResponse("**/api/data-revision");
  await page.evaluate(() => {
    document.querySelector("input").focus();
    document.querySelector("button").click();
  });
  await revision;
  assert.equal(await page.locator("html").getAttribute("data-refreshes"), null);
  await page.getByText("50 de 100 ativos").waitFor();
  await page.getByRole("textbox", { name: "Campo ativo" }).blur();
  await page.waitForFunction(() => Number(document.documentElement.dataset.refreshes) >= 1);
  const summary = page.getByRole("button", { name: /Calculando indicadores/ });
  await summary.press("Enter");
  assert.equal(await summary.getAttribute("aria-expanded"), "false");
  progress = { ...progress, stage: "restoring_mongo", progress_total: null, progress_current: null };
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.getByText("Restaurando a base de dados").waitFor();
  assert.equal(await page.locator("progress").count(), 0);
  progress = { ...progress, state: "failed", retry_at: new Date().toISOString() };
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.getByRole("button", { name: /Atualização interrompida/ }).click();
  await page.getByText(/Nova tentativa prevista/).waitFor();
  progress = { ...progress, state: "completed", stage: "completed", completed_at: new Date().toISOString() };
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.getByText(/Última atualização em/).waitFor();
  assert.equal(await page.locator("html").getAttribute("data-refreshes"), "1");
  await page.getByRole("button", { name: "Alternar atualização" }).click();
  await collect(page);

  async function fullAmounts() {
    await page.getByRole("button", { name: "Valores simples" }).click();
    await page.getByRole("option", { name: "Valores completos" }).click();
  }

  await page.goto(fixture("cash"));
  await page.getByRole("button", { name: "Entenda nossos dados" }).click();
  assert.equal(await page.getByRole("button", { name: "Entenda nossos dados" }).getAttribute("aria-expanded"), "true");
  await fullAmounts();
  await page.getByRole("cell", { name: "8.000.000" }).first().waitFor();
  await page.getByRole("button", { name: "Ver gráfico de Caixa gerado nas operações" }).click();
  await page.getByRole("button", { name: "Ocultar gráfico de Caixa gerado nas operações" }).waitFor();
  await page.getByRole("button", { name: "Recolher Caixa operacional", exact: true }).click();
  await page.getByRole("button", { name: "Ocultar gráfico de Caixa gerado nas operações" }).waitFor({ state: "hidden" });
  await page.getByRole("button", { name: "Expandir tudo" }).click();
  await page.getByRole("button", { name: "Ver gráfico de Caixa gerado nas operações" }).waitFor();
  await page.getByRole("button", { name: "Recolher tudo" }).click();
  await page.getByRole("button", { name: "Ver gráfico de fluxo de caixa livre" }).click();
  await page.getByRole("button", { name: "Ocultar gráfico de fluxo de caixa livre" }).waitFor();
  await collect(page);

  await page.goto(fixture("income"));
  await page.getByRole("button", { name: "Entenda nossos dados" }).click();
  await fullAmounts();
  await page.getByRole("cell", { name: "15.000.000" }).first().waitFor();
  await page.getByRole("button", { name: "Ver gráfico de Receita líquida" }).click();
  await page.getByRole("button", { name: "Ocultar gráfico de Receita líquida" }).click();
  await page.getByRole("button", { name: "Máx", exact: true }).click();
  assert.equal(await page.getByRole("button", { name: "Máx", exact: true }).getAttribute("aria-pressed"), "true");
  await collect(page);

  await page.goto(fixture("balance"));
  await page.getByRole("button", { name: "Entenda nossos dados" }).click();
  await fullAmounts();
  await page.getByRole("cell", { name: "21.000.000" }).first().waitFor();
  await page.getByRole("button", { name: "Recolher tudo" }).click();
  await page.getByRole("button", { name: "Expandir tudo" }).click();
  await page.getByRole("button", { name: "Ver gráfico de Ativo circulante" }).click();
  await page.getByRole("button", { name: "Ocultar gráfico de Ativo circulante" }).waitFor();
  await page.getByRole("button", { name: "Recolher tudo" }).click();
  await page.getByRole("button", { name: "Ocultar gráfico de Ativo circulante" }).waitFor({ state: "hidden" });
  await collect(page);

  await page.goto(fixture("indicators"));
  const grid = page.getByRole("tabpanel", { name: "Indicadores", exact: true });
  await page.getByRole("button", { name: "Recolher tudo", exact: true }).click();
  assert.equal(await grid.getByRole("button", { name: "Sobre ROE", exact: true }).count(), 0);
  await page.getByRole("button", { name: "Expandir tudo", exact: true }).click();
  await grid.getByRole("button", { name: "Sobre ROE", exact: true }).click();
  const details = page.getByRole("dialog");
  await details.getByText("19,0%", { exact: true }).first().waitFor();
  await details.getByRole("button", { name: "consolidado", exact: true }).click();
  await details.getByText("17,0%", { exact: true }).first().waitFor();
  await details.getByRole("button", { name: "Ver em linha" }).click();
  assert.equal(await details.getByRole("button", { name: "Ver em linha" }).getAttribute("aria-pressed"), "true");
  await details.getByRole("button", { name: "Ver em barras" }).click();
  await details.getByRole("tab", { name: "Como calculamos" }).click();
  await details.getByRole("heading", { name: "Fórmula" }).waitFor();
  await details.getByRole("button", { name: "Trocar de indicador" }).click();
  await page.getByRole("option", { name: "P/L", exact: true }).click();
  await details.getByText("7,40×", { exact: true }).first().waitFor();
  await details.getByRole("button", { name: "Fechar" }).click();
  await details.waitFor({ state: "hidden" });

  await page.getByRole("tab", { name: "Histórico de indicadores" }).click();
  await page.getByRole("button", { name: "10 anos" }).click();
  await page.getByRole("button", { name: "Filtrar indicadores" }).click();
  const filter = page.getByRole("dialog", { name: "Filtrar indicadores" });
  await filter.getByRole("button", { name: "Limpar" }).click();
  await filter.getByRole("searchbox").fill("ROE");
  await filter.getByRole("button", { name: "Selecionar todos" }).click();
  await filter.getByRole("button", { name: "Aplicar filtro" }).click();
  const historical = page.getByRole("region", { name: "Histórico de indicadores por período" });
  await historical.getByRole("button", { name: "Sobre ROE", exact: true }).waitFor();
  assert.equal(await historical.getByRole("button", { name: "Sobre P/L", exact: true }).count(), 0);
  await page.getByRole("button", { name: "Filtrar indicadores" }).click();
  await filter.getByRole("searchbox").fill("não existe");
  await filter.getByText("Nenhum indicador encontrado.").waitFor();
  await filter.getByRole("button", { name: "Cancelar" }).click();
  await historical.getByRole("button", { name: "Sobre ROE", exact: true }).waitFor();
  await collect(page);
  await page.close();
}, config);
