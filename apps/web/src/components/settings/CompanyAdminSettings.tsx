/**
 * Settings › Company admin: for the company's owners and admins.
 *
 * - Run overview: how every Workspace is running, and which keep their limits.
 * - Audit: who did what, filtered, and exported as CSV.
 * - Company rules: the models AI work may use and how far a Workspace may run on its own.
 * - Single sign-on (Cloud): the identity provider's details, and what to give it.
 *
 * The server checks each permission; these pages only show what it returns.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { api, ApiError } from "../../lib/api";
import type { AuditLogEntry, AuditLogFilters, CompanyRules } from "../../lib/api";
import { formatDateFull, relativeTime } from "../../lib/format";
import { t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import Button from "../ui/Button";
import Checkbox from "../ui/Checkbox";
import Chip from "../ui/Chip";
import EmptyState from "../ui/EmptyState";
import { ConfigGroup, ConfigPage, ConfigRow } from "../ui/GroupedList";
import Input from "../ui/Input";
import LoadingSpinner from "../ui/LoadingSpinner";
import Select from "../ui/Select";
import Textarea from "../ui/Textarea";
import Toggle from "../ui/Toggle";

function Loading() {
  return <div style={{ padding: 24, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>;
}

function percent(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : `${Math.round(value)}%`;
}

function failMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    const message = (error.detail as { message?: string } | undefined)?.message;
    return message || error.message || fallback;
  }
  return fallback;
}

/* ── Run overview ─────────────────────────────────────────────────── */

export function CompanyRunOverviewSettings() {
  const overview = useQuery({
    queryKey: ["company-run-overview"],
    queryFn: () => api.admin.runOverview(30),
    staleTime: 60_000,
  });
  if (overview.isLoading) return <ConfigPage wide><Loading /></ConfigPage>;
  if (overview.isError || !overview.data) {
    return <ConfigPage wide><EmptyState title={t("page.company_admin.load_failed")} /></ConfigPage>;
  }
  const { total, workspaces } = overview.data;
  return (
    <ConfigPage wide>
      <ConfigGroup note={t("page.company_admin.overview_note")}>
        <ConfigRow
          label={t("page.company_admin.overview_total")}
          note={t("page.company_admin.overview_total_line")
            .replace("{runs}", String(total.runs))
            .replace("{failed}", String(total.failed))
            .replace("{rate}", total.failure_rate === null ? "—" : `${Math.round(total.failure_rate * 100)}%`)
            .replace("{credits}", String(total.credits))}
          meta={total.limits_broken > 0 ? (
            <Chip size="sm" variant="red">
              {t("page.company_admin.limits_broken").replace("{count}", String(total.limits_broken))}
            </Chip>
          ) : undefined}
        />
      </ConfigGroup>
      <ConfigGroup title={t("page.company_admin.overview_workspaces")}>
        {workspaces.length === 0 ? (
          <EmptyState title={t("page.company_admin.overview_empty")} />
        ) : workspaces.map((row) => (
          <ConfigRow
            key={row.workspace_id}
            to={`/workspaces/${row.workspace_id}?tab=develop`}
            label={row.name}
            note={row.runs === 0 ? t("page.company_admin.overview_no_runs") : t("page.company_admin.overview_line")
              .replace("{runs}", String(row.runs))
              .replace("{failed}", String(row.failed))
              .replace("{unattended}", percent(row.unattended_rate))
              .replace("{revision}", percent(row.revision_rate))
              .replace("{credits}", String(row.credits))}
            meta={(
              <span style={{ display: "inline-flex", gap: 6, alignItems: "center" }}>
                {row.limits_broken > 0 && (
                  <Chip size="sm" variant="red">
                    {t("page.company_admin.limits_broken").replace("{count}", String(row.limits_broken))}
                  </Chip>
                )}
                {row.level > 0 && <Chip size="sm">{t(`page.company_admin.level_${row.level}`)}</Chip>}
              </span>
            )}
            chevron
          />
        ))}
      </ConfigGroup>
    </ConfigPage>
  );
}

/* ── Audit ────────────────────────────────────────────────────────── */

const AUDIT_PAGE = 50;

function dayStart(value: string): string | undefined {
  return value ? new Date(`${value}T00:00:00`).toISOString() : undefined;
}

function dayAfter(value: string): string | undefined {
  if (!value) return undefined;
  const next = new Date(`${value}T00:00:00`);
  next.setDate(next.getDate() + 1);
  return next.toISOString();
}

/** Who did it: a person, or the AI (which Agent, and for whom). */
function auditDoer(item: AuditLogEntry): string {
  const person = item.user_name || item.user_email;
  if (item.actor !== "ai") return person || t("page.company_admin.audit_system");
  const ai = item.agent_name
    ? t("page.company_admin.audit_ai_named").replace("{agent}", item.agent_name)
    : t("page.company_admin.audit_ai");
  return person ? t("page.company_admin.audit_ai_for").replace("{ai}", ai).replace("{person}", person) : ai;
}

