import { getLocale, t } from "./i18n";

/** A five-field cron schedule in words ("Every day at 5:00 PM"); the expression itself when it has another shape. */
export function describeCron(cron: string): string {
  const p = cron.split(" ");
  if (p.length !== 5) return cron;
  const [min, hr, dom, , dow] = p;
  const minute = min.padStart(2, "0");
  if (hr === "*") return t("ui.schedule_hourly", { minute });
  const time = getLocale() === "en"
    ? `${Number(hr) % 12 || 12}:${minute} ${Number(hr) >= 12 ? "PM" : "AM"}`
    : `${hr.padStart(2, "0")}:${minute}`;
  if (dow !== "*") {
    const dayMap: Record<string, string> = {
      "0": t("page.scheduled_jobs.sun"), "1": t("page.scheduled_jobs.mon"), "2": t("page.scheduled_jobs.tue"),
      "3": t("page.scheduled_jobs.wed"), "4": t("page.scheduled_jobs.thu"), "5": t("page.scheduled_jobs.fri"),
      "6": t("page.scheduled_jobs.sat"), "1-5": t("ui.schedule_weekdays"),
    };
    return t("ui.schedule_weekly", { days: dow.split(",").map((d) => dayMap[d] || d).join(", "), time });
  }
  if (dom !== "*") return t("ui.schedule_monthly", { day: dom, time });
  return t("ui.schedule_daily", { time });
}
