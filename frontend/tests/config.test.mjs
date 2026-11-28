import assert from "node:assert/strict";
import { test } from "node:test";
import nextConfig from "../next.config.ts";
import postcssConfig from "../postcss.config.mjs";

test("the installed frontend builds a standalone server with Tailwind CSS", () => {
  assert.equal(nextConfig.output, "standalone");
  assert.equal(nextConfig.distDir, process.env.SMAUG_FRONTEND_MODE === "local" ? ".next-local" : ".next");
  assert.ok(Object.hasOwn(postcssConfig.plugins, "@tailwindcss/postcss"));
});
