/**
 * One row per thing a person follows, not one per event about it. A Task that
 * is created, retried twice, fails and is delivered is one row showing where it
 * is now; a decision still waiting on you is one reminder, not one per day.
 */
export type ThreadedNotification = {
  id: string;
  type?: string;
  title?: string;
  read_at?: string | null;
  created_at?: string | null;
  metadata?: Record<string, unknown> | null;
};

export type NotificationThread<T extends ThreadedNotification> = {
  key: string;
  /** The newest notification: the row shows it. */
  latest: T;
  /** Every notification folded into this row, newest first. */
  items: T[];
  unreadIds: string[];
};

function ids(value: unknown): string {
  return Array.isArray(value) ? value.map(String).sort().join(",") : "";
}

export function notificationThreadKey(notification: ThreadedNotification): string | null {
  const meta = notification.metadata || {};
  const type = notification.type || "";
  if (type === "task_hitl_reminder") {
    // Reminders name what waits as attention items, or as the requests themselves before those existed.
    const items = ids(meta.attention_item_ids) || ids(meta.hitl_request_ids);
    return items ? `waiting:${items}` : null;
  }
  if (type.startsWith("task_") && typeof meta.task_id === "string" && meta.task_id) return `task:${meta.task_id}`;
  if (type === "blueprint_update_available" && typeof meta.blueprint_id === "string" && meta.blueprint_id) {
    return `blueprint:${meta.blueprint_id}:${ids(meta.workspace_ids)}`;
  }
  return null;
}

function createdAt(notification: ThreadedNotification): number {
  return Date.parse(notification.created_at || "") || 0;
}

/** Folds notifications about the same thing into one thread, newest thread first. */
export function threadNotifications<T extends ThreadedNotification>(notifications: readonly T[]): NotificationThread<T>[] {
  const threads = new Map<string, NotificationThread<T>>();
  const ordered = [...notifications].sort((a, b) => createdAt(b) - createdAt(a));
  for (const notification of ordered) {
    const key = notificationThreadKey(notification) || `notification:${notification.id}`;
    let thread = threads.get(key);
    if (!thread) {
      thread = { key, latest: notification, items: [], unreadIds: [] };
      threads.set(key, thread);
    }
    thread.items.push(notification);
    if (!notification.read_at) thread.unreadIds.push(notification.id);
  }
  return [...threads.values()];
}
