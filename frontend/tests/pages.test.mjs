import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { prerenderToNodeStream } from "react-dom/static";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime.js";
import { frontendHooks } from "./load-frontend.mjs";

const { default: HomePage } = await import("../src/app/page.tsx");
const { default: RootLayout, metadata } = await import("../src/app/layout.tsx");
const { default: PortfolioPage } = await import("../src/app/portfolio/page.tsx");
const { default: TickerPage, generateMetadata } = await import("../src/app/ticker/%5Bsymbol%5D/page.tsx");
frontendHooks.deregister();

const company = (ticker, marketCap, roe, issuer) => ({
  ticker,
  view: "ttm_live",
  reference_date: "2025-12-31",
  classification: { setor: "Financeiro", subsetor: "Bancos", segmento: "Bancos" },
  issuer,
  price: "18",
  price_as_traded: "36",
  indicators: { roe, dividend_yield: "0.06", pe_basic: "8.5", market_cap: marketCap },
});

async function render(page) {
  const content = await page();
  const { prelude } = await prerenderToNodeStream(createElement(AppRouterContext.Provider, {
    value: { refresh() {} },
  }, content));
  prelude.setEncoding("utf8");
  let html = "";
  for await (const chunk of prelude) html += chunk;
  return html.replaceAll("<!-- -->", "");
}

function api(t, payloads) {
  t.mock.method(globalThis, "fetch", async (url) => {
    const path = new URL(url).pathname;
    const payload = path === "/data/revision" ? { revision: "ready" } : payloads[path];
    if (payload instanceof Response) return payload.clone();
    return payload === undefined ? new Response(null, { status: 503 }) : Response.json(payload);
  });
}

test("layout renders Portuguese navigation and its shared company search", async (t) => {
  api(t, { "/analysis/summary": [company("PETR4", "900", "0.1", "Petrobras")] });
  assert.match(metadata.title, /Smaug/);
  const page = await render(() => createElement(RootLayout, null, "Conteúdo de teste"));
  assert.match(page, /<html lang="pt-BR"/);
  assert.match(page, /href="\/portfolio"[^>]*>Favoritos<\/a>/);
  assert.match(page, /placeholder="Ticker ou nome…"/);
  assert.match(page, /<main[^>]*>Conteúdo de teste<\/main>/);
});

test("home rankings order persisted decimals and omit missing values", async (t) => {
  api(t, { "/analysis/summary": [company("LOW3", "80", "0.3"), company("HIGH3", "900", "0.1", "Banco Exemplo"), company("NULL3", null, null)] });
  const page = await render(HomePage);
  assert.match(page, /Explorar empresas/);
  assert.match(page, /3 ativos disponíveis/);
  const market = page.split("Maior valor de mercado")[1].split("Maior retorno sobre patrimônio")[0];
  assert.match(market, /HIGH3.*LOW3/);
  assert.doesNotMatch(market, /NULL3/);
  const returns = page.split("Maior retorno sobre patrimônio")[1].split("Maior dividend yield")[0];
  assert.match(returns, /LOW3.*HIGH3/);
});

test("ticker routes distinguish unavailable analysis, absent tickers and empty views", async (t) => {
  const params = { params: Promise.resolve({ symbol: "petr4" }) };
  assert.deepEqual(await generateMetadata(params), { title: "PETR4 — Smaug" });
  const openTicker = () => TickerPage(params);
  const payloads = {};
  api(t, payloads);
  assert.match(await render(openTicker), /Não foi possível carregar a análise/);
  payloads["/analysis/PETR4"] = new Response(null, { status: 404 });
  assert.match(await render(openTicker), /Ticker não encontrado.*Não há análise computada para PETR4/);
  payloads["/analysis/PETR4"] = { ticker: "PETR4", ttm: null, history: [] };
  assert.match(await render(openTicker), /Sem dados disponíveis/);
});

