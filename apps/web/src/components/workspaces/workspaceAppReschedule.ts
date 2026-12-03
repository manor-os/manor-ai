import type { WorkflowProjectBusyInterval, WorkspaceAppDataItem } from "../../lib/api";

export type RescheduleBusyInterval = WorkflowProjectBusyInterval;

const millis = (value?: string | null) => (value ? Date.parse(value) : Number.NaN);

/** Where another post is held: from its time to its publication deadline, or just its time when no deadline is known. */
function heldSpan(busy: RescheduleBusyInterval): [number, number] | null {
  const start = millis(busy.due_at);
  if (!Number.isFinite(start)) return null;
  const end = millis(busy.publication_deadline_at);
  return [start, Number.isFinite(end) && end > start ? end : start + 1];
}

/** The other post a move to this time would overlap, or null when the time is free. The moved post holds the same
 *  length it holds now (its time to its deadline), so a move that runs into the next post is blocked too. */
export function rescheduleConflict(
  item: Pick<WorkspaceAppDataItem, "id" | "calendar_at" | "publication_deadline_at">,
  dueAt: string,
  busy: RescheduleBusyInterval[],
): RescheduleBusyInterval | null {
  const start = Date.parse(dueAt);
  if (!Number.isFinite(start)) return null;
  const length = millis(item.publication_deadline_at) - millis(item.calendar_at);
  const end = start + (Number.isFinite(length) && length > 0 ? length : 1);
  return busy.find((other) => {
    if (other.project_id === item.id) return false;
    const span = heldSpan(other);
    return span !== null && start < span[1] && span[0] < end;
  }) ?? null;
}

/** The nearest free time the server names after an overlap or too-short preparation (``vars.suggested_due_at``). */
export function rescheduleSuggestedDue(error: { code?: string; vars?: Record<string, string | number> }): string | null {
  if (error.code !== "overlaps_other_occurrence" && error.code !== "preparation_too_short") return null;
  const suggested = error.vars?.suggested_due_at;
  return typeof suggested === "string" && Number.isFinite(Date.parse(suggested)) ? suggested : null;
}

/** A scheduled item's times as the server holds them. The preparation start and the deadline follow the due time. */
export type RescheduleSchedule = {
  due_at: string;
  prepare_at?: string | null;
  publication_deadline_at?: string | null;
};

/** The server's answer to a reschedule: the item's new schedule and the revision to send next time. */
export type RescheduleResult = RescheduleSchedule & { project_id: string; revision: number };

export type RescheduleSender = (
  projectId: string,
  body: { expected_revision: number; due_at: string },
) => Promise<RescheduleResult>;

/** A calendar item offers a reschedule only when the App turns it on and the item carries its revision and due time. */
export function itemReschedulable(item: Pick<WorkspaceAppDataItem, "calendar_at" | "revision">, enabled: boolean | undefined): boolean {
  return enabled === true && typeof item.calendar_at === "string" && item.calendar_at !== "" && typeof item.revision === "number";
}

const RESCHEDULE_ERROR_KEYS = new Map<string, string>([
  ["stale_revision", "component.workspace_app_view.reschedule_error_stale_revision"],
  ["outside_campaign", "component.workspace_app_view.reschedule_error_outside_campaign"],
  ["preparation_too_short", "component.workspace_app_view.reschedule_error_preparation_too_short"],
  ["not_reschedulable_at_stage", "component.workspace_app_view.reschedule_error_not_reschedulable_at_stage"],
  ["overlaps_other_occurrence", "component.workspace_app_view.reschedule_error_overlaps_other_occurrence"],
  ["series_order_conflict", "component.workspace_app_view.reschedule_error_series_order_conflict"],
  ["reschedule_disabled", "component.workspace_app_view.reschedule_error_disabled"],
]);
const RESCHEDULE_ERROR_FAILED_KEY = "component.workspace_app_view.reschedule_error_failed";

/** The plain-language message key for a server reschedule error code. An unknown code gets the generic message. */
export function rescheduleErrorKey(code: string | null | undefined): string {
  return (code && RESCHEDULE_ERROR_KEYS.get(code)) || RESCHEDULE_ERROR_FAILED_KEY;
}

