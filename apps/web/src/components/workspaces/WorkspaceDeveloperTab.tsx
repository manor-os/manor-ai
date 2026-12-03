/**
 * Workspace configuration → Develop.
 *
 * Shown only to managers of the Workspace who turned the developer view on.
 * It gathers what a developer checks first: what ran lately and whether the
 * automations are holding up.
 */
import { useQuery } from "@tanstack/react-query";

import { api } from "../../lib/api";
import type { FlowQualityNumbers } from "../../lib/api";
import { runSeconds } from "../../lib/developerView";
import { relativeTime } from "../../lib/format";
import { t } from "../../lib/i18n";
import { workflowRunPath } from "../../lib/workflowRoutes";
import EmptyState from "../ui/EmptyState";
import { ConfigGroup, ConfigPage, ConfigRow } from "../ui/GroupedList";
import LoadingSpinner from "../ui/LoadingSpinner";
import Chip from "../ui/Chip";
import StatusPill from "../ui/StatusPill";

const RECENT_RUNS = 15;

function percent(value: number | null): string {
  return value === null ? "—" : `${Math.round(value)}%`;
}

function credits(value: number | null): string {
  return value === null ? "—" : String(Math.round(value * 10) / 10);
}

/** One line of a Flow's (or the Workspace's) numbers, read as a sentence. */
function qualityLine(numbers: FlowQualityNumbers): string {
  return t("page.workspace_develop.quality_line")
    .replace("{unattended}", percent(numbers.unattended_rate))
    .replace("{judged}", String(numbers.judged))
    .replace("{revision}", percent(numbers.revision_rate))
    .replace("{reviewed}", String(numbers.reviewed))
    .replace("{median}", credits(numbers.cost_median))
    .replace("{p90}", credits(numbers.cost_p90));
}

/** The limits set on these numbers, each with whether its last value keeps it. */
function LimitChips({ numbers }: { numbers: FlowQualityNumbers }) {
  if (numbers.limits.length === 0) return null;
  return (
    <span style={{ display: "inline-flex", flexWrap: "wrap", gap: 6 }}>
      {numbers.limits.map((limit) => {
        const bound = limit.value_limit.at_least ?? limit.value_limit.at_most ?? 0;
        const shown = limit.measures === "cost_p90" ? credits(bound) : percent(bound);
        const label = t(`page.workspace_develop.limit_${limit.measures}`)
          .replace("{op}", limit.value_limit.at_least !== undefined ? "≥" : "≤")
          .replace("{value}", shown);
        return (
          <Chip key={limit.stat_id} size="sm" variant={limit.value_limit_state === "broken" ? "red" : "slate"}>
            {`${label} · ${t(`page.workspace_develop.limit_${limit.value_limit_state ?? "unknown"}`)}`}
          </Chip>
        );
      })}
    </span>
  );
}

export default function WorkspaceDeveloperTab({ workspaceId }: { workspaceId: string }) {
  const runs = useQuery({
    queryKey: ["workspace-developer-runs", workspaceId],
    queryFn: ({ signal }) => api.workflows.listRuns({ workspace_id: workspaceId, limit: RECENT_RUNS }, signal),
    staleTime: 15_000,
  });
  const health = useQuery({
    queryKey: ["workspace-automation-health", workspaceId],
    queryFn: () => api.workspaces.observability.automationHealth(workspaceId),
    retry: false,
    staleTime: 30_000,
  });
  const automations = health.data?.automations ?? [];
  const quality = useQuery({
    queryKey: ["workspace-flow-quality", workspaceId],
    queryFn: () => api.workspaces.observability.flowQuality(workspaceId, 30),
    retry: false,
    staleTime: 60_000,
  });

  return (
    <ConfigPage title={t("page.workspace_develop.title")} wide>
      <ConfigGroup title={t("page.workspace_develop.recent_runs")}>
        {runs.isLoading ? (
          <div style={{ padding: 16, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
        ) : runs.isError ? (
          <EmptyState title={t("page.workspace_develop.runs_failed")} />
        ) : (runs.data ?? []).length === 0 ? (
          <EmptyState title={t("page.workspace_develop.no_runs")} />
        ) : (
          (runs.data ?? []).map((run) => {
            const seconds = runSeconds(run.started_at, run.completed_at);
            return (
              <ConfigRow
                key={run.id}
                to={workflowRunPath(run.workflow_id || "", run.id, workspaceId)}
                label={run.workflow_name || t("page.workspace_develop.unnamed_run")}
                note={run.error || run.current_step_name || undefined}
                meta={(
                  <span style={{ display: "inline-flex", alignItems: "center", gap: 12 }}>
                    <StatusPill status={run.status} size="sm" />
                    {seconds !== null && (
                      <span className="mono" style={{ color: "var(--text-muted)" }}>
                        {t("page.workspace_develop.seconds").replace("{count}", String(seconds))}
                      </span>
                    )}
                    <span style={{ color: "var(--text-muted)" }}>{relativeTime(run.started_at || undefined)}</span>
                  </span>
                )}
                chevron
              />
            );
          })
        )}
      </ConfigGroup>

      <ConfigGroup title={t("page.workspace_develop.quality")} note={quality.data?.hard_rules.measured === false
        ? t("page.workspace_develop.quality_note")
        : undefined}>
        {quality.isLoading ? (
          <div style={{ padding: 16, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
        ) : quality.isError || !quality.data ? (
          <EmptyState title={t("page.workspace_develop.quality_failed")} />
        ) : quality.data.flows.length === 0 ? (
          <EmptyState title={t("page.workspace_develop.quality_empty")} />
        ) : (
          <>
            <ConfigRow
              label={t("page.workspace_develop.quality_workspace")}
              note={qualityLine(quality.data.workspace)}
              meta={<LimitChips numbers={quality.data.workspace} />}
            />
            {quality.data.flows.map((flow) => (
              <ConfigRow
                key={flow.workflow_id}
                label={flow.name}
                note={qualityLine(flow)}
                meta={<LimitChips numbers={flow} />}
              />
            ))}
          </>
        )}
      </ConfigGroup>

      <ConfigGroup title={t("page.workspace_develop.automation_health")} note={t("page.workspace_develop.automation_health_note")}>
        {health.isLoading ? (
          <div style={{ padding: 16, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
        ) : automations.length === 0 ? (
          <EmptyState title={t("page.workspace_develop.no_automations")} />
        ) : (
          automations.map((entry) => (
            <ConfigRow
              key={`${entry.kind}:${entry.id}`}
              label={entry.name}
              note={entry.consecutive_errors > 0
                ? t("page.workspace_develop.failing_in_a_row").replace("{count}", String(entry.consecutive_errors))
                : undefined}
              meta={(
                <span className="mono" style={{ color: "var(--text-muted)" }}>
                  {t("page.workspace_develop.runs_30d")
                    .replace("{completed}", String(entry.runs_30d.completed))
                    .replace("{failed}", String(entry.runs_30d.failed))}
                </span>
              )}
            />
          ))
        )}
      </ConfigGroup>
    </ConfigPage>
  );
}
