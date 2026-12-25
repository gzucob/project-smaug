import assert from "node:assert/strict";
import { test } from "node:test";
import {
  API_BASE, fetchAnalysisSummaries, fetchDataRevision, fetchDividendHistory,
  fetchPortfolio, fetchPortfolioList, fetchPriceHistory, fetchShareholdingPosition,
  fetchTicker,
} from "../src/lib/api.ts";
import { fetchClientDataRevision } from "../src/lib/data-revision-api.ts";
import { addFavorite, removeFavorite } from "../src/lib/favorites-api.ts";

test("ticker reads preserve the FastAPI decimal and null payload", async (t) => {
  const data = { ticker: "PETR4", indicators: { roe: "0.184", p_l: null } };
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, `${API_BASE}/analysis/PETR4`);
    assert.equal(options.cache, "no-store");
    return Response.json(data);
  });
  assert.deepEqual(await fetchTicker("petr4"), { ok: true, data });
});

test("server reads select the FastAPI resource and keep API errors visible", async (t) => {
  const cases = [
    [fetchPortfolio, "/analysis"],
    [fetchAnalysisSummaries, "/analysis/summary"],
    [fetchDataRevision, "/data/revision"],
    [() => fetchDividendHistory("petr4"), "/dividends/PETR4/history"],
    [() => fetchPriceHistory("petr4"), "/prices/PETR4/history"],
    [() => fetchShareholdingPosition("petr4"), "/shareholders/PETR4/position"],
    [fetchPortfolioList, "/portfolio"],
  ];
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({}));
  for (const [read, path] of cases) {
    assert.deepEqual(await read(), { ok: true, data: {} });
    assert.equal(fetch.mock.calls.at(-1).arguments[0], `${API_BASE}${path}`);
  }
  fetch.mock.mockImplementation(async () => new Response(null, { status: 503 }));
  assert.deepEqual(await fetchPortfolio(), { ok: false, status: 503, message: "A API respondeu 503." });
});

test("revision probes and favorites use same-origin routes", async (t) => {
  const signal = new AbortController().signal;
  const fetch = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, "/api/data-revision");
    assert.equal(options.signal, signal);
    assert.equal(options.cache, "no-store");
    return Response.json({ revision: "abc" });
  });
  assert.deepEqual(await fetchClientDataRevision(signal, false), { revision: "abc" });
  fetch.mock.mockImplementation(async () => new Response(null, { status: 503 }));
  await assert.rejects(fetchClientDataRevision(signal, true), /Revision unavailable/);

  fetch.mock.mockImplementation(async (url, options) => {
    assert.equal(url, "/api/portfolio/PETR4");
    assert.equal(options.cache, "no-store");
    return new Response(null, { status: options.method === "POST" ? 204 : 409 });
  });
  assert.deepEqual(await addFavorite("petr4"), { ok: true, data: null });
  assert.deepEqual(await removeFavorite("petr4"), { ok: false, status: 409, message: "A API respondeu 409." });
  fetch.mock.mockImplementation(async () => { throw new TypeError("offline"); });
  assert.deepEqual(await addFavorite("petr4"), { ok: false, status: 0, message: "Não foi possível favoritar agora." });
});

test("an unavailable API and a missing ticker retain separate states", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => {
    throw new TypeError("connection refused");
  });
  const unavailable = await fetchTicker("PETR4");
  assert.equal(unavailable.ok, false);
  assert.equal(unavailable.status, 0);

  fetch.mock.mockImplementation(async () => new Response(null, { status: 404 }));
  const missing = await fetchTicker("PETR4");
  assert.equal(missing.ok, false);
  assert.equal(missing.status, 404);
});
