import assert from "node:assert/strict";
import { test } from "node:test";
import { listingSegmentLabel } from "../src/lib/governance.ts";
import { reasonCopy } from "../src/lib/null-reasons.ts";
import { gemKey, sectorColor, sectorMeta } from "../src/lib/sectors.ts";

test("classification accents follow both the full B3 taxonomy and CVM fallback", () => {
  const cases = [
    [{ setor: "Financeiro", subsetor: "Seguros" }, "insurer"],
    [{ setor: "Financeiro", subsetor: "Bancos" }, "bank"],
    [{ setor: "Água e Saneamento" }, "utility"],
    [{ setor: "Petróleo, Gás e Biocombustíveis" }, "commodity"],
    [{ setor: "Consumo Cíclico", subsetor: "Comércio" }, "industry"],
  ];
  for (const [classification, expected] of cases) {
    assert.equal(gemKey(classification), expected);
    assert.equal(sectorColor(expected), `var(${sectorMeta(expected).colorVar})`);
  }
  assert.equal(sectorColor("unknown"), "var(--color-ink-400)");
});

test("missing governance and unclassified nulls keep their own wording", () => {
  assert.equal(listingSegmentLabel("novo_mercado"), "Novo Mercado");
  assert.equal(listingSegmentLabel("unrecognized"), "Não identificado");
  assert.equal(listingSegmentLabel(null), "Não identificado");
  assert.equal(reasonCopy(undefined).short, "n/d");
  assert.equal(reasonCopy("missing_price").intentional, false);
  assert.equal(reasonCopy("not_yet_listed").intentional, true);
});
