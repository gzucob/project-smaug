import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { frontendHooks } from "./load-frontend.mjs";

const { ClassificationBadge } = await import("../src/components/ClassificationBadge.tsx");
const { CompanyOverview } = await import("../src/components/CompanyOverview.tsx");
const { DividendHistoryPanel } = await import("../src/components/DividendHistoryPanel.tsx");
const { HistoryTable } = await import("../src/components/HistoryTable.tsx");
const { HistoryStrip } = await import("../src/components/HistoryStrip.tsx");
const { SectionPlaceholder } = await import("../src/components/SectionPlaceholder.tsx");
const { SectorBadge } = await import("../src/components/SectorBadge.tsx");
const { ShareholderComposition } = await import("../src/components/ShareholderComposition.tsx");
const { SiteFooter } = await import("../src/components/SiteFooter.tsx");
const { Sparkline } = await import("../src/components/Sparkline.tsx");
const { TickerCard } = await import("../src/components/TickerCard.tsx");
const { ValuationSummary } = await import("../src/components/ValuationSummary.tsx");
const { VaultOffline } = await import("../src/components/VaultOffline.tsx");
const { ViewBadge } = await import("../src/components/ViewBadge.tsx");
const { default: Loading } = await import("../src/app/loading.tsx");
const { default: NotFound } = await import("../src/app/not-found.tsx");
frontendHooks.deregister();

const render = (component, properties) => renderToStaticMarkup(createElement(component, properties));
const petrobras = {
  issuer: "Petróleo Brasileiro S.A.",
  view: "ttm_live",
  reference_date: "2025-12-31",
  governance: { listing_segment: "nivel_2", ipo_date: "1977-07-20" },
  price: "19.25",
  price_as_traded: "38.50",
  indicators: { roe: "0.184", pe_basic: "6.50", pb: "1.23", tag_along: "0.8" },
};

test("badges and loading states identify the reference and preserve missing classification", () => {
  assert.match(render(ClassificationBadge, { classification: { setor: "Financeiro", segmento: " Bancos " } }), />Bancos</);
  assert.equal(render(ClassificationBadge, { classification: { setor: "Financeiro", segmento: " " } }), "");
  assert.match(render(SectorBadge, { sector: "bank" }), />Bancos</);
  assert.match(render(ViewBadge, { view: "ttm_live" }), />Atual</);
  assert.match(render(ViewBadge, { view: "closed_year", year: "2025" }), />Ano 2025</);
  assert.match(render(SectionPlaceholder, { label: "Proventos", tall: true }), /aria-busy="true".*min-h-64.*Carregando proventos/);
});

test("ticker cards distinguish unavailable analysis and prefer the as-traded price", () => {
  const properties = { ticker: "PETR4", sector: "commodity" };
  const card = render(TickerCard, { ...properties, analysis: petrobras, showIssuer: true });
  assert.match(card, /href="\/ticker\/PETR4"/);
  assert.match(card, /Petróleo Brasileiro S\.A\./);
  assert.match(card, /38,50/);
  assert.doesNotMatch(card, /19,25/);
  assert.match(render(TickerCard, { ...properties, analysis: null }), /Ainda não calculado/);
  assert.match(render(TickerCard, { ...properties, sector: "unclassified", analysis: null, unavailable: true }), /Análise indisponível/);
  assert.match(render(TickerCard, { ...properties, analysis: { ...petrobras, view: "closed_year", price_as_traded: null } }), /2025.*19,25/);
});

test("company highlights and valuation display the selected basis", () => {
  const current = render(CompanyOverview, { analysis: petrobras });
  assert.match(current, /Nível 2/);
  assert.match(current, /Tag Along/);
  assert.doesNotMatch(render(CompanyOverview, { analysis: { ...petrobras, view: "closed_year" } }), /Tag Along/);

  const analysis = {
    ...petrobras,
    price_basis: "split_adjusted",
    share_count_basis: "outstanding",
    indicator_contract: {
      pe_basic: {
        numerator: "security_price",
        denominator: "selected_basic_eps",
        basis: "security_selected_evidence",
        reference_period: "last_twelve_months",
        provenance: ["cvm", "b3"],
        share_basis: "analysis.share_count_basis",
      },
    },
  };
  const valuation = render(ValuationSummary, { analysis });
  assert.match(valuation, /preço do papel ÷ lucro por ação/);
  assert.match(valuation, /preço split_adjusted · ações outstanding/);
  assert.match(valuation, /fontes: CVM \+ B3/);
  assert.match(valuation, /6,50×/);
});

