import { displayReadInterval } from "../../lib/readRefreshPolicy";
import { usePageVisible } from "../../lib/usePageVisible";
import { selectedWorkflowRunRefetchInterval, workflowRunListRefetchInterval } from "../../lib/workspaceLiveRefresh";
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, translateApiError } from "../../lib/api";
import { formatDateLong } from "../../lib/format";
import { t } from "../../lib/i18n";
import { formatUserFacingLabel, formatUserFacingText } from "../../lib/taskDisplay";
import {
  ACTIVE_WORKFLOW_FAMILY_POLL_MS,
  ACTIVE_WORKFLOW_RUN_POLL_MS,
} from "../../lib/workspaceLiveRefresh";
import InlineFileReferenceCard from "../InlineFileReferenceCard";
import {
  IconArrowLeft,
  IconChevronDown,
  IconChevronRight,
  IconClock,
  IconEye,
  IconFlow,
  IconPause,
  IconRefresh,
  IconStop,
} from "../icons";
import Button from "../ui/Button";
import LoadingSpinner from "../ui/LoadingSpinner";
import MediaPreview from "./MediaPreview";
import PublicationReceiptCards from "./PublicationReceiptCards";
import WorkflowRunIntervention from "./WorkflowRunIntervention";
import WorkflowRunResumeControl from "./WorkflowRunResumeControl";
import WorkflowRunRetryControl from "./WorkflowRunRetryControl";
import {
  buildWorkflowSnapshotNodes,
  buildWorkflowRunTimeline,
  canCancelWorkflowRun,
  canShowDirectWorkflowRetry,
  formatWorkflowDuration,
  formatWorkflowError,
  formatWorkflowValue,
  groupWorkflowRunFamilies,
  isWorkflowRunActive,
  normalizeWorkflowArtifactRefs,
  workflowRetrySchemaIsCompatible,
  workflowArtifactLabel,
  workflowRunDurationMs,
  workflowRunIsLegacy,
  workflowRunProgressPercent,
  workflowRunStatusPresentation,
  workflowRunStateKey,
  type WorkflowArtifactRef,
  type WorkflowHistoryNode,
  type WorkflowHistoryRun,
  type WorkflowRunAction,
  type WorkflowRunStatus,
  type WorkflowSnapshotNode,
  type WorkflowRunTimelineEntry,
  type WorkflowRunView,
  workflowRunTechnicalDetails,
} from "./workflowRunDisplay";
import type { MediaRef, MediaType } from "../../lib/workflowMedia";

interface WorkflowDefinition {
  id: string;
  name?: string;
  version?: number;
  steps?: WorkflowHistoryNode[];
}

interface WorkflowRunDetailProps {
  runId: string;
  workspaceId: string;
  workflow?: WorkflowDefinition;
  onBack: () => void;
  onSelectRun: (runId: string) => void;
  onRequestCancel: (run: WorkflowHistoryRun) => void;
  cancellingRunId?: string;
}

const RUN_STATUSES = new Set<WorkflowRunStatus>([
  "pending",
  "running",
  "completed",
  "paused",
  "failed",
  "skipped",
  "cancelled",
]);

function nonEmptyString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function runStatus(value: unknown): WorkflowRunStatus {
  const normalized = typeof value === "string" ? value.toLowerCase() : "pending";
  return RUN_STATUSES.has(normalized as WorkflowRunStatus)
    ? normalized as WorkflowRunStatus
    : "pending";
}

function runIsActive(run?: WorkflowHistoryRun): boolean {
  return Boolean(run && isWorkflowRunActive({ status: runStatus(run.status) }));
}

function statusLabel(status: string): string {
  const normalized = runStatus(status);
  return t(`component.workflow_run.status.${normalized}`);
}

function displayNodeType(type?: string): string {
  return type ? formatUserFacingLabel(type) : t("component.workflow_run_history.unknown_type");
}

function hasDisplayValue(value: unknown): boolean {
  return value !== undefined && value !== null && value !== "";
}

function artifactReference(ref: WorkflowArtifactRef): string {
  if (ref.document_id) return `/viewer/${encodeURIComponent(ref.document_id)}`;
  return ref.fs_path || "";
}

