/**
 * Workspace configuration → Develop → Service.
 *
 * The Workspace's own backend service as a developer checks it: which version
 * runs, whether it is awake, what each endpoint does, the releases on record
 * (any can be brought back), and the newest log lines. Releasing a new version
 * happens from a coding tool; this page does not edit code.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError } from "../../lib/api";
import type { WorkspaceServiceLogLine } from "../../lib/api";
import { getPreferredTimeZone, relativeTime } from "../../lib/format";
import { t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import Button from "../ui/Button";
import Chip from "../ui/Chip";
import EmptyState from "../ui/EmptyState";
import { ConfigGroup, ConfigPage, ConfigRow } from "../ui/GroupedList";
import LoadingSpinner from "../ui/LoadingSpinner";
import WorkspaceServerBuilds from "./WorkspaceServerBuilds";

const LOG_LINES = 60;

function logText(line: WorkspaceServiceLogLine): string {
  if (line.event === "request") {
    return `${line.endpoint ?? ""} · ${line.text ?? ""} → ${line.status ?? ""} · ${line.ms ?? ""} ms`;
  }
  if (line.event === "unhandled") return `${line.endpoint ?? ""}: ${line.text ?? ""}`;
  return line.text ? `${line.event === "print" ? "" : `${line.event}: `}${line.text}` : line.event ?? "";
}

export default function WorkspaceServiceTab({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const toastError = useToastStore((s) => s.error);
  const stateKey = ["workspace-service", workspaceId];
  const state = useQuery({
    queryKey: stateKey,
    queryFn: () => api.workspaces.observability.service(workspaceId),
    staleTime: 10_000,
  });
  const log = useQuery({
    queryKey: ["workspace-service-log", workspaceId],
    queryFn: () => api.workspaces.observability.serviceLog(workspaceId, LOG_LINES),
    enabled: !!state.data?.version,
    staleTime: 5_000,
  });
  const rehearsals = useQuery({
    queryKey: ["workspace-rehearsals", workspaceId],
    queryFn: () => api.workspaces.observability.rehearsals(workspaceId, 8),
    staleTime: 10_000,
  });
  const switchTo = useMutation({
    mutationFn: (version: number) => api.workspaces.observability.switchService(workspaceId, version),
    onSuccess: (next) => queryClient.setQueryData(stateKey, next),
    onError: (error) => toastError(
      error instanceof ApiError && error.message ? error.message : t("page.workspace_service.switch_failed"),
    ),
  });
  const sleep = useMutation({
    mutationFn: () => api.workspaces.observability.sleepService(workspaceId),
    onSuccess: (next) => {
      queryClient.setQueryData(stateKey, next);
      void queryClient.invalidateQueries({ queryKey: ["workspace-service-log", workspaceId] });
    },
  });

  const title = t("page.workspace_service.title");
  if (state.isLoading) {
    return (
      <ConfigPage title={title} wide>
        <div style={{ padding: 24, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
      </ConfigPage>
    );
  }
  if (state.isError || !state.data) {
    return <ConfigPage title={title} wide><EmptyState title={t("page.workspace_service.load_failed")} /></ConfigPage>;
  }
  const data = state.data;
  if (!data.version) {
    return (
      <ConfigPage title={title} wide>
        <EmptyState
          title={t("page.workspace_service.none_title")}
          description={data.available ? t("page.workspace_service.none_note") : t("page.workspace_service.not_available")}
        />
        <WorkspaceServerBuilds workspaceId={workspaceId} />
      </ConfigPage>
    );
  }

  const lines = [...(log.data?.lines ?? [])].reverse();
  return (
    <ConfigPage title={title} wide>
      <ConfigGroup note={t("page.workspace_service.sleep_note")}>
        <ConfigRow
          label={t("page.workspace_service.version", { version: data.version })}
          note={data.awake ? t("page.workspace_service.awake") : t("page.workspace_service.asleep")}
          control={data.awake ? (
            <Button size="sm" variant="outline" loading={sleep.isPending} onClick={() => sleep.mutate()}>
              {t("page.workspace_service.put_to_sleep")}
            </Button>
          ) : undefined}
        />
      </ConfigGroup>

      <ConfigGroup title={t("page.workspace_service.endpoints")} note={t("page.workspace_service.endpoints_note")}>
        {data.endpoints.map((endpoint) => (
          <ConfigRow
            key={endpoint.name}
            label={<span className="mono">{endpoint.name}</span>}
            note={`${endpoint.method} ${endpoint.path} · ${endpoint.summary}`}
            meta={(
              <Chip size="sm" variant={endpoint.effect === "external" ? "red" : "slate"}>
                {t(`page.workspace_service.effect_${endpoint.effect}`)}
              </Chip>
            )}
          />
        ))}
      </ConfigGroup>

      <ConfigGroup title={t("page.workspace_service.outbound")} note={t("page.workspace_service.outbound_note")}>
        {data.outbound.length === 0 ? (
          <ConfigRow label={t("page.workspace_service.outbound_none")} />
        ) : data.outbound.map((domain) => (
          <ConfigRow key={domain} label={<span className="mono">{domain}</span>} />
        ))}
      </ConfigGroup>

      <ConfigGroup title={t("page.workspace_service.releases")} note={t("page.workspace_service.releases_note")}>
        {data.releases.map((release) => (
          <ConfigRow
            key={release.version}
            label={<><span className="mono">{release.version}</span>{release.note ? ` · ${release.note}` : ""}</>}
            note={release.outbound.length
              ? `${relativeTime(release.created_at)} · ${t("page.workspace_service.release_outbound").replace("{domains}", release.outbound.join(", "))}`
              : relativeTime(release.created_at)}
            control={release.version === data.version ? (
              <Chip size="sm">{t("page.workspace_service.running")}</Chip>
            ) : (
              <Button
                size="sm" variant="outline" disabled={switchTo.isPending}
                loading={switchTo.isPending && switchTo.variables === release.version}
                onClick={() => switchTo.mutate(release.version)}
              >
                {t("page.workspace_service.switch_to")}
              </Button>
            )}
          />
        ))}
      </ConfigGroup>

      <ConfigGroup title={t("page.workspace_service.rehearsals")} note={t("page.workspace_service.rehearsals_note")}>
        {(rehearsals.data?.rehearsals ?? []).length === 0 ? (
          <EmptyState title={t("page.workspace_service.no_rehearsals")} />
        ) : (rehearsals.data?.rehearsals ?? []).map((rehearsal) => {
          const failed = rehearsal.steps.find((step) => !step.ok);
          return (
            <ConfigRow
              key={rehearsal.id}
              label={t(`page.workspace_service.cause_${rehearsal.cause}`)}
              note={failed
                ? `${failed.name}: ${failed.detail ?? ""}`
                : t("page.workspace_service.rehearsal_steps", { count: rehearsal.steps.length })}
              meta={(
                <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                  <span style={{ color: "var(--text-muted)" }}>{relativeTime(rehearsal.started_at)}</span>
                  <Chip size="sm" variant={rehearsal.passed ? "slate" : "red"}>
                    {t(rehearsal.passed ? "page.workspace_service.passed" : "page.workspace_service.failed")}
                  </Chip>
                </span>
              )}
            />
          );
        })}
      </ConfigGroup>

      <ConfigGroup
        title={t("page.workspace_service.log")}
        note={t("page.workspace_service.log_note")}
      >
        {log.isLoading ? (
          <div style={{ padding: 16, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
        ) : lines.length === 0 ? (
          <EmptyState title={t("page.workspace_service.no_log")} />
        ) : (
          <div className="mono" style={{ fontSize: 12, padding: "8px 12px", maxHeight: 360, overflowY: "auto" }}>
            {lines.map((line, index) => (
              <div
                key={index}
                style={{
                  display: "flex", gap: 12, padding: "3px 0",
                  color: (line.status ?? 0) >= 500 || line.event === "unhandled" ? "var(--chip-danger-fg)" : undefined,
                }}
              >
                <span style={{ color: "var(--text-muted)", flexShrink: 0 }}>
                  {line.ts ? new Date(line.ts * 1000).toLocaleTimeString(undefined, { timeZone: getPreferredTimeZone() }) : ""}
                </span>
                <span style={{ overflowWrap: "anywhere" }}>
                  {line.run === "rehearsal" && (
                    <span style={{ color: "var(--text-muted)" }}>{t("page.workspace_service.rehearsal_line")} · </span>
                  )}
                  {logText(line)}
                </span>
              </div>
            ))}
          </div>
        )}
        <div style={{ display: "flex", justifyContent: "flex-end", padding: 12 }}>
          <Button size="sm" variant="outline" loading={log.isFetching} onClick={() => void log.refetch()}>
            {t("page.workspace_service.refresh")}
          </Button>
        </div>
      </ConfigGroup>
      <WorkspaceServerBuilds workspaceId={workspaceId} />
    </ConfigPage>
  );
}