export function AuditLogSettings() {
  const toast = useToastStore();
  const [action, setAction] = useState("");
  const [person, setPerson] = useState("");
  const [by, setBy] = useState<"" | "ai" | "person">("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [page, setPage] = useState(0);
  const [exporting, setExporting] = useState(false);
  const filters: AuditLogFilters = useMemo(() => ({
    action: action.trim() || undefined, user_id: person || undefined, by: by || undefined,
    since: dayStart(from), until: dayAfter(to),
  }), [action, person, by, from, to]);
  useEffect(() => setPage(0), [filters]);
  const logs = useQuery({
    queryKey: ["company-audit-logs", filters, page],
    queryFn: () => api.admin.auditLogs(filters, AUDIT_PAGE, page * AUDIT_PAGE),
    staleTime: 15_000,
  });
  // The people the current page names, to filter by one of them.
  const people = useMemo(() => {
    const seen = new Map<string, string>();
    for (const item of logs.data?.items ?? []) {
      if (item.user_id && !seen.has(item.user_id)) seen.set(item.user_id, item.user_name || item.user_email || item.user_id);
    }
    return [...seen.entries()];
  }, [logs.data]);

  const exportCsv = async () => {
    setExporting(true);
    try {
      const { blob, truncatedFrom } = await api.admin.exportAuditLogs(filters);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = "audit-log.csv";
      link.click();
      URL.revokeObjectURL(url);
      if (truncatedFrom) toast.info(t("page.company_admin.audit_truncated").replace("{total}", String(truncatedFrom)));
    } catch (error) {
      toast.error(failMessage(error, t("page.company_admin.audit_export_failed")));
    } finally {
      setExporting(false);
    }
  };

  const total = logs.data?.total ?? 0;
  return (
    <ConfigPage
      wide
      action={<Button size="sm" variant="outline" loading={exporting} onClick={() => void exportCsv()}>
        {t("page.company_admin.audit_export")}
      </Button>}
    >
      <ConfigGroup note={t("page.company_admin.audit_note")}>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 170px), 1fr))", gap: 10, padding: 12 }}>
          <Input
            label={t("page.company_admin.audit_action")}
            value={action}
            onChange={(event) => setAction(event.target.value)}
            placeholder="workspace_database.*"
          />
          <div>
            <label className="manor-label">{t("page.company_admin.audit_person")}</label>
            <Select
              value={person}
              onChange={setPerson}
              ariaLabel={t("page.company_admin.audit_person")}
              options={[
                { value: "", label: t("page.company_admin.audit_everyone") },
                ...people.map(([id, name]) => ({ value: id, label: name })),
              ]}
            />
          </div>
          <div>
            <label className="manor-label">{t("page.company_admin.audit_by")}</label>
            <Select
              value={by}
              onChange={(value) => setBy(value as "" | "ai" | "person")}
              ariaLabel={t("page.company_admin.audit_by")}
              options={[
                { value: "", label: t("page.company_admin.audit_by_anyone") },
                { value: "ai", label: t("page.company_admin.audit_by_ai") },
                { value: "person", label: t("page.company_admin.audit_by_people") },
              ]}
            />
          </div>
          <Input label={t("page.company_admin.audit_from")} type="date" value={from} onChange={(event) => setFrom(event.target.value)} />
          <Input label={t("page.company_admin.audit_to")} type="date" value={to} onChange={(event) => setTo(event.target.value)} />
        </div>
      </ConfigGroup>
      <ConfigGroup title={t("page.company_admin.audit_count").replace("{count}", String(total))}>
        {logs.isLoading ? <Loading /> : logs.isError ? (
          <EmptyState title={t("page.company_admin.load_failed")} />
        ) : (logs.data?.items ?? []).length === 0 ? (
          <EmptyState title={t("page.company_admin.audit_empty")} />
        ) : (logs.data?.items ?? []).map((item) => (
          <ConfigRow
            key={item.id}
            label={<span className="mono">{item.action}</span>}
            note={[
              auditDoer(item),
              item.resource_type && `${item.resource_type}${item.resource_id ? ` ${item.resource_id}` : ""}`,
              item.ip_address,
            ].filter(Boolean).join(" · ")}
            meta={<span title={formatDateFull(item.created_at)} style={{ color: "var(--text-muted)" }}>{relativeTime(item.created_at)}</span>}
          />
        ))}
        {total > AUDIT_PAGE && (
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, padding: 12 }}>
            <Button size="sm" variant="outline" disabled={page === 0} onClick={() => setPage((value) => value - 1)}>
              {t("page.company_admin.previous")}
            </Button>
            <Button size="sm" variant="outline" disabled={(page + 1) * AUDIT_PAGE >= total} onClick={() => setPage((value) => value + 1)}>
              {t("page.company_admin.next")}
            </Button>
          </div>
        )}
      </ConfigGroup>
    </ConfigPage>
  );
}

