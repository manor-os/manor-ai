/**
 * Builds of the Workspace's independent code server (Develop › Service).
 *
 * Start one from a GitHub repository (a public one needs no GitHub connection);
 * a Workspace linked to a repository builds from it on every commit instead;
 * builds from a code project are started by the AI or MCP. Each build shows
 * the commit it built, how far it got, the image it made, or why not and what
 * it was refused.
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";

import { api, ApiError } from "../../lib/api";
import { failedRehearsalStep } from "../../lib/rehearsalError";
import type { WorkspaceServerBuild } from "../../lib/api";
import { relativeTime } from "../../lib/format";
import { t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import Button from "../ui/Button";
import Chip from "../ui/Chip";
import EmptyState from "../ui/EmptyState";
import { ConfigGroup, ConfigRow } from "../ui/GroupedList";
import Input from "../ui/Input";

const RUNNING = new Set(["queued", "fetching", "building", "pushing"]);

/** Still working: building, or built with a deploy that has not finished yet. */
function inProgress(build: WorkspaceServerBuild): boolean {
  return RUNNING.has(build.status)
    || (build.status === "succeeded" && !!build.release_plan?.auto && !build.release_plan.outcome);
}

function sourceText(build: WorkspaceServerBuild): string {
  if (build.source.kind === "github") {
    const at = build.source.sha ? build.source.sha.slice(0, 7) : build.source.ref || t("page.workspace_server.default_branch");
    return `${build.source.repo} @ ${at}`;
  }
  if (build.source.kind === "blueprint") return t("page.workspace_server.from_blueprint");
  return t("page.workspace_server.from_project").replace("{name}", build.source.name || build.source.project_id || "");
}

function outcome(build: WorkspaceServerBuild, envNames: string[]): string {
  if (build.status === "succeeded" && build.image) {
    const plan = build.release_plan;
    const missing = (plan?.env ?? []).filter((name) => !envNames.includes(name));
    return [
      build.image.size_bytes ? t("page.workspace_server.image_size").replace("{mb}", String(Math.round(build.image.size_bytes / 1e6))) : "",
      plan?.outcome?.released ? t("page.workspace_server.deployed").replace("{version}", String(plan.outcome.released)) : "",
      plan?.outcome?.error ? t("page.workspace_server.deploy_failed").replace("{why}", plan.outcome.message || plan.outcome.error) : "",
      missing.length ? t("page.workspace_server.needs_env").replace("{names}", missing.join(", ")) : "",
    ].filter(Boolean).join(" · ");
  }
  if (build.status === "failed") {
    const refused = build.refused.map((entry) => entry.host);
    return [build.error, refused.length ? t("page.workspace_server.refused").replace("{hosts}", refused.join(", ")) : ""]
      .filter(Boolean).join(" · ");
  }
  return build.release_plan?.auto ? t("page.workspace_server.deploys_when_built") : "";
}

