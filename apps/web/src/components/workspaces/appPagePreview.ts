import type { SyntheticEvent } from "react";
import type { WorkspaceAppView as WorkspaceAppViewData, WorkspaceDraftPageChange } from "../../lib/api";
import { t } from "../../lib/i18n";

// What a person can try on a page shown only to look at: moving between its views and records.
// Everything else (starting a Flow, opening a run, a link, a record's drawer) waits for the real page.
const BROWSABLE = [
  '[role="tab"]', ".workspace-app-data__pack", ".workspace-app-data__opened button",
  ".workspace-app-data__context-controls select",
].join(", ");

export function onlyBrowsing(event: SyntheticEvent) {
  const target = event.target instanceof Element ? event.target : null;
  if (target?.closest(BROWSABLE)) return;
  event.preventDefault();
  event.stopPropagation();
}

export function nothingStarts(event: SyntheticEvent) {
  event.preventDefault();
  event.stopPropagation();
}

export function changeLine(change: WorkspaceDraftPageChange): string {
  const what = t(`page.workspace_draft_chat.page.what.${change.what}`);
  const how = t(`page.workspace_draft_chat.page.change.${change.change}`);
  return change.title ? `${what} “${change.title}”: ${how}` : `${what}: ${how}`;
}

/** Where a change shows on the page: the key ``WorkspaceAppView`` marks, or null for one all over it (its colours). */
export function changeSpot(change: WorkspaceDraftPageChange): string | null {
  if (change.what !== "page") return `${change.what}:${change.key}`;
  return ["title", "eyebrow", "description", "hero"].includes(change.key) ? "page" : null;
}

/** The marks one side shows: before marks what goes or moves, after marks what comes or moves. */
export function changeMarks(changes: WorkspaceDraftPageChange[], side: "before" | "after"): Record<string, number> {
  const marks: Record<string, number> = {};
  changes.forEach((change, index) => {
    const spot = changeSpot(change);
    const shows = side === "before" ? change.change !== "added" : change.change !== "removed";
    if (spot && shows && !(spot in marks)) marks[spot] = index + 1;
  });
  return marks;
}

/** A change's name as the page shows it: the part of the page for its words and look (a new
 *  description is a paragraph, not a name), else the part's own title or the one the page gives it. */
export function changeName(change: WorkspaceDraftPageChange, views: Array<WorkspaceAppViewData | undefined>): string {
  if (change.what === "page") return t(`component.workspace_app_page_change.part.${change.key}`);
  // Named as the pages beside it show the part, in the viewer's language; the server's name is as written.
  for (const view of views) {
    const title = change.what === "action" ? view?.actions?.find((action) => action.key === change.key)?.title
      : change.what === "section" ? view?.sections?.find((section) => section.id === change.key)?.title
        : (view?.components ?? view?.config?.components ?? []).find((component) => component.key === change.key)?.title;
    if (title) return title;
  }
  return change.title || t(`page.workspace_draft_chat.page.what.${change.what}`);
}
