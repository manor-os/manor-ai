/** A failed background read must never run faster than its healthy cadence. */
export function displayReadInterval(
  state: { status?: string; error?: unknown },
  normalInterval: number | false,
): number | false {
  if (state.status !== "error") return normalInterval;
  const error = state.error as { status?: number; retryAfterMs?: number } | null;
  const status = error?.status;
  if (typeof status === "number" && status >= 400 && status < 500 && status !== 408 && status !== 429) {
    return false;
  }
  const retryAfter = error?.retryAfterMs;
  return Math.max(
    normalInterval || 0,
    30_000,
    typeof retryAfter === "number" && Number.isFinite(retryAfter) ? retryAfter : 0,
  );
}

/** A read refused only because the API's database admission was momentarily full.
 * Gateway errors (502/504) and other 503s are not: a slow or broken route asked
 * again only holds the page longer before it can show the failure. */
export function isBusyReadError(error: unknown): boolean {
  const failure = error as { status?: number; code?: string } | null;
  return failure?.status === 503 && failure.code === "database_busy";
}

const BUSY_READ_RETRIES = 3;

/** Query `retry` for a safe read: a busy server is asked again a few times, nothing else is. */
export function busyReadRetry(failureCount: number, error: unknown): boolean {
  return failureCount < BUSY_READ_RETRIES && isBusyReadError(error);
}

/** Query `retryDelay` for {@link busyReadRetry}: never sooner than Retry-After, spread so a page's reads do not return together. */
export function busyReadRetryDelay(attempt: number, error: unknown, random: () => number = Math.random): number {
  const retryAfter = (error as { retryAfterMs?: number } | null)?.retryAfterMs;
  const base = typeof retryAfter === "number" && Number.isFinite(retryAfter) && retryAfter > 0
    ? retryAfter
    : Math.min(1_000 * 2 ** Math.max(0, attempt), 8_000);
  return Math.round(base + random() * Math.min(1_000, base / 2));
}

/** Keep full pagination consistent while bounding average background request volume. */
export function pagedReadInterval(pageCount: number | undefined, baseMs = 60_000): number {
  return Math.min(300_000, Math.max(1, pageCount || 1) * baseMs);
}

export function setupReadInterval(data?: { ready?: boolean; automatic_setup_state?: string | null }): number | false {
  if (data?.ready) return false;
  return ["pending", "running", "retrying"].includes(data?.automatic_setup_state || "")
    ? 5_000 : 60_000;
}
