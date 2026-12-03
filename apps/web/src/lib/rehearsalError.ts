/**
 * A change refused because its rehearsal failed (``rehearsal_failed``): an
 * upgrade tried on a copy of the Workspace's data, or a Blueprint install
 * whose service was tried on an empty database first.
 */
import { ApiError } from "./api";
import { t } from "./i18n";

type RehearsalStep = { name: string; ok: boolean; detail?: string };

/** The step that failed, when ``error`` is a refused rehearsal; otherwise null. */
export function failedRehearsalStep(error: unknown): { step: string; detail: string } | null {
  if (!(error instanceof ApiError) || error.detail?.code !== "rehearsal_failed") return null;
  const rehearsal = error.detail.rehearsal as { steps?: RehearsalStep[] } | undefined;
  const failed = rehearsal?.steps?.find((step) => !step.ok);
  return { step: failed?.name ?? "", detail: failed?.detail ?? "" };
}

/** What to tell the person when a Blueprint install was refused by its rehearsal; null for any other error. */
export function installRehearsalText(error: unknown): string | null {
  const failed = failedRehearsalStep(error);
  return failed ? t("page.blueprints.install_rehearsal_failed", failed) : null;
}
