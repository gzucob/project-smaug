import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { BackgroundRefresh } from "@/components/BackgroundRefresh";
import { BalanceSheetTable } from "@/components/BalanceSheetTable";
import { CashFlowStatementTable } from "@/components/CashFlowStatementTable";
import { CompanyExplorer } from "@/components/CompanyExplorer";
import { FavoriteButton } from "@/components/FavoriteButton";
import { IncomeStatementTable } from "@/components/IncomeStatementTable";
import { IndicatorGrid } from "@/components/IndicatorGrid";
import { TickerSearchInput } from "@/components/TickerSearchInput";

function Favorites() {
  const [favorited, setFavorited] = useState(false);
  return <>
    <button type="button" onClick={() => setFavorited(true)}>Atualizar favoritos do servidor</button>
    <FavoriteButton ticker="PETR4" favorited={favorited} />
  </>;
}

function Refresh() {
  const [mounted, setMounted] = useState(false);
  const [revision, setRevision] = useState("old");
  useEffect(() => {
    const refresh = () => setRevision("new");
    window.addEventListener("smaug:refresh", refresh);
    return () => window.removeEventListener("smaug:refresh", refresh);
  }, []);
  return <>
    <button type="button" onClick={() => setMounted(!mounted)}>Alternar atualização</button>
    <label>Campo ativo <input /></label>
    {mounted && <BackgroundRefresh initialRevision={revision} showProgress />}
  </>;
}

const companies = Array.from({ length: 12 }, (_, index) => ({
  ticker: `TST${String(index + 1).padStart(2, "0")}`,
  issuer: index === 11 ? "Indústria Única" : `Companhia ${index + 1}`,
  reference_date: "2025-12-31",
  view: "ttm_live",
  classification: { setor: index === 11 ? "Energia" : "Bancos" },
  price: "20",
  indicators: { roe: "0.1", pe_basic: null },
}));

const history = [2023, 2024].map((year) => ({
  reference_date: `${year}-12-31`,
  indicators: {
    current_assets: "12000000",
    noncurrent_assets: "9000000",
    total_assets: "21000000",
    current_liabilities: "5000000",
    noncurrent_liabilities: "6000000",
    equity_total: "10000000",
    fcf: "3000000",
  },
  income_statement: { revenue: "15000000", net_income_total: "5000000" },
  cash_flow_statement: [
    { code: "6.01", name: "Caixa operacional", value: "10000000" },
    { code: "6.01.01", name: "Caixa gerado nas operações", value: "8000000" },
  ],
}));

const ratios = [2023, 2024].map((year, index) => ({
  reference_date: `${year}-12-31`,
  indicators: {
    roe: 0.1 + index * 0.04,
    roe_total: 0.08 + index * 0.04,
    pe_basic: 5 + index,
    null_reasons: {},
  },
}));
const live = {
  reference_date: "2025-06-30",
  indicators: { roe: "0.19", roe_total: "0.17", pe_basic: "7.4", null_reasons: {} },
};

const examples = {
  favorites: <Favorites />,
  refresh: <Refresh />,
  search: <TickerSearchInput options={[
    { ticker: "PETR4", issuer: "Petróleo Brasileiro" },
    { ticker: "PETR3", issuer: "Petróleo Brasileiro" },
  ]} />,
  explorer: <CompanyExplorer analyses={companies} />,
  balance: <BalanceSheetTable history={history} />,
  cash: <CashFlowStatementTable history={history} />,
  income: <IncomeStatementTable history={history} ttm={null} />,
  indicators: <IndicatorGrid
    indicators={live.indicators} compare={ratios[1].indicators} compareLabel="2024"
    history={ratios} ttm={live} isCurrent
  />,
};

const name = new URLSearchParams(location.search).get("fixture");
createRoot(document.getElementById("root")).render(examples[name]);
