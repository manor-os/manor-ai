/**
 * Developer view: a per-person display preference stored in user preferences.
 * It decides what a person is shown; it grants nothing.
 */
export const DEVELOPER_VIEW_PREFERENCE = "developer_view";

export function developerViewOn(preferences: Record<string, unknown> | null | undefined): boolean {
  return preferences?.[DEVELOPER_VIEW_PREFERENCE] === true;
}

/** The Workspace "Develop" section is for managers of that Workspace who turned the view on. */
export function showsWorkspaceDevelop(developerView: boolean, canManageWorkspace: boolean): boolean {
  return developerView && canManageWorkspace;
}

/** The public developer documentation, in the reader's language. */
export function developerDocsUrl(locale: string): string {
  const prefix = locale === "zh" ? "zh-Hans/" : "";
  return `https://manor-os.github.io/docs/manor-ai/${prefix}integrations/coding-agents`;
}

/** Seconds between two timestamps, or null while the work has not finished. */
export function runSeconds(startedAt?: string | null, completedAt?: string | null): number | null {
  if (!startedAt || !completedAt) return null;
  const ms = new Date(completedAt).getTime() - new Date(startedAt).getTime();
  return Number.isFinite(ms) && ms >= 0 ? Math.round(ms / 100) / 10 : null;
}
