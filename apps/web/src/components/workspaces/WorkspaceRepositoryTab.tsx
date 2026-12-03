/**
 * Workspace configuration → Develop → Code repository.
 *
 * Link a GitHub repository with nothing but its address: Manor reads the
 * newest commit and says what it found (the Workspace's Blueprint, code that
 * builds a server), then deploys it and adds the push webhook on GitHub with
 * the linking person's GitHub connection, so each push to the branch deploys
 * too: GitHub signals, nothing polls. Unlinked, the page is the three steps
 * to get there. When Manor could not add the webhook it says why and shows
 * the address and secret to add by hand.
 * Each deploy is one row: the commit, its steps as they move (pushed to the
 * page over the Workspace's live channel), why one stopped, and a way back.
 */
import { useCallback, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";

import { api, ApiError } from "../../lib/api";
import type {
  WorkspaceRepositoryDeploy, WorkspaceRepositoryFound, WorkspaceRepositoryInspection, WorkspaceRepositoryState,
} from "../../lib/api";
import { relativeTime } from "../../lib/format";
import { useRealtimeResync } from "../../lib/realtimeResync";
import { useWebSocket } from "../../lib/websocket";
import { t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import Button from "../ui/Button";
import Chip from "../ui/Chip";
import EmptyState from "../ui/EmptyState";
import { ConfigGroup, ConfigPage, ConfigRow } from "../ui/GroupedList";
import Input from "../ui/Input";
import LoadingSpinner from "../ui/LoadingSpinner";
import Toggle from "../ui/Toggle";

const ACTIVE = new Set(["queued", "running"]);
const STEP_MARK: Record<string, string> = { done: "✓ ", failed: "✕ ", running: "● ", skipped: "– ", pending: "" };

function short(sha: string): string {
  return sha.slice(0, 7);
}

function firstLine(text?: string): string {
  return (text || "").split("\n")[0].trim();
}

function CopyValue({ value, secret = false }: { value: string; secret?: boolean }) {
  const toast = useToastStore();
  const [shown, setShown] = useState(!secret);
  const copy = () => {
    void navigator.clipboard.writeText(value)
      .then(() => toast.success(t("page.workspace_repository.copied")))
      .catch(() => toast.error(t("page.workspace_repository.copy_failed")));
  };
  return (
    <div className="repository-copy">
      {secret && (
        <Button size="sm" variant="outline" onClick={() => setShown(!shown)}>
          {shown ? t("page.workspace_repository.hide") : t("page.workspace_repository.show")}
        </Button>
      )}
      <Button size="sm" variant="outline" onClick={copy}>{t("page.workspace_repository.copy")}</Button>
      {shown && secret && <span className="mono repository-secret">{value}</span>}
    </div>
  );
}

function blueprintNote(found: WorkspaceRepositoryFound): string {
  if (!found.blueprint) return t("page.workspace_repository.no_blueprint");
  return `${found.blueprint.path} · ${t(`page.workspace_repository.blueprint_${found.blueprint.kind}`)}`;
}

function serverNote(found: WorkspaceRepositoryFound): string {
  if (!found.server) {
    return found.code_without_server ? t("page.workspace_repository.code_without_server")
      : t("page.workspace_repository.no_server");
  }
  return [t(`page.workspace_repository.server_${found.server.how}`), found.server.settings_path ?? ""]
    .filter(Boolean).join(" · ");
}

function Steps({ deploy }: { deploy: WorkspaceRepositoryDeploy }) {
  return (
    <span className="repository-steps">
      {deploy.steps.map((step) => (
        <span key={step.key} className={`repository-step repository-step--${step.status}`}
          title={step.detail || undefined}>
          {STEP_MARK[step.status] ?? ""}{t(`page.workspace_repository.step_${step.key}`)}
          {step.status === "done" && step.detail && (step.key === "server" || step.key === "publish" || step.key === "switch")
            ? ` ${step.detail}` : ""}
        </span>
      ))}
    </span>
  );
}

function deployNote(deploy: WorkspaceRepositoryDeploy): React.ReactNode {
  const by = deploy.commit.author ? `${deploy.commit.author} · ` : "";
  const when = relativeTime(deploy.finished_at || deploy.created_at);
  if (deploy.status === "failed") {
    return (
      <>
        <Steps deploy={deploy} />
        <span className="repository-error">
          {deploy.error}{deploy.error ? " " : ""}{t("page.workspace_repository.nothing_changed")}
        </span>
      </>
    );
  }
  if (ACTIVE.has(deploy.status)) return <Steps deploy={deploy} />;
  const made = [
    deploy.blueprint_version ? `v${deploy.blueprint_version}` : "",
    deploy.server_version ? t("page.workspace_repository.server_version").replace("{version}", String(deploy.server_version)) : "",
    deploy.trigger === "rollback" ? t("page.workspace_repository.rolled_back") : "",
  ].filter(Boolean).join(" · ");
  return `${made}${made ? " · " : ""}${by}${when}`;
}

function Inspection({ found }: { found: WorkspaceRepositoryInspection }) {
  return (
    <ConfigGroup title={t("page.workspace_repository.found_in")
      .replace("{branch}", found.branch || found.default_branch).replace("{sha}", short(found.sha))}
      note={firstLine(found.commit.message) || undefined}>
      <ConfigRow label={t("page.workspace_repository.blueprint")} note={blueprintNote(found.found)}
        control={found.found.blueprint ? <Chip size="sm">{t("page.workspace_repository.found_yes")}</Chip> : undefined} />
      <ConfigRow label={t("page.workspace_repository.server")} note={serverNote(found.found)}
        control={found.found.server ? <Chip size="sm">{t("page.workspace_repository.found_yes")}</Chip> : undefined} />
      {found.private
        ? <ConfigRow label={t("page.workspace_repository.private")} note={t("page.workspace_repository.private_note")} />
        : <ConfigRow label={t("page.workspace_repository.public")} note={t("page.workspace_repository.public_note")} />}
    </ConfigGroup>
  );
}

function StepNumber({ n }: { n: number }) {
  return <span className="repository-step-number mono" aria-hidden="true">{n}</span>;
}

function LinkForm({ workspaceId, githubConnected, onLinked }: {
  workspaceId: string; githubConnected: boolean; onLinked: (next: WorkspaceRepositoryState) => void;
}) {
  const toast = useToastStore();
  const navigate = useNavigate();
  const [url, setUrl] = useState("");
  const [more, setMore] = useState(false);
  const [branch, setBranch] = useState("");
  const [path, setPath] = useState("");
  const body = () => ({
    url: url.trim(),
    ...(more && branch.trim() ? { branch: branch.trim() } : {}),
    ...(more && path.trim() ? { path: path.trim() } : {}),
  });
  const inspect = useMutation({
    mutationFn: () => api.workspaces.observability.inspectRepository(workspaceId, body()),
    onError: (error) => toast.error(error instanceof ApiError && error.message ? error.message
      : t("page.workspace_repository.inspect_failed")),
  });
  const link = useMutation({
    mutationFn: () => api.workspaces.observability.linkRepository(workspaceId, body()),
    onSuccess: onLinked,
    onError: (error) => toast.error(error instanceof ApiError && error.message ? error.message
      : t("page.workspace_repository.link_failed")),
  });
  const found = inspect.data;
  const nothing = found && !found.found.blueprint && !found.found.server;
  return (
    <>
      <ConfigGroup title={t("page.workspace_repository.guide_title")} note={t("page.workspace_repository.repo_contents")}>
        <ConfigRow leading={<StepNumber n={1} />} label={t("page.workspace_repository.step_connect")}
          note={t("page.workspace_repository.step_connect_note")}
          control={githubConnected
            ? <Chip size="sm">{t("page.workspace_repository.step_connect_done")}</Chip>
            : <Button size="sm" variant="outline" onClick={() => navigate("/integrations")}>
              {t("page.workspace_repository.connect_github")}
            </Button>} />
        <ConfigRow leading={<StepNumber n={2} />} label={t("page.workspace_repository.step_link")} />
        <form className="repository-link-form"
          onSubmit={(event) => { event.preventDefault(); if (url.trim()) inspect.mutate(); }}>
          <Input label={t("page.workspace_repository.link")} value={url}
            onChange={(e) => { setUrl(e.target.value); inspect.reset(); }}
            placeholder="https://github.com/owner/name" autoComplete="off" />
          <Button type="submit" size="sm" variant={found ? "outline" : "primary"} loading={inspect.isPending}
            disabled={!url.trim()}>
            {t("page.workspace_repository.check")}
          </Button>
        </form>
        {more ? (
          <div className="repository-link-form repository-link-form--more">
            <Input label={t("page.workspace_repository.branch")} value={branch}
              onChange={(e) => { setBranch(e.target.value); inspect.reset(); }}
              placeholder={t("page.workspace_repository.default_branch")} autoComplete="off" />
            <Input label={t("page.workspace_repository.folder")} value={path}
              onChange={(e) => { setPath(e.target.value); inspect.reset(); }}
              placeholder={t("page.workspace_repository.whole_repository")} autoComplete="off" />
          </div>
        ) : (
          <div className="repository-hint">
            {t("page.workspace_repository.link_hint")}{" "}
            <button type="button" className="repository-more" onClick={() => setMore(true)}>
              {t("page.workspace_repository.more")}
            </button>
          </div>
        )}
        <ConfigRow leading={<StepNumber n={3} />} label={t("page.workspace_repository.step_push")}
          note={t("page.workspace_repository.step_push_note")} />
      </ConfigGroup>
      {found && <Inspection found={found} />}
      {found && (
        <div className="repository-actions">
          {nothing && <p className="repository-hint">{t("page.workspace_repository.nothing_yet")}</p>}
          <Button loading={link.isPending} onClick={() => link.mutate()}>
            {t("page.workspace_repository.link_and_deploy").replace("{sha}", short(found.sha))}
          </Button>
        </div>
      )}
    </>
  );
}

export default function WorkspaceRepositoryTab({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const toast = useToastStore();
  const key = ["workspace-repository", workspaceId];
  const state = useQuery({
    queryKey: key,
    queryFn: () => api.workspaces.observability.repository(workspaceId),
  });
  // Deploys move on the server (a push, a step done): the Workspace's live channel says so; read again then,
  // and after any gap in that channel. Nothing is asked on a timer.
  const reread = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: key });
  }, [queryClient, workspaceId]); // eslint-disable-line react-hooks/exhaustive-deps
  useWebSocket({
    onWorkspaceRepositoryDeploy: useCallback((data: Record<string, any>) => {
      if (data.workspace_id !== workspaceId) return;
      reread();
      if (data.status === "deployed" || data.status === "failed") {
        void queryClient.invalidateQueries({ queryKey: ["workspace-server", workspaceId] });
        void queryClient.invalidateQueries({ queryKey: ["workspace-server-builds", workspaceId] });
      }
    }, [workspaceId, reread, queryClient]),
  });
  useRealtimeResync(reread);
  const settle = (next?: WorkspaceRepositoryState) => {
    if (next) queryClient.setQueryData(key, next);
    void queryClient.invalidateQueries({ queryKey: key });
    void queryClient.invalidateQueries({ queryKey: ["workspace-server", workspaceId] });
    void queryClient.invalidateQueries({ queryKey: ["workspace-server-builds", workspaceId] });
  };
  const failed = (fallback: string) => (error: unknown) =>
    toast.error(error instanceof ApiError && error.message ? error.message : fallback);
  const deployNow = useMutation({
    mutationFn: (sha?: string) => api.workspaces.observability.deployRepository(workspaceId, sha),
    onSuccess: () => settle(),
    onError: failed(t("page.workspace_repository.deploy_failed")),
  });
  const rollback = useMutation({
    mutationFn: (deployId: string) => api.workspaces.observability.rollbackRepository(workspaceId, deployId),
    onSuccess: () => settle(),
    onError: failed(t("page.workspace_repository.deploy_failed")),
  });
  const auto = useMutation({
    mutationFn: (on: boolean) => api.workspaces.observability.setRepositoryAuto(workspaceId, on),
    onSuccess: settle,
    onError: failed(t("page.workspace_repository.save_failed")),
  });
  const navigate = useNavigate();
  // Turning deploys on again is how the webhook is tried again: the answer says whether GitHub has it now.
  const retryHook = useMutation({
    mutationFn: () => api.workspaces.observability.setRepositoryAuto(workspaceId, true),
    onSuccess: (next) => {
      settle(next);
      if (!next.repository?.hook.managed) toast.error(t("page.workspace_repository.hook_retry_failed"));
    },
    onError: failed(t("page.workspace_repository.save_failed")),
  });
  const [confirmUnlink, setConfirmUnlink] = useState(false);
  // The repository whose webhook stayed on GitHub after unlinking: said until the page is left.
  const [hookLeft, setHookLeft] = useState<string | null>(null);
  const unlink = useMutation({
    mutationFn: () => api.workspaces.observability.unlinkRepository(workspaceId),
    onSuccess: (next) => { setConfirmUnlink(false); setHookLeft(next.hook_left || null); settle(next); },
    onError: failed(t("page.workspace_repository.save_failed")),
  });

  const title = t("page.workspace_repository.title");
  if (state.isLoading) {
    return (
      <ConfigPage title={title} wide>
        <div style={{ padding: 24, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
      </ConfigPage>
    );
  }
  if (state.isError || !state.data) {
    return <ConfigPage title={title} wide><EmptyState title={t("page.workspace_repository.load_failed")} /></ConfigPage>;
  }
  const { repository, deploys, in_use: inUse } = state.data;
  const githubConnected = !!state.data.github_connected;
  // GitHub's pushes arrive when Manor added the webhook, or a person did and one has come in.
  const hook = repository?.hook;
  const signalled = !!repository?.last_signal_at;
  const hookMissing = !!repository && repository.auto && !hook?.managed && !signalled;
  // Nothing a person can do on GitHub either: the address is not public, or the repository is archived.
  const hookImpossible = hook?.problem === "address_not_public" || hook?.problem === "repository_archived";
  const pushNote = (): React.ReactNode => {
    if (!repository) return null;
    if (!repository.auto) return t("page.workspace_repository.auto_off");
    const when = signalled ? relativeTime(repository.last_signal_at as string) : "";
    if (hook?.managed) {
      return signalled ? t("page.workspace_repository.hook_managed").replace("{when}", when)
        : t("page.workspace_repository.hook_managed_waiting");
    }
    if (signalled) return t("page.workspace_repository.signal_seen").replace("{when}", when);
    return (
      <span className="repository-warning">
        {hook?.problem ? t(`page.workspace_repository.hook_problem_${hook.problem}`)
          : t("page.workspace_repository.signal_waiting")}
      </span>
    );
  };
  const running = deploys.some((d) => ACTIVE.has(d.status));
  const current = deploys.find((d) => d.deploy_id === inUse);
  // Going back to what is already in place does nothing: an earlier deploy of the same versions.
  const sameAsCurrent = (deploy: WorkspaceRepositoryDeploy) => !!current
    && deploy.server_version === current.server_version && deploy.blueprint_version === current.blueprint_version;
  return (
    <ConfigPage title={title} wide>
      {!repository && hookLeft && (
        <p className="repository-notice">{t("page.workspace_repository.hook_left").replace("{repo}", hookLeft)}</p>
      )}
      {!repository ? (
        <LinkForm workspaceId={workspaceId} githubConnected={githubConnected}
          onLinked={(next) => { setHookLeft(null); settle(next); }} />
      ) : (
        <ConfigGroup>
          <ConfigRow
            label={t("page.workspace_repository.repository")}
            note={<>
              <a href={repository.url} target="_blank" rel="noreferrer" className="mono">
                {[repository.repo, repository.branch || t("page.workspace_repository.default_branch"), repository.path]
                  .filter(Boolean).join(" · ")}
              </a>
              {deploys.find((d) => d.found)?.found?.private ? ` · ${t("page.workspace_repository.private_linked")}` : ""}
            </>}
            control={confirmUnlink ? (
              <div className="repository-copy">
                <Button size="sm" variant="outline" onClick={() => setConfirmUnlink(false)}>
                  {t("page.workspace_repository.keep")}
                </Button>
                <Button size="sm" variant="danger" loading={unlink.isPending} onClick={() => unlink.mutate()}>
                  {t("page.workspace_repository.unlink_confirm")}
                </Button>
              </div>
            ) : (
              <div className="repository-copy">
                <Button size="sm" variant="outline" loading={deployNow.isPending} disabled={running}
                  onClick={() => deployNow.mutate(undefined)}>
                  {t("page.workspace_repository.deploy_now")}
                </Button>
                <Button size="sm" variant="outline" onClick={() => setConfirmUnlink(true)}>
                  {t("page.workspace_repository.unlink")}
                </Button>
              </div>
            )}
          />
          {confirmUnlink && (
            <ConfigRow label={t("page.workspace_repository.unlink_note")} />
          )}
          <ConfigRow
            label={t("page.workspace_repository.in_use")}
            note={current ? `${short(current.sha)} ${firstLine(current.commit.message)}`.trim()
              : t("page.workspace_repository.nothing_in_use")}
          />
          <ConfigRow
            label={t("page.workspace_repository.new_commits")}
            note={<>
              {pushNote()}
              {hookMissing && !hookImpossible && hook?.secret && (
                <span className="repository-note-action">
                  {!githubConnected ? (
                    <Button size="sm" variant="outline" onClick={() => navigate("/integrations")}>
                      {t("page.workspace_repository.step_connect")}
                    </Button>
                  ) : (
                    <Button size="sm" variant="outline" loading={retryHook.isPending} onClick={() => retryHook.mutate()}>
                      {t("page.workspace_repository.hook_retry")}
                    </Button>
                  )}
                </span>
              )}
            </>}
            control={<Toggle checked={repository.auto} disabled={auto.isPending}
              aria-label={t("page.workspace_repository.new_commits")} onChange={() => auto.mutate(!repository.auto)} />}
          />
        </ConfigGroup>
      )}
      {repository && repository.hook.secret && hookMissing && !hookImpossible && (
        <ConfigGroup title={t("page.workspace_repository.hook_title")}
          note={t("page.workspace_repository.hook_note").replace("{repo}", repository.repo)}>
          <ConfigRow label={t("page.workspace_repository.hook_url")}
            note={<span className="mono">{repository.hook.url}</span>}
            control={<CopyValue value={repository.hook.url} />} />
          <ConfigRow label={t("page.workspace_repository.hook_secret")}
            note={t("page.workspace_repository.hook_secret_note")}
            control={<CopyValue value={repository.hook.secret} secret />} />
          <ConfigRow label={t("page.workspace_repository.hook_settings")}
            note={t("page.workspace_repository.hook_settings_note")} />
        </ConfigGroup>
      )}
      {deploys.length > 0 && (
        <ConfigGroup title={t("page.workspace_repository.deploys")}>
          {deploys.map((deploy) => (
            <ConfigRow
              key={deploy.deploy_id}
              label={<><span className="mono">{short(deploy.sha)}</span>{" "}
                {firstLine(deploy.commit.message) || t(`page.workspace_repository.trigger_${deploy.trigger}`)}</>}
              note={deployNote(deploy)}
              meta={<Chip size="sm" variant={deploy.status === "failed" ? "red" : "slate"}>
                {deploy.deploy_id === inUse ? t("page.workspace_repository.status_in_use")
                  : t(`page.workspace_repository.status_${deploy.status}`)}
              </Chip>}
              control={deploy.status === "deployed" && deploy.deploy_id !== inUse && !sameAsCurrent(deploy)
                && (deploy.server_version != null || deploy.blueprint_version) ? (
                <Button size="sm" variant="outline" disabled={running || rollback.isPending}
                  loading={rollback.isPending && rollback.variables === deploy.deploy_id}
                  onClick={() => rollback.mutate(deploy.deploy_id)}>
                  {t("page.workspace_repository.rollback")}
                </Button>
              ) : deploy.status === "failed" && deploy.trigger !== "rollback" && repository ? (
                <Button size="sm" variant="outline" disabled={running || deployNow.isPending}
                  loading={deployNow.isPending && deployNow.variables === deploy.sha}
                  onClick={() => deployNow.mutate(deploy.sha)}>
                  {t("page.workspace_repository.retry")}
                </Button>
              ) : undefined}
            />
          ))}
        </ConfigGroup>
      )}
    </ConfigPage>
  );
}