function mediaTypeFor(ref: WorkflowArtifactRef, reference: string): MediaType {
  const mime = (ref.mime_type || "").toLowerCase();
  if (mime.startsWith("image/")) return "image";
  if (mime.startsWith("video/")) return "video";
  if (mime.startsWith("audio/")) return "audio";
  const extension = reference.split(/[?#]/)[0].split(".").pop()?.toLowerCase() || "";
  if (["png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "avif"].includes(extension)) return "image";
  if (["mp4", "webm", "mov", "m4v", "ogv"].includes(extension)) return "video";
  if (["mp3", "wav", "ogg", "m4a", "flac", "aac"].includes(extension)) return "audio";
  return "file";
}

function artifactMediaRef(ref: WorkflowArtifactRef, index: number): MediaRef | null {
  const reference = ref.fs_path || "";
  const canPreview = reference.startsWith("/api/v1/fs/")
    || /^https?:\/\//i.test(reference)
    || reference.startsWith("data:")
    || reference.startsWith("blob:");
  if (!canPreview) return null;
  const type = mediaTypeFor(ref, reference);
  return type === "file" ? null : {
    url: reference,
    documentId: ref.document_id || undefined,
    type,
    name: workflowArtifactLabel(
      ref,
      t("component.workflow_run_history.artifact_number", { count: index + 1 }),
    ),
  };
}

function ArtifactReferences({ refs }: { refs?: WorkflowArtifactRef[] }) {
  const safeRefs = normalizeWorkflowArtifactRefs(refs);
  if (!safeRefs.length) return null;
  return (
    <div className="workflow-run-history-artifacts" aria-label={t("component.workflow_run_history.artifacts")}>
      {safeRefs.map((ref, index) => {
        const reference = artifactReference(ref);
        const media = artifactMediaRef(ref, index);
        const label = workflowArtifactLabel(
          ref,
          t("component.workflow_run_history.artifact_number", { count: index + 1 }),
        );
        return (
          <div className="workflow-run-history-artifact" key={`${reference || ref.name || "artifact"}-${index}`}>
            {reference ? (
              <InlineFileReferenceCard
                reference={reference}
                label={label}
                compact
              />
            ) : (
              <span className="workflow-run-history-artifact-label">
                {label}
              </span>
            )}
            {(ref.mime_type || ref.status) && (
              <span className="workflow-run-history-artifact-meta">
                {[ref.mime_type, ref.status].filter(Boolean).join(" · ")}
              </span>
            )}
            {media && (
              <details className="workflow-run-history-artifact-preview">
                <summary>
                  <IconEye size={12} />
                  {t("component.workflow_run_history.preview")}
                </summary>
                <div className="workflow-run-history-artifact-media">
                  <MediaPreview refItem={media} maxHeight={220} />
                </div>
              </details>
            )}
          </div>
        );
      })}
    </div>
  );
}

function WorkflowSnapshot({ nodes }: { nodes: WorkflowSnapshotNode[] }) {
  if (!nodes.length) return null;
  return (
    <section className="workflow-run-history-snapshot" aria-labelledby="workflow-run-history-snapshot-title">
      <div className="workflow-run-history-section-heading">
        <div>
          <span>{t("component.workflow_run_history.immutable_definition")}</span>
          <h3 id="workflow-run-history-snapshot-title">
            {t("component.workflow_run_history.definition_snapshot")}
          </h3>
        </div>
        <span className="mono">
          {t("component.workflow_run_history.node_count", { count: nodes.length })}
        </span>
      </div>
      <ol className="workflow-run-history-snapshot-list">
        {nodes.map((node) => (
          <li key={node.nodeId}>
            <span className="workflow-run-history-snapshot-order mono">{node.order + 1}</span>
            <div className="workflow-run-history-snapshot-node">
              <header>
                <div>
                  <strong>{formatUserFacingText(node.nodeName)}</strong>
                  <span className="mono">{node.nodeId}</span>
                </div>
                <span className="workflow-run-history-status" data-status={runStatus(node.status)}>
                  <span aria-hidden="true" />
                  {statusLabel(node.status)}
                </span>
              </header>
              <dl>
                <div>
                  <dt>{t("component.workflow_run_history.node_type")}</dt>
                  <dd>{displayNodeType(node.nodeType)}</dd>
                </div>
                <div>
                  <dt>{t("component.workflow_run_history.frozen_targets")}</dt>
                  <dd className="workflow-run-history-snapshot-targets">
                    {node.targets.length ? node.targets.map((target) => (
                      <span className="mono" key={target}>
                        <IconChevronRight size={11} />
                        {target}
                      </span>
                    )) : <span>{t("component.workflow_run_history.no_targets")}</span>}
                  </dd>
                </div>
              </dl>
            </div>
          </li>
        ))}
      </ol>
    </section>
  );
}

function timelineRunView(
  run: WorkflowHistoryRun,
  title: string,
  timeline: WorkflowRunTimelineEntry[],
): WorkflowRunView {
  const nodeById = new Map<string, WorkflowRunTimelineEntry>();
  for (const entry of timeline) nodeById.set(entry.nodeId, entry);
  if (run.current_step_id && !nodeById.has(run.current_step_id)) {
    nodeById.set(run.current_step_id, {
      node_id: run.current_step_id,
      nodeId: run.current_step_id,
      nodeName: run.current_step_id,
      status: run.status,
      legacy: workflowRunIsLegacy(run),
    });
  }
  return {
    id: run.id,
    title,
    status: runStatus(run.status),
    workflowId: run.workflow_id,
    currentNodeId: run.current_step_id,
    attemptNumber: run.attempt_number,
    startedAt: run.started_at,
    completedAt: run.completed_at,
    error: run.error,
    nodes: Array.from(nodeById.values()).map((entry, index) => ({
      id: entry.nodeId,
      name: entry.nodeName,
      type: entry.nodeType,
      order: index,
      status: runStatus(entry.status),
      error: entry.error,
    })),
  };
}

function ValueBlock({ label, value, error = false }: { label: string; value: unknown; error?: boolean }) {
  if (!hasDisplayValue(value)) return null;
  const formatted = error
    ? formatWorkflowError(value, t("component.workflow_run.error_truncated"))
    : formatWorkflowValue(value, t("component.workflow_run.error_truncated"));
  if (!formatted) return null;
  return (
    <details className="workflow-run-history-value-block" open={error}>
      <summary>{label}</summary>
      <pre className="workflow-run-history-value">{formatted}</pre>
    </details>
  );
}

function WorkflowChildRunDetail({ childRunId }: { childRunId: string }) {
  const visible = usePageVisible();
  const childQuery = useQuery({
    queryKey: ["workflow-run-history-child", childRunId],
    queryFn: () => api.workflows.getRun(childRunId),
    enabled: visible,
    refetchInterval: (query) => displayReadInterval(query.state, selectedWorkflowRunRefetchInterval(query.state.data?.status)),
    refetchIntervalInBackground: false,
  });

  if (childQuery.isLoading) {
    return (
      <div className="workflow-run-history-child-state" aria-live="polite">
        <LoadingSpinner size={16} />
        <span className="sr-only">{t("component.workflow_run_history.loading_child")}</span>
      </div>
    );
  }
  if (childQuery.isError || !childQuery.data) {
    return (
      <div className="workflow-run-history-child-state is-error" role="alert">
        {t("component.workflow_run_history.child_load_error")}
      </div>
    );
  }
  const childRun = childQuery.data as WorkflowHistoryRun;
  const childTimeline = buildWorkflowRunTimeline(childRun);
  return (
    <section className="workflow-run-history-child-detail" aria-label={t("component.workflow_run_history.child_run")}>
      <header>
        <div>
          <span>{t("component.workflow_run_history.child_run")}</span>
          <strong className="mono">{childRun.id}</strong>
        </div>
        <span className="workflow-run-history-status" data-status={runStatus(childRun.status)}>
          <span aria-hidden="true" />
          {t(workflowRunStateKey(childRun.status))}
        </span>
      </header>
      <WorkflowTimeline
        run={childRun}
        timeline={childTimeline}
        allowChildExpansion={false}
        expandedChildRunId=""
        onToggleChild={() => {}}
      />
    </section>
  );
}

function WorkflowTimeline({
  run,
  timeline,
  allowChildExpansion,
  expandedChildRunId,
  onToggleChild,
}: {
  run: WorkflowHistoryRun;
  timeline: WorkflowRunTimelineEntry[];
  allowChildExpansion: boolean;
  expandedChildRunId: string;
  onToggleChild: (runId: string) => void;
}) {
  if (!timeline.length) {
    return <p className="workflow-run-history-no-trace">{t("component.workflow_run_history.no_trace")}</p>;
  }
  return (
    <ol className="workflow-run-history-timeline">
      {timeline.map((entry, index) => (
        <li key={`${entry.sequence || index}-${entry.nodeId}-${entry.status}`}>
          <span className="workflow-run-history-sequence mono">{entry.sequence || index + 1}</span>
          <div className="workflow-run-history-transition">
            <header>
              <div className="workflow-run-history-node-heading">
                <strong>{formatUserFacingText(entry.nodeName)}</strong>
                <span>{displayNodeType(entry.nodeType)}</span>
              </div>
              <span className="workflow-run-history-status" data-status={runStatus(entry.status)}>
                <span aria-hidden="true" />
                {statusLabel(entry.status)}
              </span>
            </header>
            <dl className="workflow-run-history-transition-meta">
              {entry.started_at && (
                <div><dt>{t("component.workflow_run_history.started")}</dt><dd className="mono">{formatDateLong(entry.started_at)}</dd></div>
              )}
              {entry.completed_at && (
                <div><dt>{t("component.workflow_run_history.completed")}</dt><dd className="mono">{formatDateLong(entry.completed_at)}</dd></div>
              )}
              {entry.duration_ms != null && (
                <div><dt>{t("component.workflow_run_history.duration")}</dt><dd className="mono">{formatWorkflowDuration(entry.duration_ms)}</dd></div>
              )}
            </dl>
            <div className="workflow-run-history-values">
              <ValueBlock label={t("component.workflow_run_history.input")} value={entry.input_summary} />
              <ValueBlock label={t("component.workflow_run_history.output")} value={entry.output_summary} />
              <ValueBlock label={t("component.workflow_run_history.error")} value={entry.error} error />
            </div>
            <ArtifactReferences refs={entry.artifact_refs} />
            {allowChildExpansion && entry.child_run_ids?.length ? (
              <div className="workflow-run-history-children">
                <span>{t("component.workflow_run_history.child_runs")}</span>
                {entry.child_run_ids.map((childRunId) => {
                  const expanded = childRunId === expandedChildRunId;
                  return (
                    <div key={childRunId}>
                      <button
                        type="button"
                        className="workflow-run-history-child-toggle"
                        aria-expanded={expanded}
                        onClick={() => onToggleChild(childRunId)}
                      >
                        {expanded ? <IconChevronDown size={13} /> : <IconChevronRight size={13} />}
                        <span className="mono">{childRunId}</span>
                      </button>
                      {expanded && (
                        <WorkflowChildRunDetail childRunId={childRunId} />
                      )}
                    </div>
                  );
                })}
              </div>
            ) : null}
          </div>
        </li>
      ))}
    </ol>
  );
}

export default function WorkflowRunDetail({
  runId,
  workspaceId,
  workflow,
  onBack,
  onSelectRun,
  onRequestCancel,
  cancellingRunId,
}: WorkflowRunDetailProps) {
  const visible = usePageVisible();
  const queryClient = useQueryClient();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const nestedRecoveryWasActiveRef = useRef(false);
  const [expandedChildRunId, setExpandedChildRunId] = useState("");
  const detailQuery = useQuery({
    queryKey: ["workflow-run-history-detail", runId],
    queryFn: () => api.workflows.getRun(runId),
    enabled: visible,
    refetchInterval: (query) => displayReadInterval(query.state, selectedWorkflowRunRefetchInterval(query.state.data?.status)),
    refetchIntervalInBackground: false,
  });
  const run = detailQuery.data as WorkflowHistoryRun | undefined;
  const familyQuery = useQuery({
    queryKey: ["workflow-run-history-family", runId],
    queryFn: () => api.workflows.getRunFamily(runId),
    enabled: visible,
    refetchInterval: (query) => {
      const familyRuns = (query.state.data || []) as WorkflowHistoryRun[];
      return displayReadInterval(query.state, workflowRunListRefetchInterval(familyRuns));
    },
    refetchIntervalInBackground: false,
  });
  const relatedRuns = (familyQuery.data || []) as WorkflowHistoryRun[];
  const provisionalFamily = run
    ? groupWorkflowRunFamilies([...relatedRuns, run]).find((candidate) => (
        candidate.runs.some((candidateRun) => candidateRun.id === runId)
      ))
    : undefined;
  const controlRunId = provisionalFamily?.latestRun.id || run?.id || "";
  const latestDetailQuery = useQuery({
    queryKey: ["workflow-run-history-detail", controlRunId],
    queryFn: () => api.workflows.getRun(controlRunId),
    enabled: visible && Boolean(
      run
      && familyQuery.isSuccess
      && controlRunId
      && controlRunId !== run.id
    ),
    refetchInterval: (query) => displayReadInterval(query.state, selectedWorkflowRunRefetchInterval(query.state.data?.status)),
    refetchIntervalInBackground: false,
  });
  const latestDetailedRun = controlRunId === run?.id
    ? run
    : latestDetailQuery.data as WorkflowHistoryRun | undefined;
  const family = run
    ? groupWorkflowRunFamilies([
        ...relatedRuns,
        ...(latestDetailedRun ? [latestDetailedRun] : []),
        run,
      ]).find((candidate) => (
        candidate.runs.some((candidateRun) => candidateRun.id === runId)
      ))
    : undefined;
  const controlRun = latestDetailedRun || family?.latestRun;
  const canControl = controlRun?.capabilities?.can_control === true;
  const controlQuery = useQuery({
    queryKey: ["workflow-run-history-control", controlRunId],
    queryFn: () => api.workflows.getRun(controlRunId, false),
    // The history family can retain a stale running projection after the
    // runner has cancelled an uncertain external effect. Fetch the compact
    // authoritative state before deciding whether a recovery control exists.
    enabled: visible && Boolean(familyQuery.isSuccess && controlRunId && canControl),
    // Follow an active control run at run cadence; a settled one only needs a
    // slow check for nested recovery.
    refetchInterval: (query) => displayReadInterval(
      query.state,
      selectedWorkflowRunRefetchInterval(query.state.data?.status) || 60_000,
    ),
    refetchIntervalInBackground: false,
  });
  const compactRun = controlQuery.data as WorkflowHistoryRun | undefined;
  const detailedControlStatus = controlRun?.status || "";
  // The compact read outranks the detail, so re-read it as soon as the faster
  // detail poll sees the run move on instead of showing a stale status.
  const compactStatus = compactRun?.status || "";
  useEffect(() => {
    if (!controlRunId || !compactStatus || !detailedControlStatus) return;
    if (compactStatus === detailedControlStatus) return;
    void queryClient.invalidateQueries({
      queryKey: ["workflow-run-history-control", controlRunId],
      exact: true,
    });
  }, [compactStatus, controlRunId, detailedControlStatus, queryClient]);
  const controlStatus = compactRun?.status || controlRun?.status || "";
  const canHaveRetry = ["failed", "cancelled", "completed"].includes(controlStatus);
  const canCancel = Boolean(controlRun && canCancelWorkflowRun({
    ...controlRun,
    status: compactRun?.status || controlRun.status,
    business_outcome: compactRun?.business_outcome ?? controlRun.business_outcome,
  }));
  const intervention = compactRun?.intervention?.kind === "workflow_retry"
    ? compactRun.intervention
    : null;

  useEffect(() => {
    if (!compactRun) return;
    if (runIsActive(compactRun)) {
      nestedRecoveryWasActiveRef.current = true;
      return;
    }
    if (!nestedRecoveryWasActiveRef.current) return;
    nestedRecoveryWasActiveRef.current = false;
    void queryClient.invalidateQueries({
      queryKey: ["workflow-run-history-family", runId],
    });
  }, [compactRun, queryClient, runId]);

  useEffect(() => {
    setExpandedChildRunId("");
    nestedRecoveryWasActiveRef.current = false;
  }, [runId]);

  useEffect(() => {
    headingRef.current?.focus();
  }, [run?.id]);

  const retryMutation = useMutation({
    mutationFn: ({
      sourceRun,
      action,
      variables,
    }: {
      sourceRun: WorkflowHistoryRun;
      action?: WorkflowRunAction | null;
      variables?: Record<string, unknown>;
    }) => api.workflows.retryRun(
      sourceRun.id,
      {
        from_step_id: action?.retry_from_step_id
          || sourceRun.retry_from_step_id,
        variables,
        execute: true,
      },
    ),
    onSuccess: (retriedRun: WorkflowHistoryRun, { sourceRun }) => {
      queryClient.invalidateQueries({ queryKey: ["workspace-workflow-runs", workspaceId] });
      queryClient.invalidateQueries({ queryKey: ["workflow-run-history-family"] });
      queryClient.invalidateQueries({
        queryKey: ["workflow-run-history-control", sourceRun.id],
      });
      onSelectRun(retriedRun.id);
    },
  });

  // Chat shows a run as one line; pausing it from there happens here.
  const pauseMutation = useMutation({
    mutationFn: (pausedRunId: string) => api.workflows.pauseRun(pausedRunId),
    onSuccess: (_paused, pausedRunId) => {
      void queryClient.invalidateQueries({ queryKey: ["workflow-run-history-control", pausedRunId] });
      void queryClient.invalidateQueries({ queryKey: ["workflow-run-history-detail"] });
      void queryClient.invalidateQueries({ queryKey: ["workflow-run-history-family"] });
      void queryClient.invalidateQueries({ queryKey: ["workspace-workflow-runs", workspaceId] });
    },
  });

  if (detailQuery.isLoading) {
    return (
      <section className="workflow-run-history-detail is-loading" aria-live="polite">
        <LoadingSpinner size={24} />
        <span className="sr-only">{t("component.workflow_run_history.loading_detail")}</span>
      </section>
    );
  }
  if (detailQuery.isError || !run) {
    return (
      <section className="workflow-run-history-detail is-error" role="alert">
        <IconFlow size={24} />
        <strong>{t("component.workflow_run_history.detail_load_error")}</strong>
        <p>{translateApiError(detailQuery.error, t("component.workflow_run_history.try_again"))}</p>
        <div className="workflow-run-history-error-actions">
          <Button variant="outline" size="sm" onClick={onBack}>
            <IconArrowLeft size={14} />
            {t("component.workflow_run_history.back")}
          </Button>
          <Button size="sm" onClick={() => detailQuery.refetch()}>
            <IconRefresh size={14} />
            {t("component.workflow_run_history.try_again")}
          </Button>
        </div>
      </section>
    );
  }

  if (!family || !controlRun) return null;
  const currentDefinitionNodes = workflow?.steps || [];
  const timeline = buildWorkflowRunTimeline(run, currentDefinitionNodes);
  const snapshotNodes = buildWorkflowSnapshotNodes(run, currentDefinitionNodes);
  const snapshot = run.definition_snapshot || {};
  const legacy = workflowRunIsLegacy(run);
  const legacyLineage = run.lineage_status === "legacy_untrusted_incomplete";
  const workflowName = snapshot.name || run.workflow_name || workflow?.name || run.workflow_id || t("component.workflow_run_history.unknown_workflow");
  const failedEntry = [...timeline].reverse().find((entry) => entry.status === "failed");
  const currentEntry = run.current_step_id
    ? [...timeline].reverse().find((entry) => entry.nodeId === run.current_step_id)
    : undefined;
  const contextEntry = failedEntry || currentEntry;
  const technicalDetails = workflowRunTechnicalDetails(run, t("component.workflow_run.error_truncated"));
  const controlTimeline = controlRun.id === run.id
    ? timeline
    : buildWorkflowRunTimeline(controlRun, currentDefinitionNodes);
  const controlRunView = timelineRunView(controlRun, workflowName, controlTimeline);
  const summaryBlocker = formatWorkflowError(
    family.blocker,
    t("component.workflow_run.error_truncated"),
  );
  const familyStatusPresentation = workflowRunStatusPresentation({
    status: runStatus(compactRun?.status || family.status),
    businessOutcome: compactRun?.business_outcome || family.businessOutcome,
  });
  const familyProgress = workflowRunProgressPercent(family.processedCount, family.totalCount, family.status);
  const interventionSchemaCompatible = Boolean(
    intervention
    && workflowRetrySchemaIsCompatible(intervention.editable_input_schema),
  );
  const visibleIntervention = intervention && interventionSchemaCompatible
    ? { ...intervention, options: (intervention.options || []).filter((option) => option.toLowerCase().startsWith("retry")) }
    : null;
  const directRetryAllowed = Boolean(
    controlQuery.isSuccess
    && canShowDirectWorkflowRetry({
      ...controlRun,
      status: compactRun?.status || controlRun.status,
      retry_from_step_id: compactRun?.retry_from_step_id,
      capabilities: compactRun?.capabilities || controlRun.capabilities,
      superseded: compactRun?.superseded || controlRun.superseded,
    }, Boolean(intervention)),
  );
  const effectReviewRequired = compactRun?.intervention?.kind === "workflow_effect_review"
    && compactRun.intervention.options?.some((option) => option === "review" || option === "review_applied");
  const retryReviewRequired = Boolean(
    controlQuery.isSuccess
    && !visibleIntervention
    && !directRetryAllowed
    && !(compactRun?.superseded || controlRun.superseded)
    && (controlStatus === "failed" || (controlStatus === "cancelled" && effectReviewRequired)),
  );
  const showControlSurface = canControl && canHaveRetry && (
    controlQuery.isLoading
    || controlQuery.isError
    || Boolean(visibleIntervention)
    || directRetryAllowed
    || retryReviewRequired
  );

  return (
    <section className="workflow-run-history-detail" aria-labelledby="workflow-run-history-title">
      <header className="workflow-run-history-detail-header">
        <Button variant="ghost" size="sm" onClick={onBack}>
          <IconArrowLeft size={14} />
          {t("component.workflow_run_history.back")}
        </Button>
        <div>
          <span>{t("component.workflow_run_history.run_detail")}</span>
          <h2 id="workflow-run-history-title" ref={headingRef} tabIndex={-1}>
            {formatUserFacingText(workflowName)}
          </h2>
        </div>
        <div className="workflow-run-history-detail-actions">
          <span className="workflow-run-history-status" data-status={familyStatusPresentation.iconStatus}>
            <span aria-hidden="true" />
            {t(familyStatusPresentation.stateKey)}
          </span>
          {canControl && ["pending", "running"].includes(controlStatus) && (
            <button
              type="button"
              className="workflow-run-history-detail-cancel workflow-run-history-detail-pause"
              title={t("component.workflow_run.action.pause")}
              aria-label={t("component.workflow_run.action.pause")}
              disabled={pauseMutation.isPending || cancellingRunId === controlRun.id}
              onClick={() => pauseMutation.mutate(controlRun.id)}
            >
              {pauseMutation.isPending
                ? <LoadingSpinner size={13} />
                : <IconPause size={13} aria-hidden="true" />}
              <span>{t("component.workflow_run.action.pause_short")}</span>
            </button>
          )}
          {canCancel && (
            <button
              type="button"
              className="workflow-run-history-detail-cancel"
              title={t("component.workflow_run.action.cancel")}
              aria-label={t("component.workflow_run.action.cancel")}
              disabled={cancellingRunId === controlRun.id}
              onClick={() => onRequestCancel(controlRun)}
            >
              {cancellingRunId === controlRun.id
                ? <LoadingSpinner size={13} />
                : <IconStop size={13} aria-hidden="true" />}
              <span>{t("component.workflow_run.action.cancel")}</span>
            </button>
          )}
        </div>
      </header>

      {pauseMutation.isError && (
        <p className="workflow-run-history-control-error" role="alert">
          {translateApiError(pauseMutation.error, t("component.workflow_run.pause_error"))}
        </p>
      )}

      {legacy && (
        <div className="workflow-run-history-legacy" role="status">
          {t("component.workflow_run_history.legacy")}
        </div>
      )}

      {legacyLineage && (
        <div className="workflow-run-history-legacy" role="status">
          {t("component.workflow_run_history.legacy_lineage_untrusted")}
        </div>
      )}

      <section className="workflow-run-history-summary" data-status={familyStatusPresentation.iconStatus}>
        <div className="workflow-run-history-section-heading">
          <div>
            <span>{t("component.workflow_run_history.run_detail")}</span>
            <h3>{t("component.workflow_run_history.execution_summary")}</h3>
          </div>
        </div>
        <dl className="workflow-run-history-summary-metrics">
          <div>
            <dt>{t("component.workflow_run_history.outcome")}</dt>
            <dd>{formatUserFacingLabel(family.businessOutcome || family.status)}</dd>
          </div>
          <div>
            <dt>{t("component.workflow_run_history.attempt")}</dt>
            <dd>{t("component.workflow_run_history.attempts", { count: family.attemptCount })}</dd>
          </div>
          <div>
            <dt>{t("component.workflow_run_history.started")}</dt>
            <dd className="mono">{formatDateLong(family.startedAt)}</dd>
          </div>
          <div>
            <dt>{t("component.workflow_run_history.duration")}</dt>
            <dd className="mono">{formatWorkflowDuration(family.durationMs)}</dd>
          </div>
          <div>
            <dt>{t("component.workflow_run_history.progress")}</dt>
            <dd className="mono">{familyProgress === null ? "—" : `${Math.floor(familyProgress)}%`}</dd>
          </div>
          <div>
            <dt>{t("component.workflow_run_history.artifacts")}</dt>
            <dd>{t("component.workflow_run_history.artifact_count", { count: family.artifactCount || 0 })}</dd>
          </div>
        </dl>
        {summaryBlocker && (
          <div className="workflow-run-history-summary-blocker">
            <span>{t("component.workflow_run_history.blocker")}</span>
            <p>{summaryBlocker}</p>
          </div>
        )}
        <ArtifactReferences refs={family.artifactRefs} />
      </section>

      <PublicationReceiptCards receipts={run.publication_receipts} />

      {(Boolean(contextEntry) || hasDisplayValue(run.error)) && (
        <section className="workflow-run-history-context" data-status={runStatus(run.status)}>
          <div className="workflow-run-history-context-heading">
            <IconClock size={16} />
            <div>
              <span>{failedEntry ? t("component.workflow_run_history.failure_context") : t("component.workflow_run_history.current_context")}</span>
              <strong>{formatUserFacingText(contextEntry?.nodeName || run.current_step_id || t(workflowRunStateKey(run.status)))}</strong>
            </div>
          </div>
          <ValueBlock label={t("component.workflow_run_history.error")} value={contextEntry?.error ?? run.error} error />
          {technicalDetails && (
            <details className="workflow-run-history-value-block">
              <summary>{t("component.workflow_run.technical_details")}</summary>
              <pre className="workflow-run-history-value">{technicalDetails}</pre>
            </details>
          )}
        </section>
      )}

      {canControl && controlRun.status === "paused" && controlRun.resume_action && (
        <section className="workflow-run-history-controls" aria-label={t("component.workflow_run_history.controls")}>
          <WorkflowRunResumeControl runId={controlRun.id} action={controlRun.resume_action} />
        </section>
      )}

      {showControlSurface && (
        <section className="workflow-run-history-controls" aria-label={t("component.workflow_run_history.controls")}>
          {controlQuery.isLoading ? (
            <div className="workflow-run-history-control-state" aria-live="polite">
              <LoadingSpinner size={15} />
              <span className="sr-only">{t("component.workflow_run_history.loading_controls")}</span>
            </div>
          ) : controlQuery.isError ? (
            <p className="workflow-run-history-control-error" role="alert">
              {t("component.workflow_run_history.control_load_error")}
            </p>
          ) : visibleIntervention ? (
            <WorkflowRunIntervention
              run={controlRunView}
              action={visibleIntervention}
              workspaceId={controlRun.workspace_id}
              loading={retryMutation.isPending}
              error={retryMutation.error}
              onResolve={async (_choice, _note, payload) => {
                await retryMutation.mutateAsync({
                  sourceRun: controlRun,
                  action: visibleIntervention,
                  variables: payload?.variables as Record<string, unknown> | undefined,
                });
              }}
            />
          ) : directRetryAllowed ? (
            <div className="workflow-run-history-direct-retry">
              {retryMutation.isError && (
                <p role="alert">{translateApiError(retryMutation.error, t("component.workflow_run_history.retry_error"))}</p>
              )}
              <Button
                size="sm"
                loading={retryMutation.isPending}
                onClick={() => retryMutation.mutate({
                  sourceRun: { ...controlRun, retry_from_step_id: compactRun?.retry_from_step_id },
                })}
              >
                <IconRefresh size={14} />
                {t("component.workflow_run_history.retry")}
              </Button>
            </div>
          ) : retryReviewRequired ? (
            <WorkflowRunRetryControl
              runId={controlRun.id}
              workspaceId={controlRun.workspace_id || ""}
              bindingId={controlRun.binding_id}
              workflowId={controlRun.workflow_id}
              reviewRequired={compactRun?.intervention?.kind === "workflow_effect_review" && compactRun.intervention.options?.includes("review")}
              onRetried={(retried) => onSelectRun(retried.id)}
            />
          ) : null}
        </section>
      )}

      <details className="workflow-run-history-technical">
        <summary>
          <span>
            <IconFlow size={15} />
            {t("component.workflow_run_history.technical_details")}
          </span>
          <span>{t("component.workflow_run_history.transition_count", { count: timeline.length })}</span>
        </summary>
        <div className="workflow-run-history-technical-body">
          <dl className="workflow-run-history-metadata">
            <div><dt>{t("component.workflow_run_history.run_id")}</dt><dd className="mono">{run.id}</dd></div>
            <div><dt>{t("component.workflow_run_history.attempt")}</dt><dd className="mono">{run.attempt_number || 1}</dd></div>
            <div><dt>{t("component.workflow_run_history.trigger")}</dt><dd>{formatUserFacingLabel(run.trigger_source || "manual")}</dd></div>
            <div><dt>{t("component.workflow_run_history.started")}</dt><dd className="mono">{formatDateLong(run.started_at || run.created_at)}</dd></div>
            <div><dt>{t("component.workflow_run_history.duration")}</dt><dd className="mono">{formatWorkflowDuration(workflowRunDurationMs(run))}</dd></div>
            <div><dt>{t("component.workflow_run_history.definition_version")}</dt><dd className="mono">{snapshot.version ?? workflow?.version ?? "--"}</dd></div>
            <div className="workflow-run-history-fingerprint">
              <dt>{t("component.workflow_run_history.fingerprint")}</dt>
              <dd className="mono">{snapshot.fingerprint || run.workflow_definition_fingerprint || "--"}</dd>
            </div>
          </dl>

          {family.runs.length > 1 && (
            <section className="workflow-run-history-attempts" aria-labelledby="workflow-run-history-attempts-title">
              <h3 id="workflow-run-history-attempts-title">{t("component.workflow_run_history.retry_attempts")}</h3>
              <div>
                {family.runs.map((attempt) => (
                  <button
                    type="button"
                    key={attempt.id}
                    disabled={attempt.id === run.id}
                    onClick={() => onSelectRun(attempt.id)}
                  >
                    {t("component.workflow_run_history.attempt_number", { count: attempt.attempt_number || 1 })}
                    <span className="mono">{attempt.id}</span>
                    {attempt.id !== run.id && <IconChevronRight size={12} />}
                  </button>
                ))}
              </div>
            </section>
          )}

          <WorkflowSnapshot nodes={snapshotNodes} />

          <section className="workflow-run-history-trace" aria-labelledby="workflow-run-history-trace-title">
            <div className="workflow-run-history-section-heading">
              <div>
                <span>{t("component.workflow_run_history.timeline")}</span>
                <h3 id="workflow-run-history-trace-title">{t("component.workflow_run_history.execution_trace")}</h3>
              </div>
              <span className="mono">{t("component.workflow_run_history.transition_count", { count: timeline.length })}</span>
            </div>
            <WorkflowTimeline
              run={run}
              timeline={timeline}
              allowChildExpansion
              expandedChildRunId={expandedChildRunId}
              onToggleChild={(childRunId) => setExpandedChildRunId((current) => current === childRunId ? "" : childRunId)}
            />
          </section>
        </div>
      </details>
    </section>
  );
}