test("offline state guides recovery and the footer carries the investment notice", () => {
  const offline = render(VaultOffline, { message: "API offline", showBackHome: true });
  assert.match(offline, /Não foi possível carregar os dados/);
  assert.match(offline, /API offline/);
  assert.match(offline, /uvicorn smaug.entrypoints.api:app/);
  assert.match(offline, /href="\/"[^>]*>Voltar ao início/);
  assert.match(render(SiteFooter), /Não é recomendação de investimento/);
  assert.match(render(Loading), /aria-busy="true".*Carregando página/);
  assert.match(render(NotFound), /404.*A página que você procura não existe.*Voltar ao início/);
});

test("sparklines plot real observations and report an insufficient series", () => {
  assert.match(render(Sparkline, { values: [1, null], color: "blue" }), /série insuficiente/);
  const graph = render(Sparkline, { values: [1, null, 3], color: "blue", width: 100, height: 40 });
  assert.match(graph, /d="M3\.0,33\.6 L97\.0,6\.4"/);
  assert.match(graph, /<circle cx="97"/);
});

test("shareholding displays the filed percentage and distinguishes missing source states", () => {
  const position = {
    ticker: "PETR4",
    coverage: "available",
    reference_date: "2025-12-31",
    version: 3,
    archive_year: 2025,
    positions: [
      {
        name: "Holding Exemplo",
        shareholder_type: "PJ",
        is_controller: true,
        ordinary_shares: "7700",
        ordinary_percent: "32.1234",
        preferred_shares: null,
        preferred_percent: null,
        total_shares: "7700",
        total_percent: "17.4821",
        class_positions: [{ share_class: "ON", shares: "7700", percent: "32.1234" }],
      },
      { name: "Pessoa Exemplo", shareholder_type: "PF", class_positions: [] },
    ],
  };
  const filed = render(ShareholderComposition, { position });
  assert.match(filed, /Referência do FRE:.*31\/12\/2025.*versão 3 · arquivo 2025/);
  assert.match(filed, /Holding Exemplo.*Pessoa jurídica · controlador/);
  assert.match(filed, /Por classe: ON 7,7 mil \(32,1234%\)/);
  assert.match(filed, /17,4821%/);
  assert.match(filed, /Pessoa Exemplo.*Pessoa física/);
  assert.match(render(ShareholderComposition, { position: null }), /Não foi possível consultar/);
  assert.match(render(ShareholderComposition, { position: { coverage: "unavailable" } }), /Ainda não há uma posição/);
  assert.match(render(ShareholderComposition, { position: { ...position, positions: [] } }), /não trouxe posições diretas/);
});

test("closed-year history orders years and keeps gaps with distinct causes", () => {
  const indicators = {
    revenue: "5000000",
    roe: "0.08",
    pe_basic: null,
    null_reasons: { net_debt: "inapplicable_regime", pe_basic: "missing_price" },
  };
  const table = render(HistoryTable, {
    history: [
      { reference_date: "2023-12-31", indicators },
      { reference_date: "2024-12-31", indicators },
    ],
  });
  assert.match(table, />2024<.*>2023</);
  assert.match(table, /R\$ 5 mi/);
  assert.match(table, />P\/L<.*text-copy-600">-<\/td>/);
  assert.doesNotMatch(table, />Dívida líquida</);
});

test("history trend preserves both directions and does not invent missing observations", () => {
  const history = [
    { reference_date: "2023-12-31", indicators: { roe: "0.1", net_margin: "0.2", null_reasons: {} } },
    { reference_date: "2024-12-31", indicators: { roe: "0.12", net_margin: "0.16", null_reasons: {} } },
  ];
  const rendered = render(HistoryStrip, { history });
  assert.match(rendered, /▲ 2,0%/);
  assert.match(rendered, /▼ 4,0%/);
  assert.match(rendered, /série insuficiente/);
  assert.match(rendered, /2023.*2024/);
});

test("dividend history displays the filed amount and each known payment date", () => {
  const props = { history: [], ttm: null };
  const rendered = render(DividendHistoryPanel, {
    ...props,
    cashHistory: {
      coverage: "available",
      events: [{
        event_type: "JRS CAP PROPRIO", share_class: "PN", amount_per_share: "0.01234567",
        last_with_right: "2024-04-15", approval_date: "2024-03-01",
        payment_dates: ["2024-05-29", "2024-06-27"],
      }],
    },
  });
  assert.match(rendered, />JCP<.*>PN<.*15\/04\/2024.*29\/05\/2024, 27\/06\/2024.*0,01234567/);
  assert.match(render(DividendHistoryPanel, { ...props, cashHistory: { coverage: "unresolved" } }), /classe deste ticker não está resolvida/);
  assert.match(render(DividendHistoryPanel, { ...props, cashHistory: { coverage: "available", events: [] } }), /confirmou cobertura, mas não há eventos/);
});