/* ── Company rules ────────────────────────────────────────────────── */

export function CompanyRulesSettings() {
  const queryClient = useQueryClient();
  const toast = useToastStore();
  const rules = useQuery({ queryKey: ["company-rules"], queryFn: () => api.admin.companyRules() });
  const catalog = useQuery({ queryKey: ["model-catalog"], queryFn: () => api.auth.getModelCatalog(), staleTime: 300_000 });
  const [limitModels, setLimitModels] = useState(false);
  const [models, setModels] = useState<string[]>([]);
  const [level, setLevel] = useState("");
  useEffect(() => {
    if (!rules.data) return;
    setLimitModels(rules.data.rules.allowed_models !== null);
    setModels(rules.data.rules.allowed_models ?? []);
    setLevel(rules.data.rules.max_workspace_level === null ? "" : String(rules.data.rules.max_workspace_level));
  }, [rules.data]);
  const textModels = useMemo(() => {
    const seen = new Map<string, string>();
    for (const role of ["primary", "worker"]) {
      for (const model of (catalog.data?.catalog ?? {})[role] ?? []) {
        const id = String(model?.id || "").trim();
        if (id && !seen.has(id)) seen.set(id, model?.name || id);
      }
    }
    for (const id of models) if (!seen.has(id)) seen.set(id, id);
    return [...seen.entries()];
  }, [catalog.data, models]);
  const save = useMutation({
    mutationFn: () => api.admin.updateCompanyRules({
      allowed_models: limitModels ? models : null,
      max_workspace_level: level === "" ? null : Number(level),
    }),
    onSuccess: (next: CompanyRules) => {
      queryClient.setQueryData(["company-rules"], next);
      toast.success(t("page.company_admin.rules_saved"));
    },
    onError: (error) => toast.error(failMessage(error, t("page.company_admin.rules_save_failed"))),
  });

  if (rules.isLoading) return <ConfigPage wide><Loading /></ConfigPage>;
  if (rules.isError || !rules.data) {
    return <ConfigPage wide><EmptyState title={t("page.company_admin.load_failed")} /></ConfigPage>;
  }
  const levels = rules.data.levels;
  return (
    <ConfigPage
      wide
      action={<Button size="sm" loading={save.isPending} disabled={limitModels && models.length === 0} onClick={() => save.mutate()}>
        {t("action.save")}
      </Button>}
    >
      <ConfigGroup title={t("page.company_admin.rules_models")} note={t("page.company_admin.rules_models_note")}>
        <ConfigRow
          label={t("page.company_admin.rules_limit_models")}
          control={<Toggle checked={limitModels} onChange={() => setLimitModels((value) => !value)} aria-label={t("page.company_admin.rules_limit_models")} />}
        />
        {limitModels && (catalog.isLoading ? <Loading /> : (
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 240px), 1fr))", gap: 6, padding: 12 }}>
            {textModels.map(([id, name]) => (
              <Checkbox
                key={id}
                size="sm"
                checked={models.includes(id)}
                onChange={(checked) => setModels((current) => checked ? [...current, id] : current.filter((value) => value !== id))}
                label={<span style={{ fontSize: 13 }}>{name}</span>}
              />
            ))}
          </div>
        ))}
        {rules.data.models_outside.length > 0 && (
          <div style={{ padding: "0 12px 12px", fontSize: 12, color: "var(--chip-danger-fg)" }}>
            {t("page.company_admin.rules_models_outside").replace("{models}", rules.data.models_outside.join(", "))}
          </div>
        )}
      </ConfigGroup>
      <ConfigGroup title={t("page.company_admin.rules_level")} note={t("page.company_admin.rules_level_note")}>
        <div style={{ padding: 12 }}>
          <Select
            value={level}
            onChange={setLevel}
            ariaLabel={t("page.company_admin.rules_level")}
            options={[
              { value: "", label: t("page.company_admin.rules_level_any") },
              ...Object.keys(levels).map((key) => ({ value: key, label: t(`page.company_admin.level_choice_${key}`) })),
            ]}
          />
        </div>
        {rules.data.workspaces_above_level.length > 0 && (
          <div style={{ padding: "0 12px 12px", fontSize: 12, color: "var(--text-muted)" }}>
            {t("page.company_admin.rules_above_level").replace("{count}", String(rules.data.workspaces_above_level.length))}
          </div>
        )}
      </ConfigGroup>
      <ConfigGroup note={t("page.company_admin.rules_approvals_note")}>{null}</ConfigGroup>
    </ConfigPage>
  );
}