test("ticker detail shows the traded headline and the adjusted history on their own bases", async (t) => {
  const current = {
    ...company("PETR4", "30000000000", "0.184", "Petróleo Brasileiro"),
    calculation_contract_version: "current-contract",
    price_source_session: "2025-12-30",
    indicators: { null_reasons: {}, roe: "0.184", pe_basic: "6.5" },
  };
  const closed = {
    ...current,
    view: "closed_year",
    reference_date: "2024-12-31",
    calculation_contract_version: "old-contract",
  };
  const payloads = {
    "/analysis/PETR4": { ticker: "PETR4", ttm: current, history: [closed] },
    "/portfolio": [{ ticker: "PETR4" }],
    "/shareholders/PETR4/position": { coverage: "unavailable" },
    "/prices/PETR4/history": {
      points: [
        { session: "2025-11-28", adjusted: "15", as_traded: "30" },
        { session: "2025-12-30", adjusted: "19", as_traded: "38" },
      ],
      gaps: [],
    },
  };
  api(t, payloads);
  const page = await render(() => TickerPage({ params: Promise.resolve({ symbol: "petr4" }) }));
  assert.match(page, /<h1[^>]*>PETR4<\/h1>.*R\$ 36,00/);
  assert.match(page, /Último fechamento · 30\/12\/2025.*R\$ 19,00/);
  assert.match(page, /Histórico limitado a exercícios com a mesma metodologia/);
  assert.match(page, /Ainda não há uma posição acionária válida/);
  assert.match(page, /href="#balanco"/);

  const filed = {
    ...closed,
    income_statement: { revenue: "15000000", net_income_total: "1000000" },
    cash_flow_statement: [
      { code: "6.01", name: "Caixa operacional", value: "12000000" },
      { code: "6.01.01", name: "Caixa gerado nas operações", value: "9000000" },
    ],
  };
  payloads["/analysis/PETR4"] = {
    ticker: "PETR4", ttm: null, history: [{ ...filed, reference_date: "2023-12-31" }, filed],
  };
  payloads["/prices/PETR4/history"] = new Response(null, { status: 404 });
  const historical = await render(() => TickerPage({ params: Promise.resolve({ symbol: "petr4" }) }));
  assert.match(historical, /href="#historico"/);
  assert.match(historical, /href="#demonstrativos"/);
  assert.match(historical, /Demonstração de resultados.*Receita líquida.*15 mi/);
  assert.match(historical, /Caixa operacional.*Caixa gerado nas operações/);
  assert.match(historical, /Histórico de proventos/);
  assert.match(historical, /O histórico de cotação deste ativo ainda não está disponível/);
});

test("home keeps the offline and empty states distinct", async (t) => {
  const payloads = {};
  api(t, payloads);
  assert.match(await render(HomePage), /Não foi possível carregar os destaques agora/);
  payloads["/analysis/summary"] = [];
  const empty = await render(HomePage);
  assert.match(empty, /0 ativos disponíveis/);
  assert.doesNotMatch(empty, /id="home-rankings"/);
});

test("favorites preserve entries with no analysis and remain readable when summaries fail", async (t) => {
  const payloads = {
    "/portfolio": [{ ticker: "BBAS3" }, { ticker: "MISS3" }],
    "/analysis/summary": [company("bbas3", "300", "0.2", "Banco do Brasil")],
  };
  api(t, payloads);
  const page = await render(PortfolioPage);
  assert.match(page, />1<\/span> de 2 favoritos analisados/);
  assert.match(page, /aria-label="Bancos".*BBAS3/);
  assert.match(page, /aria-label="Sem classificação".*MISS3.*Ainda não calculado/);

  delete payloads["/analysis/summary"];
  const unavailable = await render(PortfolioPage);
  assert.match(unavailable, /Seus favoritos continuam salvos/);
  assert.match(unavailable, /MISS3.*Análise indisponível no momento/);
  payloads["/portfolio"] = [];
  assert.match(await render(PortfolioPage), /Buscar um ticker/);
  delete payloads["/portfolio"];
  assert.match(await render(PortfolioPage), /Não foi possível carregar os dados/);
});
