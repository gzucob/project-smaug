import type { RefreshStatus } from "@/lib/types";

export async function fetchClientDataRevision(
  signal: AbortSignal,
  includeProgress: boolean,
): Promise<{ revision: string | null; progress?: RefreshStatus | null }> {
  const response = await fetch("/api/data-revision", {
    cache: "no-store",
    headers: includeProgress ? { "X-Smaug-Progress": "1" } : {},
    signal,
  });
  if (!response.ok) throw new Error("Revision unavailable");
  return response.json();
}
