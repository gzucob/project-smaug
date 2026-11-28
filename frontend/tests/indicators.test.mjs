import assert from "node:assert/strict";
import { test } from "node:test";
import { frontendHooks } from "./load-frontend.mjs";

const {
  axisFormatter, basisOf, basisPair, deltaText, formatKindOf, groupColor,
  indicatorGroupMeta, specByKey, specsByGroup, valueFormatter,
} = await import("../src/lib/indicators.ts");
const { indicatorDoc } = await import("../src/lib/indicator-docs.ts");
frontendHooks.deregister();

test("paired statement bases share one grid slot and retain their own documentation", () => {
  assert.deepEqual(basisPair("roe"), { controllers: "roe", total: "roe_total" });
  assert.deepEqual(basisPair("roe_total"), basisPair("roe"));
  assert.equal(basisOf("roe_total"), "total");
  assert.equal(basisOf("roe"), "controllers");
  assert.equal(basisPair("pb"), undefined);
  assert.ok(specsByGroup("Rentabilidade").some(({ key }) => key === "roe"));
  assert.ok(!specsByGroup("Rentabilidade").some(({ key }) => key === "roe_total"));
  assert.ok(!specsByGroup("Valuation").some(({ key }) => key === "market_cap"));
  assert.equal(specByKey("market_cap").label, "Valor de mercado");
  assert.equal(specByKey("unknown_indicator"), undefined);
  assert.match(specByKey("roe_total").hint, /consolidada/);
  assert.notEqual(indicatorDoc("roe").formula, indicatorDoc("roe_total").formula);
  assert.equal(indicatorGroupMeta("Crescimento").title, "Crescimento");
  assert.equal(groupColor("Crescimento"), "var(--color-gem-gold)");
});

test("axis and value formatters keep financial values in their declared units", () => {
  for (const [key, kind, number, suffix] of [
    ["net_debt", "money", 1500, /mil/],
    ["eps_basic", "price", 1.5, /1,50/],
    ["pe_basic", "multiple", 4, /×/],
    ["revenue_growth", "signedPct", 0.08, /\+8,0%/],
    ["roe", "pct", 0.08, /8,0%/],
  ]) {
    assert.equal(formatKindOf(specByKey(key)), kind);
    assert.match(valueFormatter(kind)(number), suffix);
    assert.match(axisFormatter(kind)(number), suffix);
    assert.doesNotMatch(axisFormatter(kind)(number), /R\$/);
  }
});

test("comparisons distinguish percentage points, multiples and monetary changes", () => {
  assert.equal(deltaText("pct", 0.26, 0.24), "▲ 2,0 p.p.");
  assert.equal(deltaText("signedPct", -0.01, 0.01), "▼ 2,0 p.p.");
  assert.equal(deltaText("pct", 0.24001, 0.24), null);
  assert.equal(deltaText("multiple", 3, 4), "▼ 1,00×");
  assert.equal(deltaText("multiple", 3.001, 3), null);
  assert.equal(deltaText("money", -3, -4), "▲ 25,0%");
  assert.equal(deltaText("price", 1, 0), null);
  assert.equal(deltaText("price", 4.001, 4), null);
});
