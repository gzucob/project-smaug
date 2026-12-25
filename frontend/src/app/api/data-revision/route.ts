import { NextResponse } from "next/server";
import { fetchDataRevision, fetchRefreshStatus } from "@/lib/api";

/** Only the home probe needs operational status. Keep both reads independent. */
export async function GET(request: Request) {
  const [result, status] = await Promise.all([
    fetchDataRevision(),
    request.headers.get("X-Smaug-Progress") === "1" ? fetchRefreshStatus() : null,
  ]);
  return NextResponse.json({
    revision: result.ok ? result.data.revision : null,
    ...(status && { progress: status.ok ? status.data : null }),
  }, {
    status: result.ok || status?.ok ? 200 : 503,
    headers: { "Cache-Control": "no-store" },
  });
}
