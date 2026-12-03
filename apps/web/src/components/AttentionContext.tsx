import type { AttentionDisplayContext } from "../lib/api";
import { getPreferredTimeZone } from "../lib/format";
import { getLocale, t } from "../lib/i18n";

type AttentionContextSource = {
  display_context?: AttentionDisplayContext | null;
  attention_context?: Partial<AttentionDisplayContext> | null;
};

const DATE_LOCALES = {
  en: "en-US",
  zh: "zh-CN",
  es: "es-ES",
  fr: "fr-FR",
  de: "de-DE",
} as const;

export type AttentionPresentation = {
  subject: string;
  action: string;
  time: string;
  timeSource: "request" | "run_start";
};

function text(value: unknown): string {
  return typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
}

function validTime(value: unknown): string {
  const candidate = text(value);
  return candidate && Number.isFinite(new Date(candidate).getTime()) ? candidate : "";
}

function readContext(source: AttentionContextSource): Partial<AttentionDisplayContext> | null {
  const context = source.display_context || source.attention_context;
  return context && typeof context === "object" ? context : null;
}

export function hasAttentionContext(source: AttentionContextSource): boolean {
  return Boolean(readContext(source)?.subject_title || readContext(source)?.action_label);
}

export function attentionPresentation(source: AttentionContextSource, fallback: {
  subject: string;
  action: string;
  createdAt?: string | null;
}): AttentionPresentation {
  const context = readContext(source);
  const title = text(context?.subject_title) || text(fallback.subject);
  const subtitle = text(context?.subject_subtitle);
  const requestedAt = validTime(context?.requested_at) || validTime(fallback.createdAt);
  return {
    subject: subtitle && title ? `${title} · ${subtitle}` : title,
    action: text(context?.action_label) || text(fallback.action),
    time: requestedAt,
    timeSource: context?.time_source === "run_start" ? "run_start" : "request",
  };
}

export function formatAttentionTime(value: string, includeSeconds = false): string {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "";
  const locale = DATE_LOCALES[getLocale()] || "en-US";
  const nowYear = new Intl.DateTimeFormat(locale, { timeZone: getPreferredTimeZone(), year: "numeric" }).format(new Date());
  const year = new Intl.DateTimeFormat(locale, { timeZone: getPreferredTimeZone(), year: "numeric" }).format(date);
  return new Intl.DateTimeFormat(locale, {
    timeZone: getPreferredTimeZone(),
    ...(year === nowYear ? {} : { year: "numeric" }),
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    ...(includeSeconds ? { second: "2-digit" } : {}),
  }).format(date);
}

/** The invariant two-line identity used by attention lists and cards. */
export default function AttentionContext({ presentation, className, showSeconds = false }: {
  presentation: AttentionPresentation;
  className?: string;
  showSeconds?: boolean;
}) {
  const timestamp = formatAttentionTime(presentation.time, showSeconds);
  const timeLabel = presentation.timeSource === "run_start"
    ? t("component.workspace_app_view.attention_started", { time: timestamp })
    : t("component.workspace_app_view.attention_requested", { time: timestamp });
  const timePrefix = presentation.timeSource === "run_start"
    ? t("component.workspace_app_view.attention_started_prefix")
    : t("component.workspace_app_view.attention_requested_prefix");
  const classes = ["workspace-attention-context", className].filter(Boolean).join(" ");
  return <span className={classes} data-attention-time-source={presentation.timeSource}>
    <strong title={presentation.subject}>{presentation.subject}</strong>
    <small>
      <span className="workspace-attention-context__action" title={presentation.action}>{presentation.action}</span>
      {timestamp && <><span aria-hidden="true"> · </span><time dateTime={presentation.time} aria-label={timeLabel}><span className="workspace-attention-context__time-prefix" aria-hidden="true">{timePrefix}</span>{timestamp}</time></>}
    </small>
  </span>;
}
