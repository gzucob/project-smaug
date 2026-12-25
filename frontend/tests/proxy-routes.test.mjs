import assert from "node:assert/strict";
import { test } from "node:test";
import { API_BASE } from "../src/lib/api.ts";
import { frontendHooks } from "./load-frontend.mjs";

const { GET } = await import("../src/app/api/data-revision/route.ts");
const { POST, DELETE } = await import("../src/app/api/portfolio/%5Bticker%5D/route.ts");
frontendHooks.deregister();

test("revision proxy preserves the token and reports an unavailable backend", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, `${API_BASE}/data/revision`);
    assert.equal(options.cache, "no-store");
    return Response.json({ revision: "42" });
  });
  const request = new Request("http://localhost/api/data-revision");
  const ready = await GET(request);
  assert.equal(ready.status, 200);
  assert.equal(ready.headers.get("cache-control"), "no-store");
  assert.deepEqual(await ready.json(), { revision: "42" });

  fetch.mock.mockImplementation(async () => new Response(null, { status: 500 }));
  const unavailable = await GET(request);
  assert.equal(unavailable.status, 503);
  assert.deepEqual(await unavailable.json(), { revision: null });
});

test("the favorites proxy forwards the operation, JSON errors and empty deletes", async (t) => {
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, `${API_BASE}/portfolio/PETR4`);
    assert.equal(options.cache, "no-store");
    return options.method === "DELETE"
      ? new Response(null, { status: 204 })
      : Response.json({ detail: "conflict" }, { status: 409 });
  });
  const request = new Request("http://localhost/api/portfolio/petr4");
  const context = { params: Promise.resolve({ ticker: "petr4" }) };
  const added = await POST(request, context);
  assert.equal(added.status, 409);
  assert.deepEqual(await added.json(), { detail: "conflict" });
  const removed = await DELETE(request, context);
  assert.equal(removed.status, 204);
  assert.equal(await removed.text(), "");
});

test("home progress can fail without hiding the revision", async (t) => {
  const request = new Request("http://localhost/api/data-revision", {
    headers: { "X-Smaug-Progress": "1" },
  });
  let available = true;
  t.mock.method(globalThis, "fetch", async (url) => {
    if (url === `${API_BASE}/data/revision`) return Response.json({ revision: "42" });
    assert.equal(url, `${API_BASE}/prices/refresh-status`);
    return available ? Response.json({ state: "running" }) : new Response(null, { status: 503 });
  });
  assert.deepEqual(await (await GET(request)).json(), { revision: "42", progress: { state: "running" } });
  available = false;
  assert.deepEqual(await (await GET(request)).json(), { revision: "42", progress: null });
});