export default function WorkspaceServerBuilds({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const toast = useToastStore();
  const [repo, setRepo] = useState("");
  const [ref, setRef] = useState("");
  const builds = useQuery({
    queryKey: ["workspace-server-builds", workspaceId],
    queryFn: () => api.workspaces.observability.serverBuilds(workspaceId),
    // Follow a running build without a refresh.
    refetchInterval: (query) => (query.state.data?.builds ?? []).some(inProgress) ? 3000 : false,
  });
  const start = useMutation({
    mutationFn: () => api.workspaces.observability.buildServer(workspaceId, {
      source: { kind: "github", repo: repo.trim(), ...(ref.trim() ? { ref: ref.trim() } : {}) },
    }),
    onSuccess: () => {
      setRef("");
      void queryClient.invalidateQueries({ queryKey: ["workspace-server-builds", workspaceId] });
    },
    onError: (error) => {
      // A 402 opens the upgrade prompt by itself; say the rest here.
      if (!(error instanceof ApiError && error.status === 402)) {
        toast.error(error instanceof Error ? error.message : t("page.workspace_server.start_failed"));
      }
    },
  });

  const [, setSearchParams] = useSearchParams();
  const repository = useQuery({
    queryKey: ["workspace-repository", workspaceId],
    queryFn: () => api.workspaces.observability.repository(workspaceId),
  });
  const linked = repository.data?.repository;
  const server = useQuery({
    queryKey: ["workspace-server", workspaceId],
    queryFn: () => api.workspaces.observability.server(workspaceId),
  });
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["workspace-server", workspaceId] });
  };
  const failed = (error: unknown, fallback: string) => {
    if (error instanceof ApiError && error.status === 402) return;
    const step = failedRehearsalStep(error);
    toast.error(step
      ? t("page.workspace_server.rehearsal_failed").replace("{step}", step.step).replace("{detail}", step.detail)
      : error instanceof Error ? error.message : fallback);
  };
  const release = useMutation({
    mutationFn: (buildId: string) => api.workspaces.observability.releaseServer(workspaceId, { build_id: buildId }),
    onSuccess: (data) => { toast.success(t("page.workspace_server.released").replace("{version}", String(data.released))); refresh(); },
    onError: (error) => failed(error, t("page.workspace_server.release_failed")),
  });
  const switchTo = useMutation({
    mutationFn: (version: number) => api.workspaces.observability.switchServer(workspaceId, version),
    onSuccess: refresh,
    onError: (error) => failed(error, t("page.workspace_server.release_failed")),
  });
  const [envName, setEnvName] = useState("");
  const [envValue, setEnvValue] = useState("");
  const setEnv = useMutation({
    mutationFn: (values: Record<string, string | null>) => api.workspaces.observability.setServerEnv(workspaceId, values),
    onSuccess: () => { setEnvName(""); setEnvValue(""); refresh(); },
    onError: (error) => failed(error, t("page.workspace_server.env_failed")),
  });

  const [domain, setDomain] = useState("");
  const setEntry = useMutation({
    mutationFn: (body: { access?: "members" | "public"; online?: boolean; custom_domain?: string }) =>
      api.workspaces.observability.setServerEntry(workspaceId, body),
    onSuccess: () => { setDomain(""); refresh(); },
    onError: (error) => failed(error, t("page.workspace_server.entry_failed")),
  });
  const checkDomain = useMutation({
    mutationFn: () => api.workspaces.observability.checkServerDomain(workspaceId),
    onSuccess: (entry) => {
      if (entry.domain_status !== "active") toast.error(t("page.workspace_server.domain_not_yet"));
      refresh();
    },
    onError: (error) => failed(error, t("page.workspace_server.entry_failed")),
  });

  const items = builds.data?.builds ?? [];
  const current = server.data;
  // A build that deployed itself made a version this page has not loaded yet: load it.
  const unseenRelease = items.some((b) => {
    const released = b.release_plan?.outcome?.released;
    return !!released && !!current && !current.releases.some((r) => r.version === released);
  });
  useEffect(() => {
    if (unseenRelease) void queryClient.invalidateQueries({ queryKey: ["workspace-server", workspaceId] });
  }, [unseenRelease, queryClient, workspaceId]);
  const liveBuildId = current?.releases.find((r) => r.version === current.version)?.build_id;
  return (
    <>
      {linked ? (
        <ConfigGroup title={t("page.workspace_server.title")}>
          <ConfigRow
            label={t("page.workspace_server.from_repository").replace("{repo}", linked.repo)}
            control={<Button size="sm" variant="outline" onClick={() => setSearchParams((params) => {
              const next = new URLSearchParams(params);
              next.set("tab", "develop-repo");
              return next;
            })}>{t("page.workspace_server.open_repository")}</Button>}
          />
        </ConfigGroup>
      ) : (
      <ConfigGroup title={t("page.workspace_server.title")} note={t("page.workspace_server.note")}>
        <form
          style={{ display: "grid", gridTemplateColumns: "minmax(0, 2fr) minmax(0, 1fr) auto", gap: 8, padding: 12, alignItems: "end" }}
          onSubmit={(event) => { event.preventDefault(); if (repo.trim()) start.mutate(); }}
        >
          <Input label={t("page.workspace_server.repo")} value={repo} onChange={(e) => setRepo(e.target.value)}
            placeholder="owner/name" autoComplete="off" />
          <Input label={t("page.workspace_server.ref")} value={ref} onChange={(e) => setRef(e.target.value)}
            placeholder={t("page.workspace_server.default_branch")} autoComplete="off" />
          <Button type="submit" size="sm" loading={start.isPending} disabled={!repo.trim()}>
            {t("page.workspace_server.build")}
          </Button>
        </form>
      </ConfigGroup>
      )}
      {current && current.releases.length > 0 && (
        <ConfigGroup title={t("page.workspace_server.versions")} note={t("page.workspace_server.versions_note")}>
          {current.releases.map((r) => (
            <ConfigRow
              key={r.version}
              label={<><span className="mono">v{r.version}</span>{r.note ? ` · ${r.note}` : ""}</>}
              note={[`PORT ${r.settings.port}`, r.settings.outbound.length
                ? t("page.workspace_server.may_reach").replace("{domains}", r.settings.outbound.join(", ")) : "",
                relativeTime(r.created_at)].filter(Boolean).join(" · ")}
              control={r.version === current.version ? (
                <Chip size="sm">{current.awake ? t("page.workspace_server.in_use") : t("page.workspace_server.asleep")}</Chip>
              ) : (
                <Button size="sm" variant="outline" loading={switchTo.isPending && switchTo.variables === r.version}
                  disabled={switchTo.isPending} onClick={() => switchTo.mutate(r.version)}>
                  {t("page.workspace_server.switch_to")}
                </Button>
              )}
            />
          ))}
        </ConfigGroup>
      )}
      {current && current.releases.length > 0 && (
        <ConfigGroup title={t("page.workspace_server.entry")} note={t("page.workspace_server.entry_note")}>
          {!current.entry ? (
            <ConfigRow label={t("page.workspace_server.entry_none")}
              control={<Button size="sm" loading={setEntry.isPending} onClick={() => setEntry.mutate({})}>
                {t("page.workspace_server.entry_open")}</Button>} />
          ) : (
            <>
              <ConfigRow
                label={<a href={current.entry.url} target="_blank" rel="noreferrer" className="mono">{current.entry.url}</a>}
                note={current.entry.online ? undefined : t("page.workspace_server.entry_offline")}
                control={<Button size="sm" variant="outline" disabled={setEntry.isPending}
                  onClick={() => setEntry.mutate({ online: !current.entry!.online })}>
                  {current.entry.online ? t("page.workspace_server.entry_take_offline") : t("page.workspace_server.entry_bring_online")}
                </Button>} />
              <ConfigRow
                label={current.entry.access === "members" ? t("page.workspace_server.access_members") : t("page.workspace_server.access_public")}
                note={current.entry.access === "members" ? t("page.workspace_server.access_members_note") : t("page.workspace_server.access_public_note")}
                control={<Button size="sm" variant="outline" disabled={setEntry.isPending}
                  onClick={() => setEntry.mutate({ access: current.entry!.access === "members" ? "public" : "members" })}>
                  {current.entry.access === "members" ? t("page.workspace_server.make_public") : t("page.workspace_server.make_members")}
                </Button>} />
              {current.entry.custom_domain ? (
                <ConfigRow
                  label={<span className="mono">{current.entry.custom_domain}</span>}
                  note={current.entry.domain_status === "active" ? t("page.workspace_server.domain_active")
                    : t("page.workspace_server.domain_pending").replace("{target}", current.entry.dns_target)}
                  control={<div style={{ display: "flex", gap: 6 }}>
                    {current.entry.domain_status !== "active" && (
                      <Button size="sm" variant="outline" loading={checkDomain.isPending} onClick={() => checkDomain.mutate()}>
                        {t("page.workspace_server.domain_check")}</Button>
                    )}
                    <Button size="sm" variant="outline" disabled={setEntry.isPending}
                      onClick={() => setEntry.mutate({ custom_domain: "" })}>{t("page.workspace_server.domain_remove")}</Button>
                  </div>} />
              ) : (
                <form
                  style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr) auto", gap: 8, padding: 12, alignItems: "end" }}
                  onSubmit={(event) => { event.preventDefault(); if (domain.trim()) setEntry.mutate({ custom_domain: domain.trim() }); }}
                >
                  <Input label={t("page.workspace_server.domain")} value={domain} onChange={(e) => setDomain(e.target.value)}
                    placeholder="app.example.com" autoComplete="off" />
                  <Button type="submit" size="sm" variant="outline" loading={setEntry.isPending} disabled={!domain.trim()}>
                    {t("page.workspace_server.domain_bind")}
                  </Button>
                </form>
              )}
            </>
          )}
        </ConfigGroup>
      )}
      <ConfigGroup title={t("page.workspace_server.env")} note={t("page.workspace_server.env_note")}>
        {(current?.env_names ?? []).map((name) => (
          <ConfigRow key={name} label={<span className="mono">{name}</span>}
            control={<Button size="sm" variant="outline" disabled={setEnv.isPending}
              onClick={() => setEnv.mutate({ [name]: null })}>{t("page.workspace_server.env_remove")}</Button>} />
        ))}
        <form
          style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr) minmax(0, 2fr) auto", gap: 8, padding: 12, alignItems: "end" }}
          onSubmit={(event) => { event.preventDefault(); if (envName.trim()) setEnv.mutate({ [envName.trim()]: envValue }); }}
        >
          <Input label={t("page.workspace_server.env_name")} value={envName} onChange={(e) => setEnvName(e.target.value.toUpperCase())}
            placeholder="STRIPE_KEY" autoComplete="off" />
          <Input label={t("page.workspace_server.env_value")} type="password" value={envValue}
            onChange={(e) => setEnvValue(e.target.value)} autoComplete="new-password" />
          <Button type="submit" size="sm" variant="outline" loading={setEnv.isPending} disabled={!envName.trim()}>
            {t("page.workspace_server.env_save")}
          </Button>
        </form>
      </ConfigGroup>
      <ConfigGroup title={t("page.workspace_server.builds")}>
        {items.length === 0 ? (
          <EmptyState title={t("page.workspace_server.none")} />
        ) : items.map((build) => (
          <ConfigRow
            key={build.build_id}
            label={<span className="mono">{sourceText(build)}</span>}
            note={outcome(build, current?.env_names ?? [])}
            meta={(
              <>
                <Chip size="sm" variant={build.status === "failed" ? "red" : build.status === "succeeded" ? "green" : "slate"}>
                  {t(`page.workspace_server.status_${build.status}`)}
                </Chip>
                <span style={{ marginLeft: 8, color: "var(--text-muted)" }}>{relativeTime(build.created_at)}</span>
              </>
            )}
            control={build.build_id === liveBuildId ? (
              <Chip size="sm">{t("page.workspace_server.in_use")}</Chip>
            ) : build.status === "succeeded" ? (
              <Button size="sm" variant="outline" loading={release.isPending && release.variables === build.build_id}
                disabled={release.isPending} onClick={() => release.mutate(build.build_id)}>
                {t("page.workspace_server.release")}
              </Button>
            ) : undefined}
          />
        ))}
      </ConfigGroup>
    </>
  );
}
