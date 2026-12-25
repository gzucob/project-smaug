"use client";

import { RefreshSummary } from "@/components/RefreshSummary";
import type { RefreshStatus } from "@/lib/types";
import { useState, useEffect, useTransition } from "react";
import { usePathname, useRouter } from "next/navigation";
import { fetchClientDataRevision } from "@/lib/data-revision-api";

/** Progress updates are independent of committed data revisions. */
export function BackgroundRefresh({
  initialRevision,
  showProgress = false,
}: {
  showProgress?: boolean;
  initialRevision: string | null;
}) {
  const [status, setStatus] = useState<RefreshStatus | null>(null);
  const [offline, setOffline] = useState(false);
  const router = useRouter();
  const pathname = usePathname();
  const [isPending, startTransition] = useTransition();

  useEffect(() => {
    let disposed = false;
    let inFlight = false;
    let nextCheck = 0;
    let deferred: number | undefined;
    let controller: AbortController | undefined;
    const canRefresh = () =>
      document.visibilityState === "visible" &&
      !document.querySelector('[role="dialog"], [role="listbox"], [aria-busy="true"]') &&
      !document.activeElement?.matches(
        'input, textarea, [contenteditable="true"]',
      );

    const refreshWhenIdle = () => {
      if (disposed) return;
      if (!canRefresh()) {
        deferred = window.setTimeout(refreshWhenIdle, 1000);
        return;
      }
      startTransition(() => router.refresh());
    };

    const check = async () => {
      if (
        disposed ||
        inFlight ||
        isPending ||
        document.visibilityState !== "visible" ||
        Date.now() < nextCheck
      )
        return;
      inFlight = true;
      nextCheck = Date.now() + (showProgress ? 5000 : 15000);
      controller = new AbortController();
      const timeout = window.setTimeout(() => controller?.abort(), 3000);
      try {
        const { revision, progress } = await fetchClientDataRevision(controller.signal, showProgress);
        if (disposed) return;
        if (showProgress) {
          setOffline(!progress);
          if (progress) {
            setStatus(progress);
            const delay = progress.state === "failed" ? 15000
              : progress.state === "running" || (progress.enabled && progress.state === "idle")
                ? 5000 : 60000;
            nextCheck = Date.now() + delay;
          }
        }
        if (!revision || deferred !== undefined) return;
        if (revision !== initialRevision) refreshWhenIdle();
      } catch {
        if (!disposed && showProgress) setOffline(true);
      } finally {
        window.clearTimeout(timeout);
        inFlight = false;
      }
    };
    const timer = window.setInterval(check, showProgress ? 1000 : 60000);
    const onVisibility = () => {
      nextCheck = 0;
      void check();
    };
    document.addEventListener("visibilitychange", onVisibility);
    // A cached route may predate a committed change; verify it on navigation.
    void check();
    return () => {
      disposed = true;
      controller?.abort();
      window.clearInterval(timer);
      window.clearTimeout(deferred);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [router, pathname, initialRevision, isPending, showProgress]);

  return showProgress && status ? <RefreshSummary status={status} offline={offline} /> : null;
}