/** A move the server rejected (422) names its own reason, which the dialog shows as written. Null for any other failure. */
export function rescheduleServerMessage(error: { status?: number; detail?: Record<string, unknown> }): string | null {
  const message = error.status === 422 && typeof error.detail?.message === "string" ? error.detail.message.trim() : "";
  return message || null;
}

/** Sends one move with the item's current revision. Resolves with the server's schedule, never the local preview;
 *  a rejected move rejects with the server's error, so the dialog stays open with its message. */
export async function saveReschedule(send: RescheduleSender, item: Pick<WorkspaceAppDataItem, "id" | "revision">, dueAt: string): Promise<RescheduleResult> {
  if (typeof item.revision !== "number") throw new Error("A reschedule needs the item's revision.");
  return send(item.id, { expected_revision: item.revision, due_at: dueAt });
}

/** The new preparation start and deadline, estimated by keeping the current offsets from the due time.
 *  A hint for the dialog only; the server's answer replaces it. */
export function previewReschedule(current: RescheduleSchedule, dueAt: string): { prepare_at: string | null; publication_deadline_at: string | null } {
  const due = Date.parse(current.due_at);
  const next = Date.parse(dueAt);
  const shift = (value?: string | null) => {
    const at = value ? Date.parse(value) : Number.NaN;
    return Number.isFinite(at) && Number.isFinite(due) && Number.isFinite(next) ? new Date(next + (at - due)).toISOString() : null;
  };
  return { prepare_at: shift(current.prepare_at), publication_deadline_at: shift(current.publication_deadline_at) };
}

type ZonedParts = { year: number; month: number; day: number; hour: number; minute: number; second: number };

function zonedParts(instant: number, timeZone: string): ZonedParts {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone, year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric", hourCycle: "h23",
  }).formatToParts(new Date(instant));
  const value = (type: Intl.DateTimeFormatPartTypes) => Number(parts.find((part) => part.type === type)?.value);
  return { year: value("year"), month: value("month"), day: value("day"), hour: value("hour"), minute: value("minute"), second: value("second") };
}

/** The zone's offset from UTC at an instant, in milliseconds. */
function zoneOffsetMs(instant: number, timeZone: string): number {
  const p = zonedParts(instant, timeZone);
  const wallAsUtc = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second);
  return wallAsUtc - Math.floor(instant / 1000) * 1000;
}

const WALL_TIME_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/;

/** A `YYYY-MM-DDTHH:mm` input reading in a zone, as an ISO-8601 instant that carries its offset. Null when it is not a real time. */
export function zonedWallTimeToIso(value: string, timeZone: string): string | null {
  const match = value.match(WALL_TIME_RE);
  if (!match) return null;
  const [year, month, day, hour, minute] = match.slice(1).map(Number);
  const wall = Date.UTC(year, month - 1, day, hour, minute);
  const check = new Date(wall);
  if (hour > 23 || minute > 59 || check.getUTCFullYear() !== year || check.getUTCMonth() !== month - 1 || check.getUTCDate() !== day) return null;
  // Two passes settle the offset on either side of a DST change.
  const instant = wall - zoneOffsetMs(wall - zoneOffsetMs(wall, timeZone), timeZone);
  const offsetMinutes = zoneOffsetMs(instant, timeZone) / 60000;
  const sign = offsetMinutes < 0 ? "-" : "+";
  const absolute = Math.abs(offsetMinutes);
  const pad = (number: number) => String(number).padStart(2, "0");
  return `${value}:00${sign}${pad(Math.floor(absolute / 60))}:${pad(absolute % 60)}`;
}

/** An instant as the `YYYY-MM-DDTHH:mm` reading a datetime input shows in a zone. */
export function zonedInputValue(iso: string, timeZone: string): string {
  const p = zonedParts(Date.parse(iso), timeZone);
  const pad = (number: number) => String(number).padStart(2, "0");
  return `${p.year}-${pad(p.month)}-${pad(p.day)}T${pad(p.hour)}:${pad(p.minute)}`;
}

/** An instant as a readable date and time in a zone and locale. */
export function scheduleTimeText(iso: string, locale: string, timeZone: string): string {
  return new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short", timeZone }).format(new Date(iso));
}
