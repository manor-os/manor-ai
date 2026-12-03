/**
 * ApprovalDecisionCard — an open approval, decided where it was asked: in
 * the chat bubble of the message that raised it. Decisions live in the
 * conversation, so every chat surface (Manor chat, the floating chat,
 * Workspace chat) draws an open approval with this one card: what it asks,
 * its material (ApprovalMaterial), one details view, and the shared choices
 * (ApprovalDecisionButtons). A decided approval keeps the chat card's
 * resolved form.
 */
import { useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { IconDocument, IconFlow } from "../icons";
import {
  EditableWorkflowApprovalReview,
  workflowReviewArtifacts,
  workflowReviewIsEditable,
  workflowReviewIsRevisionChoice,
} from "../workflows/WorkflowApprovalReview";
import InlineFileReferenceCard from "../InlineFileReferenceCard";
import { isTikTokPublishApproval, openTikTokPublishReview } from "../workflows/TikTokPublishReview";
import TikTokPostSummary from "../workflows/TikTokPostSummary";
import ApprovalMaterial, {
  approvalHeadline,
  approvalMadeFiles,
  type ApprovalMaterialRequest,
} from "./ApprovalMaterial";
import ApprovalDecisionButtons from "./ApprovalDecisionButtons";
import IconTile from "../ui/IconTile";
import { closeDetail, openDetail } from "../../stores/detail";
import { friendlyApprovalActionLabel } from "../../lib/approvalCopy";
import { approvalChoiceTone } from "../../lib/approvalChoices";
import { t } from "../../lib/i18n";
import { workflowReferencePath } from "../../lib/workflowRoutes";
import { currentApprovalOptions } from "../../lib/approvalOptions";
import { preserveReturnToInHistory } from "../../lib/chatRouteReferences";
import { looksLikeFileReference } from "../../lib/fileReferences";
import Button from "../ui/Button";
import CompactCard from "../ui/CompactCard";
import Textarea from "../ui/Textarea";
import ApprovalSaveRuleAction from "./ApprovalSaveRuleAction";
import {
  ALWAYS_ALLOW_CHOICE,
  orderedOptions,
  recommendationOf,
  recommendationReason,
  type RecommendedQuestion,
} from "../../lib/recommendedOptions";
import { alwaysAllow } from "../../lib/alwaysAllow";
import { useToastStore } from "../../stores/toast";

export interface ApprovalHITLRequest {
  id: string;
  type?: string;
  prompt?: string;
  action?: string;
  capability_id?: string;
  tool?: string;
  workspace?: { id?: string; name?: string };
  paths?: string[];
  content?: unknown;
  args_preview?: unknown;
  operation?: unknown;
  review?: unknown;
  review_title?: string;
  review_read_only?: boolean;
  review_editable_fields?: string[];
  review_revision_field?: string;
  workflow?: {
    id?: string;
    name?: string;
    run_id?: string;
    url?: string;
  };
  node?: { id?: string; name?: string; type?: string };
  workflow_run_id?: string;
  workflow_step_id?: string;
  options?: string[];
  recommendation?: RecommendedQuestion["recommendation"];
  option_details?: RecommendedQuestion["option_details"];
  batch_key?: string;
  resolved?: boolean;
  resolution?: string;
}

type ResolveApproval = (hitlId: string, choice: string, review?: unknown, receipt?: string) => void | Promise<void>;

/** Every open approval in a conversation's messages, oldest first. */
export function openApprovals(messages: Array<{ hitl_requests?: ApprovalHITLRequest[] | null }>): ApprovalHITLRequest[] {
  const seen = new Set<string>();
  return messages.flatMap((message) => message.hitl_requests || []).filter((hitl) => {
    if (hitl.type !== "approval" || hitl.resolved || seen.has(hitl.id)) return false;
    seen.add(hitl.id);
    return true;
  });
}

/** Several open approvals of one kind are one question: all of them, when every
 * open one shares this card's batch. The oldest card carries it, once. */
export function approvalBatch(hitl: ApprovalHITLRequest, open: ApprovalHITLRequest[]): ApprovalHITLRequest[] | null {
  return hitl.batch_key && open.length > 1 && open[0]?.id === hitl.id
    && open.every((item) => item.batch_key === hitl.batch_key) ? open : null;
}

export default function ApprovalDecisionCard({
  hitl: current,
  disabled,
  onResolve,
  sourceAnchorId,
  batch,
}: {
  hitl: ApprovalHITLRequest;
  disabled?: boolean;
  /** ``receipt`` is the choice the card records when it differs from the
   * decision sent: Always allow approves, but the card says "Always". */
  onResolve: ResolveApproval;
  /** The message the card sits in, so a file opened from it returns here. */
  sourceAnchorId?: string;
  /** The open approvals this one can be approved together with (approvalBatch). */
  batch?: ApprovalHITLRequest[] | null;
}) {
  const location = useLocation();
  const navigate = useNavigate();
  // Decided here without a new message yet (Always allow, a saved rule).
  const [completed, setCompleted] = useState(false);
  const [alwaysError, setAlwaysError] = useState("");

  // Made files are their own material: they play or show in the card.
  const hasReview = current.review != null && !hasMadeFiles(current);
  const showsTikTokPost = isTikTokPublishApproval(current) && Boolean(current.review);
  const materialFiles = isTikTokPublishApproval(current) ? [] : approvalMaterialFiles(current);
  const material = approvalMaterialRequest(current);
  const editablePublishReview = isEditablePublishApproval(current);
  const recommendation = recommendationOf(current);
  const options = orderedOptions(currentApprovalOptions(current.options), recommendation);
  const primaryOption = approvalPrimaryOption(options, recommendation);
  const reason = recommendationReason(recommendation);
  const choose = (option: string) => {
    if (workflowReviewIsRevisionChoice(option)) {
      openRevisionRequest(current, onResolve, disabled, option);
      return;
    }
    if (option === ALWAYS_ALLOW_CHOICE) {
      setAlwaysError("");
      alwaysAllow(current.id, () => onResolve(current.id, "approve", undefined, ALWAYS_ALLOW_CHOICE))
        .then(() => setCompleted(true))
        .catch(() => setAlwaysError(t("recommendation.always_error")));
      return;
    }
    onResolve(current.id, option);
  };
  const workflowHref = workflowApprovalHref(current);
  const chromePublication = chromePublicationSummary(current);
  const sourceReturnTo = `${location.pathname}${location.search}${sourceAnchorId ? `#${sourceAnchorId}` : ""}`;

  // The same question the details view asks.
  const { title, detail } = approvalHeadline(material);
  const workflowSubtitle = [current.review_title, current.node?.name]
    .map((value) => String(value || "").trim())
    .filter((value, index, values) => value && values.indexOf(value) === index)
    .join(" · ") || title;
  const locked = disabled || completed;

  const preview = chromePublication?.text || (hasReview ? approvalReviewSummary(current.review) : "");
  return (
    <div
      className="chat-hitl-summary approval-decision-card"
      role="group"
      aria-label={t("component.approval_action_bar.pending_approval")}
    >
      {showsTikTokPost ? (
        <TikTokPostSummary review={current.review} argsPreview={current.args_preview} />
      ) : <>
      <div className="chat-hitl-title">
        {chromePublication
          ? chromePublication.destination
            ? t("component.approval_action_bar.publish_content_to")
              .replace("{destination}", chromePublication.destination)
            : t("component.approval_action_bar.publish_content")
          : title}
      </div>
      {chromePublication?.account && (
        <div className="chat-hitl-description">
          {t("component.approval_action_bar.publish_as").replace("{account}", chromePublication.account)}
        </div>
      )}
      {!chromePublication && detail && <div className="chat-hitl-description">{detail}</div>}
      {preview && <p className="chat-hitl-description">{preview}</p>}
      </>}
      {workflowHref && (
        <CompactCard
          className="approval-action-bar__material-card approval-action-bar__material-card--workflow"
          icon={(
            <IconTile size={34}>
              <IconFlow size={17} />
            </IconTile>
          )}
          title={current.workflow?.name || current.workflow?.id || t("component.workflow_result.workflow")}
          subtitle={workflowSubtitle}
          meta={t("component.workflow_result.workflow")}
          onClick={() => {
            preserveReturnToInHistory(sourceReturnTo);
            navigate(workflowHref, {
              state: {
                returnTo: sourceReturnTo,
                chatReturnTo: sourceReturnTo,
              },
            });
          }}
        />
      )}
      {/* The same material the details view shows in full. */}
      {!showsTikTokPost && <ApprovalMaterial request={material} />}
      {materialFiles.map((file) => (
        <InlineFileReferenceCard
          key={file.key}
          reference={file.reference}
          label={file.label}
          returnTo={sourceReturnTo}
          trustedReference={file.trusted}
          display="card"
          className="approval-action-bar__material-card approval-action-bar__material-card--document"
        />
      ))}
      <button
        type="button"
        className="approval-action-bar__review-link approval-action-bar__view-details"
        onClick={() => openApprovalDetails(current, onResolve, locked)}
      >
        {t("component.approval_action_bar.view_details")}
      </button>
      <div className="approval-action-bar__buttons">
        {isTikTokPublishApproval(current) || editablePublishReview ? (
          // Material to edit first: decide in the details view, where it is edited.
          <Button
            variant="primary"
            size="sm"
            className="approval-action-bar__btn approval-action-bar__btn--approve"
            disabled={locked}
            onClick={() => openApprovalDetails(current, onResolve, locked)}
          >
            {t("component.approval_action_bar.review_and_approve")}
          </Button>
        ) : (
          <ApprovalDecisionButtons
            question={current}
            options={options}
            primaryOption={primaryOption}
            disabled={locked}
            onChoose={choose}
          />
        )}
        {isTikTokPublishApproval(current) && (
          <Button
            variant="outline"
            size="sm"
            className="approval-action-bar__btn"
            disabled={locked}
            onClick={() => onResolve(current.id, "reject")}
          >
            {t("component.approval_action_bar.reject")}
          </Button>
        )}
        {batch && !hasReview && (
          <Button
            variant="outline"
            size="sm"
            className="approval-action-bar__btn"
            disabled={locked}
            onClick={() => batch.forEach((item) => onResolve(item.id, "approve"))}
          >
            {t("recommendation.batch.approve_all")} · {batch.length}
          </Button>
        )}
        {!hasReview && !options.includes(ALWAYS_ALLOW_CHOICE) && <ApprovalSaveRuleAction key={current.id} requestId={current.id} scopeLabel={current.workspace?.name} disabled={locked} onCompleted={() => setCompleted(true)} />}
      </div>
      {(reason || alwaysError) && (
        <p className="chat-hitl-recommendation-reason" role={alwaysError ? "alert" : undefined}>
          {alwaysError || t("recommendation.reason_prefix", { reason })}
        </p>
      )}
    </div>
  );
}

/** The call already made its files (`review.staged`): they are the material to approve. */
function hasMadeFiles(hitl: ApprovalHITLRequest): boolean {
  return approvalMadeFiles(hitl.review).length > 0;
}

/** A review's own files (a Workflow step's deliverables). The request's
 * target paths and made files are drawn by ApprovalMaterial. */
function approvalMaterialFiles(hitl: ApprovalHITLRequest) {
  if (hitl.review == null || hasMadeFiles(hitl)) return [];
  const seen = new Set<string>();
  const files: Array<{ key: string; reference: string; label?: string; trusted?: boolean }> = [];
  workflowReviewArtifacts(hitl.review).forEach((artifact) => {
    const normalized = String(artifact.reference || "").trim();
    if (!normalized || seen.has(normalized)) return;
    const isDocumentId = /^[0-9A-HJKMNP-TV-Z]{26}$/i.test(normalized);
    const isDocumentRoute = /^\/(?:viewer|documents)\//.test(normalized);
    if (!looksLikeFileReference(normalized) && !isDocumentId && !isDocumentRoute) return;
    seen.add(normalized);
    files.push({ key: normalized, reference: normalized, label: artifact.label });
  });
  return files;
}

function truncateMaterialText(value: string): string {
  const normalized = value.replace(/\s+/g, " ").trim();
  return normalized.length > 180 ? `${normalized.slice(0, 177)}…` : normalized;
}

function approvalReviewSummary(value: unknown): string {
  if (typeof value === "string") return truncateMaterialText(value);
  if (Array.isArray(value)) {
    for (const item of value) {
      const summary = approvalReviewSummary(item);
      if (summary) return summary;
    }
    return "";
  }
  if (!value || typeof value !== "object") return "";
  const record = value as Record<string, unknown>;
  const priorityKeys = [
    "title",
    "headline",
    "subject",
    "thesis",
    "summary",
    "message",
    "caption",
    "body",
    "content",
    "text",
  ];
  for (const key of priorityKeys) {
    const summary = approvalReviewSummary(record[key]);
    if (summary) return summary;
  }
  for (const [key, item] of Object.entries(record)) {
    if (["review_artifacts", "artifacts", "files", "outputs"].includes(key)) continue;
    const summary = approvalReviewSummary(item);
    if (summary) return summary;
  }
  return "";
}

function chromePublicationSummary(hitl: ApprovalHITLRequest) {
  if (hitl.action !== "chrome.publication.publish") return null;
  const review = hitl.review && typeof hitl.review === "object" && !Array.isArray(hitl.review)
    ? hitl.review as Record<string, unknown>
    : {};
  let destination = "";
  if (typeof review.destination_url === "string") {
    try {
      const url = new URL(review.destination_url);
      if (url.protocol === "https:" || url.protocol === "http:") {
        destination = url.hostname.replace(/^www\./, "");
      }
    } catch {
      // An invalid URL should not become a misleading publication destination.
    }
  }
  return {
    destination,
    account: typeof review.account === "string" ? review.account.trim() : "",
    text: typeof review.text === "string" ? review.text.trim() : "",
  };
}

function workflowApprovalHref(hitl: ApprovalHITLRequest): string | null {
  const workflowId = hitl.workflow?.id;
  if (!workflowId) return null;
  const runId = hitl.workflow?.run_id || hitl.workflow_run_id;
  return workflowReferencePath({
    workflow_id: workflowId,
    run_id: runId,
    url: hitl.workflow?.url,
  });
}

/** The card's material for the shared approval renderer. */
function approvalMaterialRequest(hitl: ApprovalHITLRequest): ApprovalMaterialRequest {
  return {
    prompt: hitl.prompt,
    action: hitl.action,
    tool: hitl.tool,
    hasWorkspace: Boolean(hitl.workspace?.id || hitl.workspace?.name),
    paths: hitl.paths,
    content: hitl.content,
    argsPreview: hitl.args_preview,
    operation: hitl.operation,
    review: hitl.review,
    reviewTitle: hitl.review_title,
  };
}

/** The recommended choice, else the first approving one, leads. */
function approvalPrimaryOption(options: string[], recommendation: ReturnType<typeof recommendationOf>): string | undefined {
  return recommendation && options.includes(recommendation.option)
    ? recommendation.option
    : options.find((option) => approvalChoiceTone(option) === "approve");
}

/** The one details view of an approval: its material in full, and the same choices as the bar. */
function openApprovalDetails(
  hitl: ApprovalHITLRequest,
  onResolve: ResolveApproval,
  disabled?: boolean,
) {
  if (isTikTokPublishApproval(hitl)) {
    openTikTokPublishReview(hitl.id, {
      disabled,
      onApprove: (review) => onResolve(hitl.id, "approve", review),
      onReject: () => onResolve(hitl.id, "reject"),
    });
    return;
  }
  const editable = isEditablePublishApproval(hitl);
  const revisionField = typeof hitl.review_revision_field === "string"
    ? hitl.review_revision_field
    : "";
  const recommendation = recommendationOf(hitl);
  const options = orderedOptions(currentApprovalOptions(hitl.options), recommendation)
    .filter((choice) => !editable || revisionField || !workflowReviewIsRevisionChoice(choice));
  const material = approvalMaterialRequest(hitl);
  let currentDraft = cloneReviewRecord(hitl.review);
  let currentDraftIsValid = true;
  const resolve = async (choice: string) => {
    if (!editable && workflowReviewIsRevisionChoice(choice)) {
      openRevisionRequest(hitl, onResolve, disabled, choice);
      return;
    }
    if (choice === ALWAYS_ALLOW_CHOICE) {
      // Saved as a rule, then approved — exactly as the bar does it.
      try {
        await alwaysAllow(hitl.id, () => onResolve(hitl.id, "approve", undefined, ALWAYS_ALLOW_CHOICE));
        closeDetail();
      } catch {
        useToastStore.getState().error(t("recommendation.always_error"));
      }
      return;
    }
    const sendsReview = editable && (["approve", "always_approve"].includes(choice) || workflowReviewIsRevisionChoice(choice));
    if (sendsReview && !currentDraftIsValid) return;
    if (workflowReviewIsRevisionChoice(choice) && revisionField && !String(currentDraft[revisionField] ?? "").trim()) return;
    try {
      await onResolve(hitl.id, choice, sendsReview ? currentDraft : undefined);
      closeDetail();
    } catch (error) {
      useToastStore.getState().error(
        error instanceof Error ? error.message : t("lib.api.chat_failed"),
      );
    }
  };
  const { title, detail } = approvalHeadline(material);
  openDetail({
    key: `approval-details:${hitl.id}`,
    icon: (
      <IconTile size={44}>
        <IconFlow size={20} />
      </IconTile>
    ),
    title: hitl.review_title || title,
    subtitle: [hitl.workflow?.name, hitl.node?.name].filter(Boolean).join(" · ") || detail || undefined,
    body: editable ? (
        <EditableWorkflowApprovalReview
          prompt={hitl.prompt}
          review={hitl.review}
          reviewTitle={hitl.review_title}
          disabled={disabled}
          editableFields={hitl.review_editable_fields}
          revisionField={revisionField || undefined}
          onDraftState={(draft, valid) => {
            currentDraft = draft;
            currentDraftIsValid = valid;
          }}
        />
      ) : (
        <div className="chat-hitl-summary">
          <ApprovalMaterial request={material} full />
        </div>
      ),
    actions: (
      <div className="approval-review-actions approval-review-actions--decision">
        <ApprovalDecisionButtons
          question={hitl}
          options={options}
          primaryOption={approvalPrimaryOption(options, recommendation)}
          disabled={disabled}
          onChoose={(choice) => void resolve(choice)}
        />
      </div>
    ),
    width: 680,
  });
}

function isEditablePublishApproval(hitl: ApprovalHITLRequest): boolean {
  // Editorial packets need the same edit-in-place review as a final publish
  // packet. Requiring a separate "revise" branch makes the operator leave
  // the material they are judging and start another run for a typo.
  return hitl.review_read_only !== true && workflowReviewIsEditable(hitl.review);
}

function cloneReviewRecord(review: unknown): Record<string, unknown> {
  try {
    return JSON.parse(JSON.stringify(review)) as Record<string, unknown>;
  } catch {
    return {};
  }
}

function openRevisionRequest(
  hitl: ApprovalHITLRequest,
  onResolve: ResolveApproval,
  disabled?: boolean,
  choice = "revise",
) {
  openDetail({
    key: `approval-revision:${hitl.id}`,
    icon: (
      <IconTile size={44}>
        <IconDocument size={20} />
      </IconTile>
    ),
    title: t("component.approval_action_bar.request_changes_title"),
    subtitle: friendlyApprovalActionLabel(hitl.action || hitl.capability_id || hitl.tool),
    body: (
      <RevisionRequestForm
        hitl={hitl}
        choice={choice}
        onResolve={onResolve}
        disabled={disabled}
      />
    ),
    width: 560,
  });
}

function RevisionRequestForm({
  hitl,
  choice,
  onResolve,
  disabled,
}: {
  hitl: ApprovalHITLRequest;
  choice: string;
  onResolve: ResolveApproval;
  disabled?: boolean;
}) {
  const [revisionRequest, setRevisionRequest] = useState("");
  const submit = () => {
    const value = revisionRequest.trim();
    if (!value || disabled) return;
    closeDetail();
    onResolve(hitl.id, choice, { revision_request: value });
  };
  return (
    <div className="approval-revision-request">
      <p className="approval-revision-request__description">
        {t("component.approval_action_bar.request_changes_description")}
      </p>
      <Textarea
        label={t("component.approval_action_bar.revision_instructions")}
        ariaLabel={t("component.approval_action_bar.revision_instructions")}
        value={revisionRequest}
        onChange={(event) => setRevisionRequest(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
            event.preventDefault();
            submit();
          }
        }}
        placeholder={t("component.approval_action_bar.revision_placeholder")}
        rows={5}
        disabled={disabled}
        className="approval-revision-request__field"
      />
      <div className="approval-review-actions">
        <button
          type="button"
          className="approval-review-action"
          onClick={closeDetail}
        >
          {t("component.approval_action_bar.cancel")}
        </button>
        <button
          type="button"
          className="approval-review-action approval-review-action--primary"
          onClick={submit}
          disabled={disabled || !revisionRequest.trim()}
        >
          {t("component.approval_action_bar.submit_revision")}
        </button>
      </div>
    </div>
  );
}
