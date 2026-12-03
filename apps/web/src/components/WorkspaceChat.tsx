import ApprovalModeTrigger from "./approvals/ApprovalModeTrigger";
import { publishedSitesFromAttachments } from "../lib/publishedSites";
/**
 * WorkspaceChat — interactive group chat for workspace operations.
 *
 * Default: unadorned messages go to Manor AI with the current workspace scope.
 * Channel bindings do not choose the operator chat's identity.
 * @mention: type "@" to open agent picker dropdown, routes message to that agent.
 * Also displays workspace events: proposals, agent updates, step events, goal alerts.
 */
import { ALWAYS_ALLOW_CHOICE, FOCUS_COMPOSER_EVENT, type FocusComposerDetail } from "../lib/recommendedOptions";
import MessageQuestionOptions from "./ui/MessageQuestionOptions";
import PendingBatchQuestion, { collectPendingBatches, type BatchGroup } from "./ui/PendingBatchQuestion";
import { Fragment, useState, useEffect, useLayoutEffect, useRef, useCallback, useMemo, type CSSProperties } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { skillListQueryOptions, useCatalogScope } from "../lib/catalogQueries";
import { Link, useLocation, useNavigate } from "react-router-dom";
import {
  ApiError,
  api,
  type WorkspaceAgentMapping,
  type WorkspaceChatEntrypoint,
  type WorkspaceAppAction,
  type WorkspaceAppDisplayMode,
  type WorkspaceLedgerOverview,
} from "../lib/api";
import { invalidateAgentInitiativeQueries } from "../lib/agentInitiativeInvalidation";
import { invalidateKnowledgeQueries } from "../lib/knowledgeInvalidation";
import { busyReadRetry, busyReadRetryDelay, displayReadInterval, setupReadInterval } from "../lib/readRefreshPolicy";
import { WORKSPACE_CHAT_PAGE_SIZE, workspaceChatMessagesQuery } from "../lib/workspaceChatMessages";
import { isPageVisible, usePageVisible } from "../lib/usePageVisible";
import { uploadPendingInputFiles } from "../lib/pendingInputUploads";
import type { WorkflowDocumentRef } from "../lib/workflowRunInputs";
import {
  createKeyedTrailingScheduler,
  workspaceRealtimeRefreshPlan,
  WORKFLOW_RUN_EVENT_COALESCE_MS,
} from "../lib/workspaceLiveRefresh";
import {
  manualSkillReferences,
  resolveManualSkillReferenceIds,
} from "../lib/manualSkillRefs";
import { MANOR_AGENT_NAME } from "../lib/constants";
import type { Workspace, WorkspaceStaff, Agent } from "../lib/types";
import { canManageWorkspace } from "../lib/permissions";
import { useWebSocket } from "../lib/websocket";
import { useAuthStore } from "../stores/auth";
import { useDisplayPreferences } from "../stores/displayPreferences";
import { useToastStore } from "../stores/toast";
import { t } from "../lib/i18n";
import { useChatAutoFollow } from "../lib/useChatAutoFollow";
import { usePendingActionHighlight } from "../lib/usePendingActionHighlight";
import { useWorkspaceAttentionSeen } from "../lib/useWorkspaceAttentionSeen";
import { openDetail, closeDetail, useDetailStore } from "../stores/detail";
import { openAgentEditModal } from "../stores/agentEditModal";
import ChatMarkdown from "./ChatMarkdown";
import {
  ArtifactSummaryCards,
  OutputPanel,
  artifactDedupKey,
  chatModeTemplateSamples,
  deriveMessageArtifacts,
  filterMessageArtifactsAlreadyRepresented,
  type OutputArtifact,
} from "./EmbeddedChat";
import {
  chatMessageReferencesFromAttachments,
  parseUserMessageDisplay,
} from "./ChatMessageDisplay";
import AssistantReplyResults from "./chat/AssistantReplyResults";
import { PreviewsStartFolded } from "./ChatFilePreview";
import { workspaceResultStartsFolded } from "../lib/resultFiles";
import {
  WorkspaceSimulationChip,
  WorkspaceSimulationComposerNotice,
  WorkspaceSimulationCompletion,
  WorkspaceSimulationStatus,
  useWorkspaceSimulationRuntime,
} from "./WorkspaceSimulationRuntime";
import PromoteWorkspaceModal from "./blueprints/PromoteWorkspaceModal";
import AssistantMessageBlocks, {
  assistantPendingActionKindForMessage,
} from "./AssistantMessageBlocks";
import CollapsibleSentMessage from "./chat/CollapsibleSentMessage";
import ChatMessageActions, {
  chatMessageActionText,
  displayContentForAssistantMessage,
  isRetryableAssistantMessage,
  type ChatMessageFeedbackRating,
} from "./chat/ChatMessageActions";
import useChatMessageFeedback from "./chat/useChatMessageFeedback";
import { chatFeedbackSubjectKey } from "../lib/chat-feedback-queue.mjs";
import ChatTimestamp, { chatDayKey, formatChatDayLabel, formatChatTime } from "./chat/ChatTimestamp";
import ConversationInitiativesButton from "./agents/ConversationInitiativesButton";
import ChatScrollRail, {
  type ChatScrollRailMarker,
} from "./chat/ChatScrollRail";
import {
  buildChatScrollRailTurnMarkers,
  type ChatScrollRailTurnSource,
} from "./chat/chatScrollRailTurns";
import ManorAvatar from "./ui/ManorAvatar";
import AgentActivityOrb, { inferAgentActivity } from "./ui/AgentActivityOrb";
import { agentAvatarSeed } from "./ui/AgentAvatar";
import UserAvatar from "./ui/UserAvatar";
import WorkspaceIconTile from "./ui/WorkspaceIcon";
import WorkspaceConnectionNotice from "./workspaces/WorkspaceConnectionNotice";
import WorkspaceAppView, { workspaceAppHasContent } from "./workspaces/WorkspaceAppView";
import FeatureDiscoveryHint, { FeatureDiscoveryBadge } from "./ui/FeatureDiscoveryHint";
import useFeatureDiscovery from "./useFeatureDiscovery";
import { FEATURE_DISCOVERIES } from "../lib/featureDiscovery";
import BlueprintGuideDialog, { workspaceUsageGuide } from "./blueprints/BlueprintGuideDialog";
import WorkspaceStatsQuickAccess from "./workspaces/WorkspaceStatsQuickAccess";
import WorkspaceLedgerConfigurationDialog from "./workspaces/WorkspaceLedgerConfigurationDialog";
import ChatActionCard, { ApprovalSummary } from "./ui/ChatActionCard";
import ApprovalDecisionCard, { type ApprovalHITLRequest } from "./approvals/ApprovalDecisionCard";
import { CardReplyContext } from "./ui/cardReplyContext";
import { isErrorHitlCard, structuredApprovalCopy } from "../lib/approvalCopy";
import { PendingActionKind } from "../lib/pendingActionKinds";
import ToolCallList from "./ui/ToolCallList";
import LoadingSpinner from "./ui/LoadingSpinner";
import Button from "./ui/Button";
import { isTikTokPublishApproval, openTikTokPublishReview } from "./workflows/TikTokPublishReview";
import TikTokPostSummary from "./workflows/TikTokPostSummary";
import RecommendedOptions from "./ui/RecommendedOptions";
import AnchoredPopover from "./ui/AnchoredPopover";
import ConfirmDialog from "./ui/ConfirmDialog";
import Input from "./ui/Input";
import Tooltip from "./ui/Tooltip";
import { ChatMessagesSkeleton, SkeletonLine } from "./ui/Skeleton";
import ResizablePaneGroup from "./ui/ResizablePaneGroup";
import ChatInputFooter, {
  manualSkillLabel,
  stripManualSkillTokens,
  stripWorkflowInvokeToken,
  workflowInvokeMessage,
  type AttachedItem,
  type ChatComposerSendContext,
  type ManualSkillItem,
  type MentionOption,
  type WorkflowInvokeItem,
} from "./ChatInputFooter";
import ChatModeToolbar from "./ChatModeToolbar";
import ChatModeTemplateGallery from "./ChatModeTemplateGallery";
import { prepareTemplateRemix } from "./templateRemix";
import type { ChatBoxMode } from "./ChatModeSelector";
import {
  getDefaultChatModePayload,
  getChatModeInputPlaceholder,
  type ChatModePayload,
} from "./ChatModeBriefPanel";
import { workflowRunIdForMessage } from "./workflows/WorkspaceWorkflowRunHost";
import { workflowRunPath } from "../lib/workflowRoutes";
import { usePreviewFeatureAccess } from "../lib/previewFeatureAccess";
import { preserveReturnToInHistory } from "../lib/chatRouteReferences";
import {
  applyWorkflowProgress,
  foldWorkflowRunRows,
  hasOwnBubble,
  WORKFLOW_WAIT_ACTION_KINDS,
  workflowRunRowRevisable,
  type WorkflowRunRow,
  type WorkflowRunRowRevisableRun,
} from "../lib/workspaceWorkflowRunRows";
import { workspaceAppRunEntryKey } from "../lib/workspaceAppRunEntry";
import {
  workflowRunStatusPresentation,
  type WorkflowRunAction,
  type WorkflowRunStatus,
} from "./workflows/workflowRunDisplay";
import WorkflowReviewChatCard from "./workflows/WorkflowReviewChatCard";
import {
  IconChatBubble,
  IconCheck,
  IconClose,
  IconEdit,
  IconFlow,
  IconHelp,
  IconPause,
  IconPlay,
  IconPlus,
  IconRefresh,
  IconReply,
  IconTrash,
  IconUsers,
  IconWarning,
} from "./icons";
import {
  runtimeWaitPresentation,
  formatByokProviderErrorMessage,
  formatFilePermissionErrorMessage,
  isRedundantApprovalResolutionReceipt,
  nextTypewriterSlice,
  pendingHITLIds,
  parseToolCalls,
  TYPEWRITER_TICK_MS,
  LLM_CONFIGURATION_ERROR_MESSAGE,
  type ChatMessage,
  type ResponseSurfaceSubmissionReceipt,
  type ResponseSurfaceSubmissionResult,
  type SubAgentEvent,
  type ToolCall,
} from "../lib/chatStream";
import type { AssistantBlock } from "../lib/chatStream";
import { joinReplyProcesses } from "../lib/assistantProcessPresentation";
import { hasNewerNonGreetingMessage } from "../lib/agentGreetingPlayback";
import {
  collectResponseSurfaceSubmissionFailureMessageIds,
  collectResponseSurfaceSubmissionReceipts,
  isResponseSurfaceSubmissionMessage,
  rollbackResponseSurfaceSubmissionMessages,
  settleResponseSurfaceSubmissionFailure,
  responseSurfaceSubmissionMessage,
  responseSurfaceSubmissionMeta,
} from "../lib/responseSurface";
import {
  ChatStreamCompletionStatus,
  recoverRuntimeChatSession,
  useChatStreamStore,
} from "../stores/chatStream";
import { answerRuntimeHumanInput, decideRuntimeApproval, parkedApprovalDecision, parkedOnApproval } from "../stores/chatStream";
import { RuntimeHumanInputCard } from "./ui/RuntimeHumanInputCard";
import {
  formatUserFacingStructuredText,
  formatUserFacingText,
} from "../lib/taskDisplay";
import { relativeTime } from "../lib/format";
import { hasActiveWorkspaceChatStream } from "../lib/workspaceChatStream";
import Chip from "./ui/Chip";
import StatusBadge from "./ui/StatusBadge";
import { repeatsWorkspaceLifecycle, type WorkspaceMessageKind } from "../lib/workspaceMessageKinds";
import {
  proposalApprovalView,
  proposalApprovedRowIds,
  proposalBasisView,
  proposalImpactExplainer,
  proposalImpactLabel,
  proposalPriorityLabel,
  proposalTaskEntries,
} from "../lib/proposalDisplay";
import {
  INSERT_CHAT_COMPOSER_EVENT,
  type InsertChatComposerDetail,
} from "../lib/selectionActions";

/* ── Types ── */

function maybeLocalCodingRunNoticeForTools(_tools: ToolCall[]): string | null {
  return null;
}

interface WsMessage {
  id: string;
  conversation_id: string;
  created_at: string;
  updated_at?: string | null;
  body: string | null;
  tool_calls?: any;
  assistant_blocks?: any[] | null;
  message_kind: WorkspaceMessageKind;
  author_kind: string;
  author_user_id?: string | null;
  author_user_name?: string | null;
  author_user_email?: string | null;
  author_user_avatar_url?: string | null;
  author_subscription_id: string | null;
  refs: { type: string; id: string; title?: string; name?: string; status?: string; priority?: number }[] | null;
  attachments: any;
  meta: Record<string, any> | null;
  pending_action: { kind: string; [k: string]: any } | null;
  /** Tool-call HITL cards (the `__hitl__` envelope channel), read from
   *  `messages.metadata`. Separate from `pending_action`, which the
   *  governance/step gate writes — a gated tool call only ever lands here,
   *  and resolving one means replying into the chat stream, not POSTing to
   *  `/messages/{id}/resolve`. Same field name and shape as the main-chat
   *  `Message` type in lib/types.ts. */
  hitl_requests?: Record<string, any>[] | null;
  resolved_at: string | null;
  resolution: {
    choice: string;
    note?: string;
    payload?: Record<string, any>;
  } | null;
  resolved_by_user_id?: string | null;
  resolved_by_user_name?: string | null;
  resolved_by_user_email?: string | null;
  resolved_by_user_avatar_url?: string | null;
}

function workspaceMessageAuthorUserId(msg: WsMessage): string | null {
  const value = msg.author_user_id || msg.meta?.author_user_id;
  return typeof value === "string" && value.trim() ? value : null;
}

function isCurrentWorkspaceUserMessage(msg: WsMessage, currentUserId?: string | null): boolean {
  return msg.author_kind === "user"
    && Boolean(currentUserId)
    && workspaceMessageAuthorUserId(msg) === currentUserId;
}

enum ChatFeedbackTargetKind {
  RESPONSE = "response",
  TASK_COMPLETION = "task_completion",
  PLAN_COMPLETION = "plan_completion",
  NONE = "none",
}

type WorkspaceLifecycleAction = "start" | "pause";

interface AgentInfo {
  id: string;
  name: string;
  avatar_url?: string;
  avatar_seed?: string;
}

interface TaskSessionPresentation {
  hostName: string;
  hostAvatarUrl?: string | null;
  hostAvailable?: boolean;
  objective?: string;
  phases?: string[];
}

interface WorkspaceChatProps {
  workspaceId: string;
  workspace?: Workspace;
  workspaceName?: string;
  workspaceCoverUrl?: string;
  threadRef?: { kind: "task" | "plan" | "goal"; id: string };
  agentMappings?: WorkspaceAgentMapping[];
  taskSession?: TaskSessionPresentation;
  /** Opens with this layout instead of the remembered one (the trial frame's Chat opens the composer). */
  initialAppDisplay?: WorkspaceAppDisplayMode;
}

interface WorkspaceAutonomyGoal {
  id: string;
  title?: string | null;
}

interface WorkspaceAutonomyGoalEditor {
  id: string | null;
  title: string;
}

type WorkspaceAutonomyGoalEditorOrigin =
  | { kind: "add" }
  | { kind: "edit"; goalId: string };

/* ── Helpers ── */

const WORKSPACE_APP_DISPLAY_KEY = "workspace-chat-app-display";
const workspaceAppDisplayKey = (workspaceId: string) => `${WORKSPACE_APP_DISPLAY_KEY}:${workspaceId}`;

function asAppDisplay(value: unknown): WorkspaceAppDisplayMode | null {
  return value === "app" || value === "chat" || value === "split" ? value : null;
}

/** The viewer's own choice for this Workspace, then the view its App opens as, then the last choice anywhere. */
function readWorkspaceAppDisplay(workspaceId: string, openAs: unknown): WorkspaceAppDisplayMode {
  try {
    const chosen = asAppDisplay(window.localStorage.getItem(workspaceAppDisplayKey(workspaceId)));
    if (chosen) return chosen;
  } catch {
    // Without browser storage the Workspace opens the way its App is set to open.
  }
  const configured = asAppDisplay(openAs);
  if (configured) return configured;
  try {
    return asAppDisplay(window.localStorage.getItem(WORKSPACE_APP_DISPLAY_KEY)) ?? "split";
  } catch {
    return "split";
  }
}

function hasChosenWorkspaceAppDisplay(workspaceId: string): boolean {
  try {
    return Boolean(asAppDisplay(window.localStorage.getItem(workspaceAppDisplayKey(workspaceId))));
  } catch {
    return false;
  }
}

const AGENT_COLORS = [
  "#6d6fb2",
  "#5a8ea6",
  "#9079c2",
  "#cf9b44",
  "#4f9c84",
  "#c96a98",
  "#d65f59",
];
function agentColor(name: string) {
  return AGENT_COLORS[
    (name || "").split("").reduce((a, c) => a + c.charCodeAt(0), 0) %
      AGENT_COLORS.length
  ];
}

function stripWorkspaceAgentMention(value: string, agentName: string) {
  const token = `@${agentName}`.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return value
    .replace(new RegExp(`(^|\\s)${token}(?=\\s|$)`, "u"), "$1")
    .replace(/[ \t]{2,}/g, " ")
    .replace(/[ \t]+\n/g, "\n")
    .trim();
}

const WORKSPACE_FILE_ARTIFACT_KINDS = new Set<OutputArtifact["kind"]>([
  "presentation",
  "document",
  "pdf",
  "spreadsheet",
  "diagram",
  "code",
  "file",
  "image",
  "video",
  "audio",
  "page",
]);

function workspaceFileArtifacts(
  message: ChatMessage,
  streaming: boolean,
): OutputArtifact[] {
  return deriveMessageArtifacts(message, streaming).filter((artifact) =>
    WORKSPACE_FILE_ARTIFACT_KINDS.has(artifact.kind),
  );
}

function isGovernanceApprovalMessage(msg: WsMessage) {
  // An `error` card rides the same pending_action kind but is not a policy
  // pause — nothing about it came from the workspace rules, so it must not be
  // attributed to them.
  return (
    msg.pending_action?.kind === PendingActionKind.GOVERNANCE_APPROVAL
    && !isErrorHitlCard(msg.pending_action?.hitl_type)
  );
}

function systemSenderName(msg: WsMessage) {
  if (isGovernanceApprovalMessage(msg)) {
    return t("component.workspace_chat.workspace_rules");
  }
  return MANOR_AGENT_NAME;
}

const WORKSPACE_CHAT_DRAFT_PREFIX = "manor_workspace_chat_draft:";
const WORKSPACE_CHAT_LOAD_OLDER_WITHIN_PX = 400;
const STRATEGIST_ACTIVITY_RECONCILE_MS = 3_000;
const STRATEGIST_ACTIVITY_RECONCILE_TIMEOUT_MS = 10_000;
const STRATEGIST_ACTIVITY_RECONCILE_MAX_DELAY_MS = 30_000;
const STRATEGIST_ACTIVITY_RECONCILE_MAX_MS = 11 * 60 * 1_000;
const AGENT_GREETING_PLAYBACK_PREFIX = "manor_workspace_agent_greetings_played:";
const AGENT_GREETING_FRESH_WORKSPACE_WINDOW_MS = 30 * 60 * 1000;
const AGENT_GREETING_BETWEEN_MESSAGE_DELAY_MS = 280;

interface AgentGreetingPlayback {
  messageIds: string[];
  activeIndex: number;
  visibleCharacters: number;
  expectedTotal: number;
}

function isAgentGreetingMessage(message: WsMessage) {
  return message.meta?.agent_greeting === true;
}

function agentGreetingSequence(message: WsMessage) {
  const value = Number(message.meta?.agent_greeting_sequence);
  return Number.isFinite(value) ? value : Number.MAX_SAFE_INTEGER;
}

function agentGreetingPlaybackKey(workspaceId: string) {
  return `${AGENT_GREETING_PLAYBACK_PREFIX}${workspaceId}`;
}

function hasAgentGreetingPlaybackCompleted(workspaceId: string) {
  try {
    return window.localStorage.getItem(agentGreetingPlaybackKey(workspaceId)) === "1";
  } catch {
    return false;
  }
}

function playedAgentGreetingMessageIds(workspaceId: string) {
  try {
    const stored = window.localStorage.getItem(agentGreetingPlaybackKey(workspaceId));
    if (!stored || stored === "1") return new Set<string>();
    const parsed = JSON.parse(stored);
    const messageIds = Array.isArray(parsed?.message_ids) ? parsed.message_ids : [];
    return new Set(messageIds.filter((value: unknown) => typeof value === "string"));
  } catch {
    return new Set<string>();
  }
}

function hasAgentGreetingMessagePlayed(workspaceId: string, messageId: string) {
  return playedAgentGreetingMessageIds(workspaceId).has(messageId);
}

function markAgentGreetingMessagePlayed(
  workspaceId: string,
  messageId: string,
  expectedTotal: number,
) {
  try {
    if (hasAgentGreetingPlaybackCompleted(workspaceId)) return;
    const messageIds = playedAgentGreetingMessageIds(workspaceId);
    messageIds.add(messageId);
    window.localStorage.setItem(
      agentGreetingPlaybackKey(workspaceId),
      expectedTotal > 0 && messageIds.size >= expectedTotal
        ? "1"
        : JSON.stringify({ message_ids: Array.from(messageIds) }),
    );
  } catch {
    // Storage restrictions should not break workspace chat rendering.
  }
}

function isFreshWorkspaceForAgentGreetings(createdAt?: string) {
  if (!createdAt) return false;
  const timestamp = Date.parse(createdAt);
  if (!Number.isFinite(timestamp)) return false;
  const age = Date.now() - timestamp;
  return age >= -60_000 && age <= AGENT_GREETING_FRESH_WORKSPACE_WINDOW_MS;
}

function prefersReducedMotion() {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true;
}

function workspaceChatDraftKey(workspaceId: string) {
  return `${WORKSPACE_CHAT_DRAFT_PREFIX}${workspaceId}`;
}

function loadWorkspaceChatDraft(workspaceId: string) {
  try {
    return (
      window.sessionStorage.getItem(workspaceChatDraftKey(workspaceId)) || ""
    );
  } catch {
    return "";
  }
}

function saveWorkspaceChatDraft(workspaceId: string, value: string) {
  try {
    const key = workspaceChatDraftKey(workspaceId);
    if (value) window.sessionStorage.setItem(key, value);
    else window.sessionStorage.removeItem(key);
  } catch {
    // Private browsing/storage restrictions should not break chat input.
  }
}

function isStrategistActivityTerminalState(state: unknown) {
  return state === "completed" || state === "skipped" || state === "failed";
}

function canApplyStrategistActivityState(
  currentState: unknown,
  nextState: unknown,
) {
  if (!isStrategistActivityTerminalState(currentState)) return true;
  return (
    currentState === nextState ||
    (currentState === "skipped" && nextState === "failed")
  );
}

function strategistActivityReconciliationStopped(activity: unknown) {
  return Boolean(
    activity &&
      typeof activity === "object" &&
      typeof (activity as Record<string, any>).reconciliation_stopped_at ===
        "string",
  );
}

function mergeWorkspaceMessages(existing: WsMessage[], incoming: WsMessage[]) {
  const byId = new Map<string, WsMessage>();
  existing.forEach((message) => {
    if (message.id) byId.set(message.id, message);
  });
  incoming.forEach((message) => {
    if (!message.id) return;
    const current = byId.get(message.id);
    const currentActivity = current?.meta?.strategist_activity;
    const nextActivity = message.meta?.strategist_activity;
    const preserveReconciliationStop = Boolean(
      currentActivity?.state === "running" &&
        nextActivity?.state === "running" &&
        strategistActivityReconciliationStopped(currentActivity),
    );
    const nextMessage = preserveReconciliationStop
      ? {
          ...message,
          meta: {
            ...(message.meta || {}),
            strategist_activity: {
              ...nextActivity,
              reconciliation_stopped_at:
                currentActivity.reconciliation_stopped_at,
            },
          },
        }
      : message;
    if (
      current &&
      !canApplyStrategistActivityState(
        currentActivity?.state,
        nextActivity?.state,
      )
    ) {
      byId.set(message.id, {
        ...message,
        meta: {
          ...(message.meta || {}),
          strategist_activity: currentActivity,
        },
      });
      return;
    }
    // An answered card stays answered: a copy fetched before the answer (the
    // attention lookup, a page read racing the resolve) must not reopen it.
    byId.set(message.id, current?.resolved_at && !nextMessage.resolved_at
      ? { ...nextMessage, resolved_at: current.resolved_at, resolution: current.resolution }
      : nextMessage);
  });
  return Array.from(byId.values());
}

function applyStrategistActivityTransition(
  messages: WsMessage[],
  messageId: string,
  activity: Record<string, any>,
) {
  let changed = false;
  const next = messages.map((message) => {
    if (message.id !== messageId) return message;
    const currentState = message.meta?.strategist_activity?.state;
    if (!canApplyStrategistActivityState(currentState, activity.state)) {
      return message;
    }
    changed = true;
    const nextActivity = {
      ...(message.meta?.strategist_activity || {}),
      ...activity,
    };
    if (isStrategistActivityTerminalState(nextActivity.state)) {
      delete nextActivity.reconciliation_stopped_at;
    }
    return {
      ...message,
      meta: {
        ...(message.meta || {}),
        strategist_activity: nextActivity,
      },
    };
  });
  return changed ? next : messages;
}

function createWorkspaceLifecycleActivityMessage(
  workspaceId: string,
  conversationId: string | undefined,
  body: string,
  phase: "starting" | "pausing" | "completed" | "failed",
  action: WorkspaceLifecycleAction,
  id?: string,
): WsMessage {
  const createdAt = new Date().toISOString();
  return {
    id: id || `local-workspace-lifecycle-${workspaceId}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    conversation_id: conversationId || "",
    created_at: createdAt,
    updated_at: createdAt,
    body,
    message_kind: "strategist_activity",
    author_kind: "system",
    author_user_id: null,
    author_user_name: null,
    author_user_email: null,
    author_user_avatar_url: null,
    author_subscription_id: null,
    refs: null,
    attachments: [],
    tool_calls: null,
    assistant_blocks: null,
    meta: {
      workspace_lifecycle: true,
      workspace_lifecycle_phase: phase,
      workspace_lifecycle_action: action,
    },
    pending_action: null,
    hitl_requests: null,
    resolved_at: null,
    resolution: null,
  };
}

/** Mark locally-remembered open action cards closed when an authoritative
 *  page omits them. `mergeWorkspaceMessages` is a union — it can update a
 *  card only if the server hands it back, and an answered card leaves the
 *  pinned set instead of returning marked resolved. Callers must only pass a
 *  page the server flagged as carrying the complete open set. */
function closeActionsMissingFrom(existing: WsMessage[], authoritative: WsMessage[]) {
  const present = new Set(authoritative.map((m) => m.id));
  let changed = false;
  const next = existing.map((msg) => {
    if (!isOpenPendingAction(msg) || present.has(msg.id)) return msg;
    changed = true;
    return { ...msg, resolved_at: new Date().toISOString() };
  });
  return changed ? next : existing;
}

/* ── Local streaming message ── */
type WorkspaceLocalMsg = ChatMessage & {
  id?: string;
  agentName?: string;
  agentColor?: string;
};

function delegatedAgentRunsFromMeta(meta: Record<string, any> | null) {
  const runs = meta?.sub_agent_events;
  return Array.isArray(runs)
    ? runs.filter((run): run is SubAgentEvent => Boolean(run && typeof run === "object"))
    : [];
}

const LOCAL_MESSAGE_DEDUPE_WINDOW_MS = 2 * 60 * 1000;

function normalizeMessageText(value: string | null | undefined) {
  return (value || "").replace(/\s+/g, " ").trim();
}

function compactWorkspaceRailText(value: unknown) {
  const raw =
    typeof value === "string"
      ? value
      : value == null
        ? ""
        : JSON.stringify(value);
  return raw
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[#>*_~]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function workspaceRailPreviewFromText(value: unknown, fallbackTitle: string) {
  const compact = compactWorkspaceRailText(value);
  if (!compact) return { title: fallbackTitle, excerpt: "" };
  const titleLength = compact.length > 58 ? 58 : compact.length;
  const title =
    compact.length > titleLength
      ? `${compact.slice(0, titleLength).trim()}...`
      : compact;
  const excerptSource =
    compact.length > titleLength ? compact.slice(titleLength).trim() : compact;
  const excerpt =
    excerptSource.length > 150
      ? `${excerptSource.slice(0, 150).trim()}...`
      : excerptSource;
  return { title, excerpt };
}

function messageTimestampMs(value: string | null | undefined) {
  const parsed = Date.parse(value || "");
  return Number.isFinite(parsed) ? parsed : Number.NaN;
}

function persistedMessageSortRank(msg: WsMessage) {
  if (msg.author_kind === "user") return 0;
  if (msg.author_kind === "agent") return 1;
  return 2;
}

function localMessageSortRank(msg: WorkspaceLocalMsg) {
  return msg.role === "user" ? 0 : 1;
}

function isRunningStreamPlaceholder(msg: WsMessage) {
  const status = msg.meta?.stream_status;
  return (
    msg.author_kind === "agent" &&
    (status === "running" || status === "streaming")
  );
}

export function workspaceMessageOwnsStream(
  message: Pick<WorkspaceLocalMsg, "id" | "conversation_id">,
  sessionMessages: WorkspaceLocalMsg[],
  streaming: boolean,
): boolean {
  if (!streaming) return false;
  // History filtering can hide the current turn once its persisted mirror
  // arrives. It must not promote an older visible message to the live owner.
  const active = sessionMessages.at(-1);
  if (!active || active.role !== "assistant") return false;
  if (message.conversation_id && active.conversation_id
    && message.conversation_id !== active.conversation_id) return false;
  return message === active || Boolean(message.id && message.id === active.id);
}

/**
 * The question and answer of a `request_input`, mirrored locally when the
 * person answers, are the same messages the server saves: match them by the
 * request and role, so the saved copies replace them in their place.
 */
function runtimeInputMirror(persisted: WsMessage, local: WorkspaceLocalMsg): boolean | null {
  const requestId = local.meta?.runtime_input_request_id;
  const role = local.meta?.runtime_input_role;
  if (!requestId || !role) return null;
  return persisted.meta?.runtime_input_request_id === requestId
    && persisted.meta?.runtime_input_role === role;
}

/** Files an open review card already shows are not listed again under the message. */
export function withoutFilesUnderReview(
  artifacts: OutputArtifact[],
  reviewFiles: Array<{ document_id: string; fs_path?: string }> | undefined,
): OutputArtifact[] {
  if (!reviewFiles?.length) return artifacts;
  const shown = new Set(reviewFiles.flatMap((file) => [file.document_id, file.fs_path].filter(Boolean)));
  return artifacts.filter((artifact) => {
    const data = artifact.data || {};
    const keys = [
      data.document_id, data.documentId, data.fs_path, data.fsPath,
      artifact.href?.match(/\/viewer\/([^/?#]+)/)?.[1],
    ];
    return !keys.some((key) => typeof key === "string" && shown.has(key));
  });
}

/** A saved request_input question whose live card is still asking it. */
export function isLiveRuntimeQuestion(message: WsMessage, liveRequestId: string | undefined): boolean {
  return Boolean(
    liveRequestId
      && message.meta?.runtime_input_role === "question"
      && message.meta?.runtime_input_request_id === liveRequestId,
  );
}

export function isDuplicatePersistedUserMessage(
  persisted: WsMessage,
  local: WorkspaceLocalMsg,
) {
  if (persisted.author_kind !== "user" || local.role !== "user") return false;
  const mirrored = runtimeInputMirror(persisted, local);
  if (mirrored !== null) return mirrored;

  if (local.conversation_id && persisted.conversation_id
    && local.conversation_id !== persisted.conversation_id) return false;
  const localAuthor = local.meta?.author_user_id;
  const persistedAuthor = persisted.author_user_id || persisted.meta?.author_user_id;
  if (localAuthor && persistedAuthor && localAuthor !== persistedAuthor) return false;
  if (local.id && persisted.id === local.id) return true;
  if (local.id && !local.id.startsWith("local-user-")) return false;
  const clientMessageId = local.meta?.client_message_id;
  if (clientMessageId) {
    // Content, attachment labels and timestamps are projections, not identity.
    // Do not let an earlier identical send hide this turn before its receipt.
    return persisted.meta?.client_message_id === clientMessageId;
  }

  const persistedText = normalizeMessageText(persisted.body);
  const localText = normalizeMessageText(local.content);
  if (!persistedText || !localText) return false;

  const sameText =
    persistedText === localText ||
    localText.startsWith(`${persistedText} [Attached:`);
  const persistedWorkflowBindingId = String(
    persisted.meta?.workflow_binding_id || "",
  ).trim();
  const localWorkflowBindingId = String(
    local.meta?.workflow_binding_id || "",
  ).trim();
  const sameWorkflowInvocation = Boolean(
    localWorkflowBindingId &&
      persistedWorkflowBindingId === localWorkflowBindingId &&
      persisted.meta?.workflow_route_source === "explicit" &&
      local.meta?.workflow_route_source === "explicit",
  );
  if (!sameText && !sameWorkflowInvocation) return false;

  const persistedAt = messageTimestampMs(persisted.created_at);
  const localAt = messageTimestampMs(local.timestamp || "");
  if (!Number.isFinite(persistedAt) || !Number.isFinite(localAt)) return true;
  return Math.abs(persistedAt - localAt) <= LOCAL_MESSAGE_DEDUPE_WINDOW_MS;
}

export function isDuplicatePersistedAssistantMessage(
  persisted: WsMessage,
  local: WorkspaceLocalMsg,
) {
  if (persisted.author_kind === "user" || local.role !== "assistant") return false;
  const mirrored = runtimeInputMirror(persisted, local);
  if (mirrored !== null) return mirrored;
  if (local.conversation_id && persisted.conversation_id
    && local.conversation_id !== persisted.conversation_id) return false;
  if (local.id && persisted.id === local.id) return !isRunningStreamPlaceholder(persisted);
  if (local.id && !local.id.startsWith("local-bot-")) return false;

  const persistedText = normalizeMessageText(persisted.body);
  const localText = normalizeMessageText(local.content);
  if (!persistedText || !localText) return false;
  if (persistedText !== localText) return false;

  const persistedAt = messageTimestampMs(persisted.created_at);
  const localAt = messageTimestampMs(local.timestamp || "");
  if (!Number.isFinite(persistedAt) || !Number.isFinite(localAt)) return true;
  return Math.abs(persistedAt - localAt) <= LOCAL_MESSAGE_DEDUPE_WINDOW_MS;
}

function shouldCollapseWorkspaceMessage(msg: WsMessage, isUser: boolean) {
  if (isUser) return true;
  return msg.message_kind !== "proposal" && !msg.pending_action;
}

function hasTerminalWorkspaceChatFailure(message: ChatMessage) {
  return message.stream_error === true
    || message.meta?.stream_error === true
    || message.meta?.stream_status === "error"
    || message.stop_reason === "error"
    || message.meta?.stop_reason === "error"
    || Boolean(message.meta?.error);
}

function isWorkspaceChatFailedTurn(message: ChatMessage, content: string) {
  return message.role === "assistant" && (
    hasTerminalWorkspaceChatFailure(message) || isRetryableAssistantMessage(message, content)
  );
}

function workspaceChatFailureContent(message: ChatMessage, content: string) {
  const preserveSpecialFailure = message.meta?.error === "llm_configuration_missing"
    || message.meta?.error === "byok_provider_error"
    || content.includes(LLM_CONFIGURATION_ERROR_MESSAGE)
    || Boolean(formatByokProviderErrorMessage(content))
    || Boolean(formatFilePermissionErrorMessage(content));
  const terminalFailure = hasTerminalWorkspaceChatFailure(message) && !preserveSpecialFailure;
  const displayed = displayContentForAssistantMessage(
    terminalFailure ? { ...message, content: "", assistant_blocks: [] } : message,
    terminalFailure ? "" : content,
  );
  if (displayed !== t("component.chat_message_actions.request_failed_summary")) return displayed;

  const missingTitle = (message.assistant_blocks || []).some(
    (block) => block.type === "process" && (block.steps || []).some(
      (step) => step.status === "error" && /\btitle is required\b/i.test(step.result_preview || ""),
    ),
  ) || (message.tool_calls || []).some(
    (tool) => tool.status === "error" && /\btitle is required\b/i.test(`${tool.result || ""}\n${tool.rawResult || ""}`),
  );
  return t(missingTitle
    ? "component.workspace_chat.missing_title_failure"
    : "component.workspace_chat.request_failed_reply");
}

function messageRefId(msg: WsMessage, refType: string) {
  const ref = (msg.refs || []).find((item) => item.type === refType && item.id);
  return ref?.id || null;
}

function taskRefs(msg: WsMessage) {
  const seen = new Set<string>();
  return (msg.refs || []).filter((ref) => {
    if (ref.type !== "task" || !ref.id || seen.has(ref.id)) return false;
    seen.add(ref.id);
    return true;
  });
}

function taskRefLabel(msg: WsMessage, index: number) {
  const ref = taskRefs(msg)[index];
  const pendingTitles = Array.isArray(msg.pending_action?.task_titles)
    ? msg.pending_action?.task_titles
    : [];
  const label = ref?.title || ref?.name || pendingTitles[index];
  if (typeof label === "string" && label.trim()) return formatUserFacingText(label.trim());
  if (ref?.id) return `#${ref.id.slice(-6)}`;
  return t("component.workspace_chat.task_link_label").replace(
    "{index}",
    String(index + 1),
  );
}

function taskRefMeta(ref: { id?: string; status?: string }) {
  const parts = [];
  if (ref.status) parts.push(formatUserFacingText(ref.status.replace(/_/g, " ")));
  if (ref.id) parts.push(`#${ref.id.slice(-6)}`);
  return parts.join(" · ");
}

type ParsedProposalTask = {
  rank?: string;
  title: string;
  impact?: string;
  detail?: string;
};

type ParsedProposal = {
  summary: string;
  tasks: ParsedProposalTask[];
  notes: string[];
};

function cleanProposalLine(value: string) {
  return formatUserFacingText(
    value
      .replace(/~~/g, "")
      .replace(/\*\*([^*]+)\*\*/g, "$1")
      .replace(/\*([^*]+)\*/g, "$1")
      .replace(/^[\s>]+/, "")
      .replace(/\s+/g, " ")
      .trim(),
  );
}

function parseProposalTaskLine(line: string): ParsedProposalTask | null {
  const text = cleanProposalLine(line).replace(/^[•*-]\s+/, "").trim();
  const match = text.match(/^(?:\[(\d+)\]\s*)?(.+?)(?:\s*\(([+-]\d+)\))?$/);
  if (!match) return null;
  const [, rank, rawTitle, impact] = match;
  const title = rawTitle.trim();
  if (!title || (!rank && !impact && title.length < 8)) return null;
  return { rank, title, impact };
}

function splitProposalNotes(value: string) {
  const text = cleanProposalLine(value);
  if (!text) return [];
  const firstNumberedIndex = text.search(/(?:^|\s)(?:\d+\.|\(\d+\))\s+/);
  const preface =
    firstNumberedIndex > 0
      ? cleanProposalLine(text.slice(0, firstNumberedIndex).replace(/[:;,\s-]+$/, ""))
      : "";
  const numberedBody =
    firstNumberedIndex > 0 ? text.slice(firstNumberedIndex).trim() : text;
  const numbered = numberedBody
    .split(/(?=(?:\d+\.|\(\d+\))\s+)/)
    .map((item) => cleanProposalLine(item.replace(/^(?:\d+\.|\(\d+\))\s*/, "")))
    .filter(Boolean);
  if (numbered.length > 1) return [preface, ...numbered].filter(Boolean);
  return [text];
}

function parseWorkspaceProposal(content: string): ParsedProposal | null {
  const lines = content
    .replace(/\r/g, "")
    .replace(/~~/g, "")
    .split("\n")
    .map(cleanProposalLine)
    .filter(Boolean);

  if (!lines.length) return null;

  const summaryParts: string[] = [];
  const tasks: ParsedProposalTask[] = [];
  const notes: string[] = [];
  let currentTask: ParsedProposalTask | null = null;
  let readingNotes = false;

  const flushTask = () => {
    if (currentTask) {
      currentTask.detail = cleanProposalLine(currentTask.detail || "");
      tasks.push(currentTask);
      currentTask = null;
    }
  };

  lines.forEach((line, index) => {
    const trimmedLine = line.trim();
    const withoutIcon = /^[•*-]\s+/.test(trimmedLine)
      ? trimmedLine
      : trimmedLine.replace(/^[^\p{L}\p{N}\[]+\s*/u, "").trim();
    const notesMatch = withoutIcon.match(/^notes?\s*:\s*(.*)$/i);
    if (notesMatch) {
      flushTask();
      readingNotes = true;
      notes.push(...splitProposalNotes(notesMatch[1]));
      return;
    }

    if (readingNotes) {
      notes.push(...splitProposalNotes(withoutIcon));
      return;
    }

    const task = /^[•*-]\s+/.test(withoutIcon)
      ? parseProposalTaskLine(withoutIcon)
      : null;
    if (task) {
      flushTask();
      currentTask = task;
      return;
    }

    if (currentTask) {
      currentTask.detail = [currentTask.detail, withoutIcon].filter(Boolean).join(" ");
      return;
    }

    const summaryLine =
      index === 0
        ? withoutIcon.replace(/^workspace proposal\s*[—-]\s*/i, "").trim()
        : withoutIcon;
    if (summaryLine) summaryParts.push(summaryLine);
  });

  flushTask();

  const summary = cleanProposalLine(summaryParts.join(" "));
  const cleanNotes = notes.map(cleanProposalLine).filter(Boolean);
  if (!summary && tasks.length === 0 && cleanNotes.length === 0) return null;
  return { summary, tasks, notes: cleanNotes };
}

function messageFeedbackTargetKind(msg: WsMessage): ChatFeedbackTargetKind {
  const value = msg.meta?.feedback_target_kind;
  if (value == null) {
    return msg.message_kind === "agent_update" &&
      (messageRefId(msg, "task") || messageRefId(msg, "plan"))
      ? ChatFeedbackTargetKind.NONE
      : ChatFeedbackTargetKind.RESPONSE;
  }
  switch (value) {
    case ChatFeedbackTargetKind.RESPONSE:
    case ChatFeedbackTargetKind.TASK_COMPLETION:
    case ChatFeedbackTargetKind.PLAN_COMPLETION:
    case ChatFeedbackTargetKind.NONE:
      return value;
    default:
      return ChatFeedbackTargetKind.NONE;
  }
}

function completionFeedbackTargetKind(
  msg: WsMessage,
):
  | ChatFeedbackTargetKind.TASK_COMPLETION
  | ChatFeedbackTargetKind.PLAN_COMPLETION
  | null {
  const targetKind = messageFeedbackTargetKind(msg);
  return targetKind === ChatFeedbackTargetKind.TASK_COMPLETION ||
    targetKind === ChatFeedbackTargetKind.PLAN_COMPLETION
    ? targetKind
    : null;
}

function isCompletionFeedbackMessage(msg: WsMessage) {
  return Boolean(
    msg.message_kind === "agent_update" && completionFeedbackTargetKind(msg),
  );
}

function planRefId(msg: WsMessage): string | null {
  const ref = (msg.refs || []).find((item) => item.type === "plan" && item.id);
  return ref?.id || null;
}

function completionFeedbackSubjectKey(msg: WsMessage): string | null {
  const targetKind = completionFeedbackTargetKind(msg);
  if (!targetKind) return null;
  const targetId = planRefId(msg) || messageRefId(msg, "task");
  return chatFeedbackSubjectKey(targetKind, targetId);
}

// Workspace chat has two elements. Someone speaking is a bubble; everything
// the system reports — progress, notices, dates — is a centered event row.
//
// Event rows: per-step / plan-lifecycle status updates ("▶ Plan started",
// "✗ Step … failed", step receipts), Strategist progress, Workflow status, Goal
// and budget alerts, and short system notices. Task-completion receipts are
// excluded — they carry user feedback and stay conversational — and so is
// anything that asks the user to decide.
function isActivityMessage(msg: WsMessage): boolean {
  if (isCompletionFeedbackMessage(msg)) return false;
  if (msg.message_kind === "strategist_activity") return true;
  if (msg.message_kind === "step_event") return true;
  if (isWorkspaceNotice(msg)) return true;
  return msg.message_kind === "agent_update" && Boolean(planRefId(msg));
}

/** A system status note with nothing to answer, open or attach. */
function isWorkspaceNotice(msg: WsMessage): boolean {
  if (msg.author_kind === "user" || isExternalCustomerMessage(msg)) return false;
  if (msg.pending_action?.kind || msg.resolved_at) return false;
  if ((msg.hitl_requests || []).length > 0 || (msg.attachments || []).length > 0) return false;
  if ((parseToolCalls(msg.tool_calls) || []).length > 0) return false;
  if (Array.isArray(msg.assistant_blocks) && msg.assistant_blocks.length > 0) return false;
  if (msg.meta?.workflow_result || Array.isArray(msg.meta?.simulation_artifacts)) return false;
  if (msg.message_kind === "goal_alert" || msg.message_kind === "workflow_activity") return true;
  if (msg.author_kind !== "system" || msg.message_kind !== "system") return false;
  const body = String(msg.body || "").trim();
  return body.length <= 200 && !body.includes("\n\n");
}

/** A standalone "✓ Approved" receipt that points back at a card, or the saved
 *  reply to an approval click that resumed a Task or Workflow. The card
 *  collapses into its own "You chose" line, so the receipt is never shown. */
function isResolutionReceipt(msg: WsMessage): boolean {
  if (msg.meta?.approval_receipt === true) return true;
  return msg.author_kind === "system"
    && msg.message_kind === "system"
    && (msg.refs || []).some((ref) => ref?.type === "message" && Boolean(ref.id));
}

type EventTone = "running" | "done" | "attention" | "neutral";

/** Event rows carry no buttons; a small glyph says whether the system is still
 *  working, finished, needs a look (amber) or is handling something (grey). */
function EventRowGlyph({ tone }: { tone: EventTone }) {
  if (tone === "running") {
    return (
      <span className="ws-event-glyph ws-event-glyph--running" aria-hidden="true">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round">
          <path d="M12 3a9 9 0 1 0 9 9" />
        </svg>
      </span>
    );
  }
  if (tone === "done") {
    return (
      <span className="ws-event-glyph ws-event-glyph--done" aria-hidden="true">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
          <path d="M5 12.5l4.5 4.5L19 7.5" />
        </svg>
      </span>
    );
  }
  return <span className={`ws-event-glyph ws-event-dot ws-event-dot--${tone}`} aria-hidden="true" />;
}

const WORKFLOW_ACTIVITY_RUNNING = new Set(["queued", "pending", "running", "waiting", "paused", "waiting_for_input", "waiting_for_approval"]);
const WORKFLOW_ACTIVITY_DONE = new Set(["completed", "succeeded", "success"]);

function workflowActivityEventTone(msg: WsMessage): EventTone {
  const status = String(msg.meta?.workflow_status || "queued").toLowerCase();
  if (WORKFLOW_ACTIVITY_DONE.has(status)) return "done";
  if (WORKFLOW_ACTIVITY_RUNNING.has(status)) return "running";
  return "attention";
}

/** One line per Workflow run, updated in place: "Weekly report · step 3/6". */
function workflowActivityLineText(msg: WsMessage): string {
  const meta = msg.meta || {};
  const title = formatUserFacingText(String(meta.workflow_title || t("component.workspace_chat.workflow")));
  const status = String(meta.workflow_status || "queued").toLowerCase();
  const steps = Array.isArray(meta.workflow_steps)
    ? meta.workflow_steps.filter((step: unknown) => step && typeof step === "object")
    : [];
  if (WORKFLOW_ACTIVITY_RUNNING.has(status) && steps.length > 0) {
    const completed = steps.filter(
      (step: Record<string, unknown>) => String(step.status || "") === "completed",
    ).length;
    return t("component.workspace_chat.workflow_step_progress", {
      title,
      current: Math.min(steps.length, completed + 1),
      total: steps.length,
    });
  }
  const presentation = workflowRunStatusPresentation({
    status: status as WorkflowRunStatus,
    businessOutcome: String(meta.workflow_business_outcome || "in_progress").toLowerCase(),
  });
  const label = t(presentation.stateKey);
  return `${title} · ${label}`;
}

/** Who is speaking in a bubble: consecutive bubbles of one speaker share a
 *  single avatar and name. */
function persistedSpeakerKey(msg: WsMessage, subToAgent: Map<string, AgentInfo>): string {
  if (isExternalCustomerMessage(msg)) return `external:${externalCustomerName(msg)}`;
  if (msg.author_kind === "user") return `user:${workspaceMessageAuthorUserId(msg) || "unknown"}`;
  const agent = msg.author_subscription_id ? subToAgent.get(msg.author_subscription_id) : null;
  if (agent) return `agent:${agent.name}`;
  return `agent:${msg.author_kind === "system" ? systemSenderName(msg) : MANOR_AGENT_NAME}`;
}

/** A merged bubble after this long a pause shows its own time (not the name). */
const BUBBLE_CONTINUATION_TIME_GAP_MS = 5 * 60 * 1000;

function workspaceLifecycleActivityTranslationKey(msg: WsMessage): string | null {
  if (msg.meta?.workspace_lifecycle !== true) return null;
  const action = msg.meta?.workspace_lifecycle_action === "pause" ? "pause" : "start";
  const phase = typeof msg.meta?.workspace_lifecycle_phase === "string"
    ? msg.meta.workspace_lifecycle_phase
    : "completed";
  if (phase === "starting" && action === "start") {
    return "component.workspace_chat.workspace_runtime_starting";
  }
  if (phase === "pausing" && action === "pause") {
    return "component.workspace_chat.workspace_runtime_pausing";
  }
  if (phase === "failed") {
    return action === "pause"
      ? "component.workspace_chat.workspace_runtime_pause_failed"
      : "component.workspace_chat.workspace_runtime_start_failed";
  }
  return action === "pause"
    ? "component.workspace_chat.workspace_runtime_paused"
    : "component.workspace_chat.workspace_runtime_started";
}

function activityLineText(msg: WsMessage): string {
  if (msg.message_kind === "workflow_activity") return workflowActivityLineText(msg);
  const body = msg.body || "";
  const willRetry = /will retry/i.test(body);
  const workspaceLifecycleActivity = msg.meta?.workspace_lifecycle === true;
  const lifecycleTranslationKey = workspaceLifecycleActivity
    ? workspaceLifecycleActivityTranslationKey(msg)
    : null;
  let firstLine = (body.split(/\r?\n/)[0] || "")
    .replace(/\*\*/g, "")
    .replace(/`/g, "")
    .replace(/[✅✔️❌⚠️🎉🚀🟢🔴🟡🧭📊🛑🔌]/gu, "")
    .replace(/^\s*[▶✓✗•·]\s*/, "")
    .trim();
  // Drop the internal error / traceback after "failed:" — never surface code,
  // function names, or stack details to the user.
  firstLine = firstLine.replace(/\bfailed\b\s*:.*$/i, "failed");
  // Lifecycle copy is already curated in the locale files. Keep terms such as
  // "Strategist" and "autonomously" intact instead of applying the generic
  // machine-status vocabulary substitutions used for agent step receipts.
  let text = lifecycleTranslationKey
    ? t(lifecycleTranslationKey)
    : workspaceLifecycleActivity
      ? firstLine
      : formatUserFacingText(firstLine);
  if (willRetry && !/retry/i.test(text)) text = `${text} — will retry`;
  return text;
}

function isOpenPendingAction(msg: WsMessage) {
  return Boolean(msg.pending_action?.kind && !msg.resolved_at);
}

function workflowStarterAction(msg: WsMessage): WsMessage["pending_action"] {
  const action = msg.pending_action;
  if (!action || action.kind !== PendingActionKind.WORKFLOW_STARTER_INPUT || action.title) {
    return action;
  }
  const workflowRef = (msg.refs || []).find((ref) => ref.type === "workflow");
  const metadataTitle = String(msg.meta?.workflow_title || "").trim();
  if (!workflowRef?.title && !metadataTitle) return action;
  return {
    ...action,
    title: workflowRef?.title || metadataTitle,
  };
}

function isExternalCustomerMessage(msg: WsMessage) {
  return msg.author_kind === "external" || msg.message_kind === "external_message";
}

function externalCustomerName(msg: WsMessage) {
  const raw =
    msg.meta?.sender_name ||
    msg.meta?.external_sender_name ||
    msg.meta?.visitor_name ||
    msg.meta?.sender_id;
  return typeof raw === "string" && raw.trim()
    ? raw.trim()
    : t("component.workspace_chat.customer");
}

function configuredLedgerContractIds(settings: object | null | undefined): string[] | null {
  if (!settings || typeof settings !== "object" || Array.isArray(settings)) return null;
  const record = settings as Record<string, unknown>;
  if (!("ledger_contracts" in record)) return null;
  const aliases: Record<string, string> = {
    content_ledger: "manor.content_ledger/v1",
    finance_ledger: "manor.finance_ledger/v1",
    recruiting_ledger: "manor.recruiting_ledger/v1",
    hr_ledger: "manor.recruiting_ledger/v1",
    people_ledger: "manor.recruiting_ledger/v1",
    relationship_ledger: "manor.relationship_ledger/v1",
  };
  return (Array.isArray(record.ledger_contracts) ? record.ledger_contracts : [])
    .map((item) => (
      typeof item === "string"
        ? item
        : item && typeof item === "object" && !Array.isArray(item)
          ? String((item as Record<string, unknown>).contract_id || "")
          : ""
    ))
    .map((contractId) => aliases[contractId] || contractId)
    .filter(Boolean);
}

/* ── Component ── */

export default function WorkspaceChat({
  workspaceId,
  workspace,
  workspaceName,
  workspaceCoverUrl,
  threadRef,
  agentMappings,
  taskSession,
  initialAppDisplay,
}: WorkspaceChatProps) {
  const isSimple = useDisplayPreferences((s) => s.interfaceMode === "simple");
  const isTaskSession = Boolean(taskSession);
  const visible = usePageVisible();
  const queryClient = useQueryClient();
  const catalogScope = useCatalogScope();
  const workflowRunInvalidationScheduler = useMemo(
    () => createKeyedTrailingScheduler(
      WORKFLOW_RUN_EVENT_COALESCE_MS,
      async (runId) => {
        const refetchType = isPageVisible() ? "active" : "none";
        await Promise.all([
          queryClient.invalidateQueries({
            queryKey: ["workflow-run", runId],
            exact: true,
            refetchType,
          }, { cancelRefetch: false }),
          queryClient.invalidateQueries({
            queryKey: ["workflow-run-history-control", runId], exact: true, refetchType,
          }, { cancelRefetch: false }),
        ]);
      },
    ),
    [queryClient],
  );

  useEffect(
    () => () => workflowRunInvalidationScheduler.cancelAll(),
    [workflowRunInvalidationScheduler],
  );
  const autonomousRunning = Boolean(
    workspace?.status === "active" && workspace.heartbeat_enabled,
  );
  const [autonomyGoalEditor, setAutonomyGoalEditor] =
    useState<WorkspaceAutonomyGoalEditor | null>(null);
  const [autonomyGoalToDelete, setAutonomyGoalToDelete] =
    useState<WorkspaceAutonomyGoal | null>(null);
  // Goals are shown only in the Start/Pause panel: they are read once it is first opened.
  const [autonomyGoalsWanted, setAutonomyGoalsWanted] = useState(false);
  const workspaceLifecycleTriggerRef = useRef<HTMLButtonElement>(null);
  const autonomyGoalAddButtonRef = useRef<HTMLButtonElement>(null);
  const autonomyGoalEditButtonRefs = useRef(new Map<string, HTMLButtonElement>());
  const autonomyGoalEditorOriginRef = useRef<WorkspaceAutonomyGoalEditorOrigin | null>(null);
  const closeAutonomyGoalEditor = useCallback((
    origin: WorkspaceAutonomyGoalEditorOrigin | null = autonomyGoalEditorOriginRef.current,
  ) => {
    setAutonomyGoalEditor(null);
    autonomyGoalEditorOriginRef.current = null;
    window.requestAnimationFrame(() => {
      const target = origin?.kind === "edit"
        ? autonomyGoalEditButtonRefs.current.get(origin.goalId)
        : autonomyGoalAddButtonRef.current;
      (target || workspaceLifecycleTriggerRef.current)?.focus();
    });
  }, []);
  const toast = useToastStore();
  const navigate = useNavigate();
  const location = useLocation();
  // Create sends the person here, to the Workspace's own conversation, the moment it exists.
  const justCreated = new URLSearchParams(location.search).get("created") === "1";
  const attentionTargetKey = new URLSearchParams(location.search).get("attention") || "";
  // A link to one App entry (?app_action=<key>, e.g. from the mobile App) opens the App on it.
  const appActionTarget = new URLSearchParams(location.search).get("app_action") || "";
  // A page change's review card links here (?app_preview=<draft id>) to show the candidate page.
  const appPreviewDraftId = new URLSearchParams(location.search).get("app_preview") || "";
  const locatedAttentionNavigationRef = useRef("");
  const attentionTargetMessageId = attentionTargetKey && location.hash.startsWith("#workspace-chat-message-")
    ? location.hash.slice("#workspace-chat-message-".length) : "";
  const attentionMessageQuery = useQuery({
    queryKey: ["workspace-attention-message", workspaceId, attentionTargetMessageId],
    queryFn: ({ signal }) => api.workspaces.chat.getMessage(workspaceId, attentionTargetMessageId, signal),
    enabled: Boolean(attentionTargetMessageId),
    staleTime: 0,
  });
  const [guideOpen, setGuideOpen] = useState(false);
  useEffect(() => setGuideOpen(false), [workspaceId]);
  const usageGuide = workspaceUsageGuide(workspace);
  const dismissBlueprintGuide = () => {
    setGuideOpen(false);
    const nextParams = new URLSearchParams(location.search);
    nextParams.delete("guide");
    navigate({ pathname: location.pathname, search: nextParams.toString(), hash: location.hash }, { replace: true });
  };
  const [agentsExpanded, setAgentsExpanded] = useState(false);
  const [promoteSimulationOpen, setPromoteSimulationOpen] = useState(false);
  const [ledgerConfiguration, setLedgerConfiguration] = useState<{
    initialContractIds: string[];
  } | null>(null);
  const [outputOpen, setOutputOpen] = useState(false);
  const configuredAppDisplay = workspace?.operating_model?.app_view?.open_as;
  const [savedAppDisplay, setAppDisplayMode] = useState(
    () => initialAppDisplay ?? (appActionTarget ? "app" : readWorkspaceAppDisplay(workspaceId, configuredAppDisplay)),
  );
  // The Workspace record can arrive after the first render; its App's opening view applies until the viewer picks one.
  useEffect(() => {
    if (initialAppDisplay || attentionTargetKey || appActionTarget || hasChosenWorkspaceAppDisplay(workspaceId)) return;
    const configured = asAppDisplay(configuredAppDisplay);
    if (configured) setAppDisplayMode(configured);
  }, [appActionTarget, attentionTargetKey, configuredAppDisplay, initialAppDisplay, workspaceId]);
  useEffect(() => {
    if (attentionTargetKey) setAppDisplayMode("chat");
  }, [attentionTargetKey]);
  useEffect(() => {
    if (appActionTarget) setAppDisplayMode((mode) => (mode === "chat" ? "app" : mode));
  }, [appActionTarget]);
  // The candidate page sits beside the chat that holds its review card.
  useEffect(() => {
    if (appPreviewDraftId) setAppDisplayMode((mode) => (mode === "chat" ? "split" : mode));
  }, [appPreviewDraftId]);
  const exitAppPreview = useCallback(() => {
    const nextParams = new URLSearchParams(location.search);
    nextParams.delete("app_preview");
    navigate({ pathname: location.pathname, search: nextParams.toString(), hash: location.hash }, { replace: true });
  }, [location.hash, location.pathname, location.search, navigate]);
  const appPaneWanted = !threadRef && !isTaskSession && savedAppDisplay !== "chat";
  const changeAppDisplay = useCallback((mode: WorkspaceAppDisplayMode) => {
    setAppDisplayMode(mode);
    try {
      window.localStorage.setItem(workspaceAppDisplayKey(workspaceId), mode);
      window.localStorage.setItem(WORKSPACE_APP_DISPLAY_KEY, mode);
    } catch {
      // Keep the selection for this session when browser storage is unavailable.
    }
  }, [workspaceId]);
  const [selectedArtifact, setSelectedArtifact] =
    useState<OutputArtifact | null>(null);
  const [selectedArtifactAnchor, setSelectedArtifactAnchor] =
    useState<string | null>(null);
  const openWorkspaceArtifact = useCallback(
    (artifact: OutputArtifact, sourceAnchor?: string) => {
      setSelectedArtifact(artifact);
      setSelectedArtifactAnchor(sourceAnchor || null);
      setOutputOpen(true);
    },
    [],
  );
  const closeWorkspaceArtifact = useCallback(() => {
    setOutputOpen(false);
    setSelectedArtifactAnchor(null);
  }, []);
  const selectedArtifactReturnTo = `${location.pathname}${location.search}${
    selectedArtifactAnchor ? `#${selectedArtifactAnchor}` : location.hash || ""
  }`;
  const promoteSimulationToLive = () => setPromoteSimulationOpen(true);
  const currentUser = useAuthStore((s) => s.user);
  const [appUsed, setAppUsed] = useState(false);
  const appDiscovery = useFeatureDiscovery({
    feature: FEATURE_DISCOVERIES.workspaceApp,
    userId: currentUser?.id,
    enabled: Boolean(workspaceId && !threadRef && !isTaskSession),
    active: !threadRef && !isTaskSession,
    alreadyUsed: appUsed,
    autoShow: false,
  });
  const currentUserName =
    currentUser?.display_name ||
    [currentUser?.first_name, currentUser?.last_name]
      .filter(Boolean)
      .join(" ") ||
    currentUser?.email ||
    t("component.workspace_chat.you");
  const currentUserAvatar = currentUser?.avatar_url;
  const isWorkspaceMainChat = !threadRef;
  const shouldWatchBlueprintSetup = Boolean(
    isWorkspaceMainChat &&
      new URLSearchParams(location.search).get("setup") === "1",
  );
  const {
    data: blueprintSetupStatus,
    isLoading: blueprintSetupLoading,
    isError: blueprintSetupError,
    refetch: refetchBlueprintSetup,
  } = useQuery({
    queryKey: ["workspace-setup-status", workspaceId],
    queryFn: ({ signal }) => api.workspaces.setupStatus(workspaceId, signal),
    enabled: visible && shouldWatchBlueprintSetup,
    staleTime: 10_000,
    refetchInterval: (query) => {
      const current = query.state.data;
      return displayReadInterval(query.state, setupReadInterval(current));
    },
    refetchIntervalInBackground: false,
  });
  const showBlueprintAssetInitialization = Boolean(
    shouldWatchBlueprintSetup &&
      blueprintSetupStatus &&
      blueprintSetupStatus.status !== "not_required" &&
      !blueprintSetupStatus.ready &&
      blueprintSetupStatus.incomplete_checks.some((check) =>
        Boolean(check.setup_job_id),
      ),
  );
  const blueprintAssetInitializationFailed =
    blueprintSetupStatus?.automatic_setup_state === "failed";
  const blueprintAssetInitializationRetrying =
    blueprintSetupStatus?.automatic_setup_state === "retrying";
  const manualBlueprintSetupChecks = isSimple && shouldWatchBlueprintSetup && !blueprintSetupStatus?.ready
    ? (blueprintSetupStatus?.incomplete_checks || []).filter((check) => !check.setup_job_id)
    : [];
  const showSimulationRuntime = Boolean(
    isWorkspaceMainChat &&
      ((workspace?.settings as Record<string, any> | undefined)?.sandbox === true ||
        workspace?.kind === "sandbox"),
  );
  // Pausing a Workspace stops autonomous runtime, not direct user chat.
  // Simulation remains read-only until it is promoted to a live Workspace.
  const composerDisabled = showSimulationRuntime;
  const workspaceChatHistoryStageRef = useRef<HTMLDivElement>(null);
  const workspaceChatFloatingLayerRef = useRef<HTMLDivElement>(null);
  const realtimeAgentGreetingIdsRef = useRef<Set<string>>(new Set());
  const strategistActivityWorkspaceIdRef = useRef(workspaceId);
  strategistActivityWorkspaceIdRef.current = workspaceId;
  const [realtimeStrategistActivityIds, setRealtimeStrategistActivityIds] =
    useState<Set<string>>(() => new Set());
  const [realtimeStrategistActivityById, setRealtimeStrategistActivityById] =
    useState<Map<string, Record<string, any>>>(() => new Map());
  const strategistActivityReconciliationStateRef = useRef<
    Map<string, { startedAt: number; attempt: number }>
  >(new Map());
  const agentGreetingPlaybackStartedRef = useRef(false);
  const composerEditorRef = useRef<HTMLDivElement>(null);
  // "Something else…" on a question card: answer in the composer, as a reply to that card.
  const [cardReply, setCardReply] = useState<FocusComposerDetail | null>(null);
  const cardReplyRef = useRef(cardReply);
  cardReplyRef.current = cardReply;
  useEffect(() => {
    const replyInComposer = (event: Event) => {
      const detail = (event as CustomEvent<FocusComposerDetail>).detail;
      setCardReply(detail?.messageId ? detail : null);
      composerEditorRef.current?.focus();
    };
    window.addEventListener(FOCUS_COMPOSER_EVENT, replyInComposer);
    return () => window.removeEventListener(FOCUS_COMPOSER_EVENT, replyInComposer);
  }, []);
  const draftScope = threadRef
    ? `${workspaceId}:${threadRef.kind}:${threadRef.id}`
    : workspaceId;
  const streamSessionKey = `workspace-chat:${draftScope}`;
  const {
    chatBodyRef, chatContentRef, followBottom, pauseAutoFollow,
    resumeAutoFollow, scrollToPosition, scrollToMessage, preserveHistoryAnchor,
  } = useChatAutoFollow(streamSessionKey);
  const [input, setInput] = useState(() => loadWorkspaceChatDraft(draftScope));
  const [composerSeed, setComposerSeed] = useState<{
    key: string;
    attachments: AttachedItem[];
  } | null>(null);
  const [appWorkflowSeed, setAppWorkflowSeed] = useState<{
    key: string;
    workflow: WorkflowInvokeItem;
  } | null>(null);
  const [chatMode, setChatMode] = useState<ChatBoxMode>("auto");
  const [chatModePayload, setChatModePayload] = useState<ChatModePayload>(() =>
    getDefaultChatModePayload("auto"),
  );
  const currentSession = useChatStreamStore(
    (s) => s.sessions[streamSessionKey],
  );
  const streaming = Boolean(currentSession?.streaming);
  const localMsgs = (currentSession?.messages || []) as WorkspaceLocalMsg[];
  const conversationId = currentSession?.convId;
  const runtimeWait = runtimeWaitPresentation(currentSession);
  const runtimeQueueStatus = runtimeWait.status;
  const runtimeHumanInput =
    currentSession?.runtimeHumanInput && !currentSession.runtimeHumanInput.answered
      ? currentSession.runtimeHumanInput
      : undefined;
  const [runtimeInputBusy, setRuntimeInputBusy] = useState(false);
  const submitRuntimeHumanInput = useCallback(
    async (answer: string, fields?: Record<string, unknown>, choice?: string) => {
      const sessionKey = currentSession?.key;
      if (!sessionKey) return;
      setRuntimeInputBusy(true);
      try {
        await answerRuntimeHumanInput(sessionKey, answer, fields, choice);
      } finally {
        setRuntimeInputBusy(false);
      }
    },
    [currentSession?.key],
  );
  const startStream = useChatStreamStore((s) => s.startStream);
  const stopStream = useChatStreamStore((s) => s.stopStream);
  const setSessionMessages = useChatStreamStore((s) => s.setSessionMessages);
  const streamingRef = useRef(false);
  // A run parked on an approval waits for a decision, not for this chat: the
  // composer stays usable and a new message moves the conversation on.
  const waitingOnApproval = parkedOnApproval(currentSession);
  const waitingOnApprovalRef = useRef(false);

  useEffect(() => {
    streamingRef.current = streaming;
    waitingOnApprovalRef.current = waitingOnApproval;
  }, [streaming, waitingOnApproval]);

  useLayoutEffect(() => {
    const stage = workspaceChatHistoryStageRef.current;
    const layer = workspaceChatFloatingLayerRef.current;
    if (isTaskSession || !stage || !layer) return undefined;

    let previousHeight = -1;
    const updateFloatingClearance = () => {
      const height = Math.ceil(layer.getBoundingClientRect().height);
      if (height === previousHeight) return;
      previousHeight = height;
      stage.style.setProperty(
        "--workspace-chat-floating-height",
        `${height}px`,
      );
      followBottom();
    };

    updateFloatingClearance();
    if (typeof ResizeObserver === "undefined") {
      return () => {
        stage.style.removeProperty("--workspace-chat-floating-height");
      };
    }

    const observer = new ResizeObserver(updateFloatingClearance);
    observer.observe(layer);
    return () => {
      observer.disconnect();
      stage.style.removeProperty("--workspace-chat-floating-height");
    };
  }, [followBottom, isTaskSession]);

  const setInputDraft = useCallback(
    (value: string) => {
      setInput(value);
      saveWorkspaceChatDraft(draftScope, value);
    },
    [draftScope],
  );

  // Keep drafts scoped to workspace/thread, but let the global stream store keep
  // in-flight messages alive across route changes just like normal chat.
  useEffect(() => {
    setInput(loadWorkspaceChatDraft(draftScope));
    setComposerSeed(null);
    setChatMode("auto");
    setChatModePayload(getDefaultChatModePayload("auto"));
    setMentionAgent(null);
  }, [draftScope]);

  useEffect(() => {
    setOutputOpen(false);
    setSelectedArtifact(null);
    setSelectedArtifactAnchor(null);
  }, [workspaceId, threadRef?.kind, threadRef?.id, isTaskSession]);

  // @mention state
  const [mentionAgent, setMentionAgent] = useState<AgentInfo | null>(null);

  // Fetch the latest workspace chat page; older pages are loaded on demand.
  const workspaceMessagesQuery = useQuery({
    ...workspaceChatMessagesQuery(workspaceId, threadRef),
    enabled: visible,
    refetchInterval: (query) => displayReadInterval(query.state, !streaming && hasActiveWorkspaceChatStream(
      query.state.data?.items || [],
      query.state.data?.conversation_id,
      query.state.data?.has_active_runtime_run,
    ) ? 10_000 : false),
  });

  const { data: workspaceMessagesPage, isLoading: workspaceMessagesLoading } = workspaceMessagesQuery;
  useWorkspaceAttentionSeen(workspaceId, workspaceMessagesPage?.unseen_action_keys, workspaceChatHistoryStageRef, queryClient);

  // The workspace endpoint owns both membership and display identity. This
  // includes public template agents that are intentionally absent from the
  // entity-wide agent list.
  const appViewQuery = useQuery({
    queryKey: ["workspace-app-view", workspaceId, "runtime"],
    queryFn: ({ signal }) => api.workspaces.appView(workspaceId, { includeCatalog: false, signal }),
    // Chat alone still reads it, after its messages, to know whether there is an App to offer.
    enabled: visible && Boolean(workspaceId && !appPreviewDraftId && !threadRef && !isTaskSession && ((appPaneWanted && !outputOpen) || !workspaceMessagesQuery.isPending)),
    refetchInterval: (query) => appPaneWanted && !outputOpen ? displayReadInterval(query.state, 300_000) : false,
    // A busy server is asked again shortly; anything else waits for the next refresh or a click.
    retry: busyReadRetry,
    retryDelay: busyReadRetryDelay,
    refetchOnWindowFocus: "always",
    refetchIntervalInBackground: false,
  });
  const appPreviewQuery = useQuery({
    queryKey: ["workspace-app-view", workspaceId, "draft", appPreviewDraftId],
    queryFn: ({ signal }) => api.workspaces.appView(workspaceId, { includeCatalog: false, draftId: appPreviewDraftId, signal }),
    enabled: visible && Boolean(workspaceId && appPreviewDraftId && appPaneWanted && !outputOpen && !threadRef && !isTaskSession),
    retry: busyReadRetry,
    retryDelay: busyReadRetryDelay,
    // Noticing soon that its review card was answered returns the pane to the saved page.
    refetchInterval: (query) => displayReadInterval(query.state, 15_000),
    refetchOnWindowFocus: "always",
    refetchIntervalInBackground: false,
  });
  const shownAppViewQuery = appPreviewDraftId ? appPreviewQuery : appViewQuery;
  // A draft that was approved or discarded has no page to preview: show the saved one.
  const refetchAppView = appViewQuery.refetch;
  useEffect(() => {
    if (visible && appPreviewDraftId && appPreviewQuery.isError) {
      exitAppPreview();
      void refetchAppView({ cancelRefetch: false });
    }
  }, [visible, appPreviewDraftId, appPreviewQuery.isError, exitAppPreview, refetchAppView]);
  // The saved choice stays, so the viewer's view comes back once the App has content.
  const appViewEmpty = shownAppViewQuery.data ? !workspaceAppHasContent(shownAppViewQuery.data) : null;
  // A pane that might have nothing on it waits for the answer: opening and then
  // closing it would shift the chat under the reader. Anyone who picked this view,
  // or a Workspace whose App sets how it opens, knows there is an App to show.
  const appExpected = Boolean(appPreviewDraftId || initialAppDisplay || appActionTarget || asAppDisplay(configuredAppDisplay) || hasChosenWorkspaceAppDisplay(workspaceId));
  const appOpen = appPaneWanted && (appViewEmpty === false || (appViewEmpty === null && (appExpected || shownAppViewQuery.isError)));
  const appDisplayMode = appPaneWanted && !appOpen ? "chat" : savedAppDisplay;
  const appSwitchVisible = appViewEmpty === false || appOpen || shownAppViewQuery.isError;
  // A run row opens its run in the App entry that made it (its revise box is there).
  const appActions = appViewQuery.data?.actions;
  const appRunEntryKey = useCallback((row: WorkflowRunRow) => (
    appActions?.length && !threadRef && !isTaskSession
      ? workspaceAppRunEntryKey(appActions, {
        binding_id: row.latest.meta?.workflow_binding_id,
        workflow_id: row.workflowId,
      })
      : null
  ), [appActions, threadRef, isTaskSession]);
  const openRunInApp = useCallback((actionKey: string, runId: string) => {
    setAppUsed(true);
    setOutputOpen(false);
    // The chat that asked stays beside the App.
    if (!appOpen || appDisplayMode === "chat") changeAppDisplay("split");
    navigate(`${location.pathname}${location.search}${location.hash}`, {
      state: { ...location.state, workspaceApp: { workspaceId, actionKey, runId } },
    });
  }, [appDisplayMode, appOpen, changeAppDisplay, location.hash, location.pathname, location.search, location.state, navigate, workspaceId]);
  // Start secondary reads after the visible Chat/App requests settle. Errors
  // also release this gate so a failed panel cannot block the remaining UI.
  const supportingQueriesEnabled = !workspaceMessagesQuery.isPending
    && (!appPaneWanted || outputOpen || threadRef || isTaskSession || !shownAppViewQuery.isPending);
  const { data: fetchedMappings, isLoading: fetchedMappingsLoading } = useQuery({
    queryKey: ["workspace-agents", workspaceId],
    queryFn: () => api.workspaces.agents.list(workspaceId),
    enabled: Boolean(workspaceId && supportingQueriesEnabled),
  });
  const { data: workflowEntrypoints = [] } = useQuery({
    queryKey: ["workspace-chat-entrypoints", workspaceId],
    queryFn: () => api.workspaces.chat.listEntrypoints(workspaceId),
    enabled: Boolean(workspaceId && supportingQueriesEnabled),
  });
  const { data: workspaceStaff } = useQuery({
    queryKey: ["workspace-staff", workspaceId],
    queryFn: () => api.workspaces.staff.list(workspaceId),
    enabled: Boolean(workspaceId && !threadRef && supportingQueriesEnabled),
    staleTime: 30_000,
  });
  const workflowInvokeOptions = useMemo<WorkflowInvokeItem[]>(
    () =>
      workflowEntrypoints.map((entrypoint: WorkspaceChatEntrypoint) => ({
        bindingId: entrypoint.binding_id,
        workflowId: entrypoint.workflow_id,
        title: entrypoint.title,
        workspace_id: workspaceId,
        workspace_name: workspaceName,
        description: entrypoint.description,
        placeholder: entrypoint.placeholder,
      })),
    [workflowEntrypoints, workspaceId, workspaceName],
  );
  // Flows an agent starts with material it prepared stay off the empty chat's starters.
  const workflowStarterOptions = useMemo<WorkflowInvokeItem[]>(() => {
    const listed = new Set(
      workflowEntrypoints
        .filter((entrypoint: WorkspaceChatEntrypoint) => entrypoint.starter !== false)
        .map((entrypoint: WorkspaceChatEntrypoint) => entrypoint.binding_id),
    );
    return workflowInvokeOptions.filter((workflow) => listed.has(workflow.bindingId));
  }, [workflowEntrypoints, workflowInvokeOptions]);
  const canToggleWorkspace = Boolean(
    workspace
      && (workspace.status === "active" || workspace.status === "paused")
      && canManageWorkspace(currentUser, workspaceStaff || []),
  );
  const openLedgerConfiguration = useCallback((overview: WorkspaceLedgerOverview) => {
    if (!canToggleWorkspace || threadRef) return;
    setLedgerConfiguration({
      initialContractIds: configuredLedgerContractIds(workspace?.settings)
        ?? overview.ledgers.map((ledger) => ledger.contract_id),
    });
  }, [canToggleWorkspace, threadRef, workspace?.settings]);
  const handleLedgersConfigured = useCallback(() => {
    setLedgerConfiguration(null);
    toast.success(t("component.workspace_chat.ledger_configuration_saved"));
    void queryClient.invalidateQueries({ queryKey: ["workspaces"] });
    void queryClient.invalidateQueries({ queryKey: ["workspace", workspaceId] });
    void queryClient.invalidateQueries({
      queryKey: ["workspace-ledger-overview", workspaceId],
    });
  }, [queryClient, toast, workspaceId]);
  const workspaceAutonomyGoalsQuery = useQuery({
    queryKey: ["workspace-goals", workspaceId, "active"],
    queryFn: () => api.goals.list({ workspace_id: workspaceId, status: "active", limit: 20 }),
    enabled: Boolean(canToggleWorkspace && supportingQueriesEnabled && autonomyGoalsWanted),
    staleTime: 30_000,
  });
  const workspaceAutonomyGoals = (
    workspaceAutonomyGoalsQuery.data?.items || []
  ) as WorkspaceAutonomyGoal[];

  useEffect(() => {
    setAutonomyGoalEditor(null);
    setAutonomyGoalToDelete(null);
    setAutonomyGoalsWanted(false);
    autonomyGoalEditorOriginRef.current = null;
  }, [workspaceId]);

  const saveWorkspaceAutonomyGoal = useMutation({
    mutationFn: (editor: WorkspaceAutonomyGoalEditor) => {
      const title = editor.title.trim();
      if (editor.id) return api.goals.update(editor.id, { title });
      return api.goals.create({ workspace_id: workspaceId, title, target_value: 1 });
    },
    onSuccess: async (_goal, editor) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["workspace-goals", workspaceId] }),
        queryClient.invalidateQueries({ queryKey: ["workspace-goals-graph", workspaceId] }),
        queryClient.invalidateQueries({ queryKey: ["goals"] }),
      ]);
      closeAutonomyGoalEditor(editor.id
        ? { kind: "edit", goalId: editor.id }
        : { kind: "add" });
      toast.success(t(
        editor.id
          ? "page.workspace_detail.goal_updated"
          : "page.workspace_detail.goals_saved",
      ));
    },
    onError: (error: Error) => {
      toast.error(t("page.workspace_detail.failed_to_update_goal"), error.message);
    },
  });

  const deleteWorkspaceAutonomyGoal = useMutation({
    mutationFn: (goal: WorkspaceAutonomyGoal) => api.goals.delete(goal.id),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["workspace-goals", workspaceId] }),
        queryClient.invalidateQueries({ queryKey: ["workspace-goals-graph", workspaceId] }),
        queryClient.invalidateQueries({ queryKey: ["goals"] }),
      ]);
      setAutonomyGoalEditor(null);
      setAutonomyGoalToDelete(null);
      toast.success(t("component.workspace_chat.goal_deleted"));
    },
  });

  // Props override fetched data when a parent already owns the query.
  const mappings = agentMappings || fetchedMappings || [];

  // Build subscription → agent lookup
  const subToAgent = useMemo(() => {
    const map = new Map<string, AgentInfo>();
    for (const m of mappings) {
      if (m.agent) {
        map.set(m.id, {
          id: m.agent.id,
          name: m.agent.name,
          avatar_url: m.agent.avatar_url || undefined,
          avatar_seed: m.agent.avatar_seed,
        });
      }
    }
    return map;
  }, [mappings]);

  const agentList = useMemo(() => {
    const seen = new Map<string, AgentInfo>();
    subToAgent.forEach((a) => {
      if (!seen.has(a.id)) seen.set(a.id, a);
    });
    for (const agent of appViewQuery.data?.agent_options || []) {
      if (!seen.has(agent.id)) seen.set(agent.id, { id: agent.id, name: agent.name });
    }
    return Array.from(seen.values());
  }, [subToAgent, appViewQuery.data?.agent_options]);
  const humanMembers = useMemo<WorkspaceStaff[]>(() => {
    const byUserId = new Map<string, WorkspaceStaff>();
    for (const member of workspaceStaff || []) {
      if (member.status && member.status !== "active") continue;
      if (!member.user_id) continue;
      byUserId.set(member.user_id, member);
    }
    if (currentUser?.id && !byUserId.has(currentUser.id)) {
      byUserId.set(currentUser.id, {
        id: `current-user-${currentUser.id}`,
        workspace_id: workspaceId,
        user_id: currentUser.id,
        display_name: currentUserName,
        email: currentUser.email,
        avatar_url: currentUser.avatar_url,
        role: "member",
        status: "active",
      });
    }
    return Array.from(byUserId.values()).sort((left, right) => {
      if (left.user_id === currentUser?.id) return -1;
      if (right.user_id === currentUser?.id) return 1;
      return String(left.display_name || left.email || "").localeCompare(
        String(right.display_name || right.email || ""),
      );
    });
  }, [currentUser, currentUserName, workspaceId, workspaceStaff]);
  const workspaceParticipantCount = humanMembers.length + agentList.length;

  const mentionOptions = useMemo<MentionOption[]>(
    () =>
      agentList.map((agent) => ({
        id: agent.id,
        type: "agent",
        name: agent.name,
        avatarUrl: agent.avatar_url,
        avatarSeed: agentAvatarSeed(agent),
        workspace_id: workspaceId,
        workspace_name: workspaceName,
      })),
    [agentList, workspaceId, workspaceName],
  );
  const selectedMentions = useMemo<MentionOption[]>(
    () =>
      mentionAgent
        ? [
            {
              id: mentionAgent.id,
              type: "agent",
              name: mentionAgent.name,
              avatarUrl: mentionAgent.avatar_url,
              avatarSeed: agentAvatarSeed(mentionAgent),
            },
          ]
        : [],
    [mentionAgent],
  );

  const simulationRuntime = useWorkspaceSimulationRuntime({
    enabled: showSimulationRuntime,
    workspaceId,
  });

  const latestAgentQuickViewRequestRef = useRef(0);

  const openAgentQuickView = async (agent: AgentInfo) => {
    const requestId = ++latestAgentQuickViewRequestRef.current;
    openDetail({
      icon: (
        <UserAvatar
          name={agent.name}
          avatarUrl={agent.avatar_url}
          type="agent"
          seed={agentAvatarSeed(agent)}
          size={48}
        />
      ),
      title: agent.name,
      subtitle: t("component.workspace_chat.loading"),
      body: <LoadingSpinner size={20} />,
    });
    // Discard the late result if a newer chip click superseded this one, or
    // if the user already closed the drawer while the fetch was in flight
    // (re-calling openDetail would pop it back open).
    const isStale = () =>
      latestAgentQuickViewRequestRef.current !== requestId ||
      useDetailStore.getState().payload === null;
    try {
      const full: Agent = await api.agents.get(agent.id);
      if (isStale()) return;
      const tags = Array.isArray(full.tags) ? full.tags : [];
      const readOnlyTemplate = full.is_template && !full.entity_id;
      openDetail({
        icon: (
          <UserAvatar
            name={full.name}
            avatarUrl={full.avatar_url}
            type="agent"
            seed={agentAvatarSeed(full)}
            size={48}
          />
        ),
        title: full.name,
        subtitle: full.category || undefined,
        badges: (
          <>
            <StatusBadge
              type={full.status === "active" ? "active" : "inactive"}
              dot
              pulse={full.status === "active"}
            >
              {full.status === "active" ? t("page.agents.live") : t("page.agents.off")}
            </StatusBadge>
            {tags.slice(0, 4).map((tag, i) => (
              <Chip key={`${full.id}-chip-${tag}-${i}`} variant="slate" size="sm">
                {tag}
              </Chip>
            ))}
          </>
        ),
        body: <p style={{ margin: 0, color: "var(--text-default)" }}>{full.description}</p>,
        primaryAction: readOnlyTemplate
          ? undefined
          : {
              label: t("page.agents.manage"),
              onClick: () => {
                closeDetail();
                navigate(`/agents/${full.id}`);
              },
            },
        secondaryActions: readOnlyTemplate
          ? undefined
          : [
              {
                label: t("action.edit"),
                icon: <IconEdit size={16} />,
                onClick: () => {
                  closeDetail();
                  openAgentEditModal(full.id);
                },
              },
            ],
      });
    } catch {
      if (isStale()) return;
      openDetail({
        icon: (
          <UserAvatar
            name={agent.name}
            avatarUrl={agent.avatar_url}
            type="agent"
            seed={agentAvatarSeed(agent)}
            size={48}
          />
        ),
        title: agent.name,
        body: (
          <p style={{ margin: 0, color: "var(--text-muted)" }}>
            {t("component.workspace_chat.failed_to_load_agent_details")}
          </p>
        ),
      });
    }
  };

  const workspaceAgentsLoading =
    !agentMappings &&
    fetchedMappingsLoading;

  const [wsMessages, setWsMessages] = useState<WsMessage[]>([]);
  // A request an App entry sent to an Agent is listed in Recent outputs, and
  // its questions in Needs you: refresh them when one arrives, when its Agent
  // asks something, and when a turn starts or ends.
  const appRequestIds = useMemo(
    () => wsMessages.filter((message) => message.meta?.workspace_app_action).map((message) => message.id).join(","),
    [wsMessages],
  );
  useEffect(() => {
    if (!appRequestIds && !runtimeHumanInput) return;
    void queryClient.invalidateQueries({ queryKey: ["workspace-app-section", workspaceId] });
  }, [appRequestIds, runtimeHumanInput?.requestId, streaming, queryClient, workspaceId]);
  const [voiceConversationId, setVoiceConversationId] = useState<string | null>(null);
  const {
    hydrateConversation: hydrateMessageFeedback,
    submit: submitMessageFeedback,
    values: messageFeedback,
  } = useChatMessageFeedback(currentUser?.id);
  const [agentGreetingPlayback, setAgentGreetingPlayback] =
    useState<AgentGreetingPlayback | null>(null);
  const [workspaceHistoryState, setWorkspaceHistoryState] = useState({
    hasMore: false,
    nextCursor: null as string | null,
  });
  const [loadingOlderMessages, setLoadingOlderMessages] = useState(false);
  const olderPageRequestRef = useRef<symbol | null>(null);
  const workspaceLifecycleTransitionIdRef = useRef<string | null>(null);

  useLayoutEffect(() => {
    setLoadingOlderMessages(false);
    return () => { olderPageRequestRef.current = null; };
  }, [streamSessionKey]);

  // Stream admission/recovery can fill in conversationId for the same history.
  // Only switching Workspace or thread changes the timeline's scope.
  useEffect(() => {
    workspaceLifecycleTransitionIdRef.current = null;
    realtimeAgentGreetingIdsRef.current = new Set();
    setRealtimeStrategistActivityIds(new Set());
    setRealtimeStrategistActivityById(new Map());
    strategistActivityReconciliationStateRef.current = new Map();
    agentGreetingPlaybackStartedRef.current = false;
    setWsMessages([]);
    setAgentGreetingPlayback(null);
    setWorkspaceHistoryState({ hasMore: false, nextCursor: null });
    setLoadingOlderMessages(false);
    setVoiceConversationId(null);
  }, [workspaceId, threadRef?.kind, threadRef?.id]);


  useEffect(() => {
    if (!workspaceMessagesPage) return;
    if (workspaceMessagesPage.conversation_id) {
      void recoverRuntimeChatSession(
        workspaceMessagesPage.conversation_id, [], streamSessionKey,
      ).catch(() => {});
    }
    const items = workspaceMessagesPage.items || [];
    setWsMessages((prev) =>
      mergeWorkspaceMessages(
        // When the server says this page carries every open action card, any
        // open card we still remember but it did not send has been answered
        // (from another tab, another device, or by the system). Merge-by-id
        // can only overwrite what it is handed, so mark those closed here or
        // they stay "waiting" until a reload.
        workspaceMessagesPage.open_actions_complete
          ? closeActionsMissingFrom(prev, items)
          : prev,
        items,
      ),
    );
    setWorkspaceHistoryState({
      hasMore: Boolean(workspaceMessagesPage.has_more),
      nextCursor: workspaceMessagesPage.next_cursor || null,
    });
  }, [workspaceMessagesPage, streamSessionKey]);

  useEffect(() => {
    if (attentionMessageQuery.data && workspaceMessagesPage) {
      setWsMessages((current) => mergeWorkspaceMessages(current, [attentionMessageQuery.data]));
    }
  }, [attentionMessageQuery.data, workspaceMessagesPage]);

  const handleLoadOlderMessages = useCallback(async () => {
    if (
      !workspaceHistoryState.hasMore ||
      !workspaceHistoryState.nextCursor ||
      loadingOlderMessages || olderPageRequestRef.current
    ) {
      return;
    }
    pauseAutoFollow();
    const request = Symbol();
    olderPageRequestRef.current = request;
    setLoadingOlderMessages(true);
    try {
      const page = await api.workspaces.chat.listMessagesPage(workspaceId, {
        limit: WORKSPACE_CHAT_PAGE_SIZE,
        thread_ref_kind: threadRef?.kind,
        thread_ref_id: threadRef?.id,
        before: workspaceHistoryState.nextCursor,
      });
      if (olderPageRequestRef.current !== request) return;
      preserveHistoryAnchor();
      setWsMessages((prev) =>
        mergeWorkspaceMessages(page.items || [], prev),
      );
      setWorkspaceHistoryState({
        hasMore: Boolean(page.has_more),
        nextCursor: page.next_cursor || null,
      });
    } catch {
      // request() already reports API failures; keep the timeline stable.
    } finally {
      if (olderPageRequestRef.current === request) {
        olderPageRequestRef.current = null;
        setLoadingOlderMessages(false);
      }
    }
  }, [
    loadingOlderMessages,
    pauseAutoFollow,
    preserveHistoryAnchor,
    threadRef?.id,
    threadRef?.kind,
    workspaceHistoryState.hasMore,
    workspaceHistoryState.nextCursor,
    workspaceId,
  ]);

  // Scrolling up near the top reads the next older page. The button stays for
  // when the history is too short to scroll.
  const loadOlderOnScrollRef = useRef(handleLoadOlderMessages);
  loadOlderOnScrollRef.current = handleLoadOlderMessages;
  useEffect(() => {
    // Listened to from the document: the chat body comes and goes with the App view.
    let lastTop = 0;
    const onScroll = (event: Event) => {
      const body = chatBodyRef.current;
      if (!body || event.target !== body) return;
      const top = body.scrollTop;
      if (top < lastTop && top < WORKSPACE_CHAT_LOAD_OLDER_WITHIN_PX) void loadOlderOnScrollRef.current();
      lastTop = top;
    };
    document.addEventListener("scroll", onScroll, { capture: true, passive: true });
    return () => document.removeEventListener("scroll", onScroll, { capture: true });
  }, [chatBodyRef]);

  // The page identifies this Workspace/thread's conversation. Pinned action
  // cards can belong to other threads and must never redirect new messages.
  // Before the first history refresh, the stream receipt owns the new ID.
  const wsConversationId = workspaceMessagesPage?.conversation_id || conversationId || null;
  const voiceScopeConversationId = voiceConversationId || wsConversationId;
  const activeConversationId = wsConversationId || undefined;
  const remoteRunInFlight = !streaming && hasActiveWorkspaceChatStream(
    workspaceMessagesPage?.items || [],
    workspaceMessagesPage?.conversation_id,
    workspaceMessagesPage?.has_active_runtime_run,
  );
  const initiativeConversationId =
    conversationId || workspaceMessagesPage?.conversation_id || undefined;

  const feedbackConversationScope = useMemo(() => {
    const ids = new Set<string>();
    if (conversationId) ids.add(conversationId);
    for (const message of wsMessages as WsMessage[]) {
      if (message.conversation_id) ids.add(message.conversation_id);
    }
    for (const message of localMsgs) {
      if (message.conversation_id) ids.add(message.conversation_id);
    }
    return Array.from(ids).sort().join(",");
  }, [conversationId, localMsgs, wsMessages]);

  useEffect(() => {
    const conversationIds = feedbackConversationScope.split(",").filter(Boolean);
    if (!conversationIds.length) return;
    void Promise.all(
      conversationIds.map((id) => hydrateMessageFeedback(id)),
    ).catch(() => {});
  }, [feedbackConversationScope, hydrateMessageFeedback]);

  const appendWorkspaceLifecycleActivity = useCallback(
    (
      body: string,
      phase: "starting" | "pausing" | "completed" | "failed",
      action: WorkspaceLifecycleAction,
      transitionId?: string,
      persistedMessageId?: string,
    ) => {
      const activity = createWorkspaceLifecycleActivityMessage(
        workspaceId,
        wsConversationId || conversationId,
        body,
        phase,
        action,
        persistedMessageId || transitionId,
      );
      setWsMessages((prev) => {
        // A server receipt can arrive through WebSocket before the mutation
        // response. Remove that copy before re-keying the optimistic row so a
        // refetch cannot leave two lifecycle cards for one transition.
        const next = prev.filter(
          (message) => !persistedMessageId || message.id === transitionId || message.id !== persistedMessageId,
        );
        const existingIndex = transitionId
          ? next.findIndex((message) => message.id === transitionId)
          : -1;
        if (existingIndex === -1) return mergeWorkspaceMessages(next, [activity]);

        const previous = next[existingIndex];
        next[existingIndex] = {
          ...previous,
          id: persistedMessageId || previous.id,
          body: activity.body,
          created_at: activity.created_at,
          updated_at: activity.updated_at,
          meta: {
            ...(previous.meta || {}),
            ...activity.meta,
          },
        };
        return next;
      });
    },
    [conversationId, workspaceId, wsConversationId],
  );

  type WorkspaceLifecycleMutationVariables = {
    action: WorkspaceLifecycleAction;
    transitionId: string;
    withGoal?: boolean;
  };
  type WorkspaceLifecycleMutationContext = WorkspaceLifecycleMutationVariables & {
    workspaceId: string;
    timelineKey: string;
  };

  const toggleWorkspaceLifecycle = useMutation({
    mutationFn: async ({
      action,
      transitionId,
    }: WorkspaceLifecycleMutationVariables) => {
      if (action === "pause") return api.workspaces.pause(workspaceId, transitionId);
      return api.workspaces.resume(workspaceId, transitionId);
    },
    onMutate: ({
      action,
      transitionId,
      withGoal,
    }): WorkspaceLifecycleMutationContext => {
      workspaceLifecycleTransitionIdRef.current = transitionId;
      appendWorkspaceLifecycleActivity(
        action === "start"
          ? t(
              withGoal === false
                ? "component.workspace_chat.workspace_runtime_starting_without_goals"
                : "component.workspace_chat.workspace_runtime_starting",
            )
          : t("component.workspace_chat.workspace_runtime_pausing"),
        action === "start" ? "starting" : "pausing",
        action,
        transitionId,
      );
      return {
        action,
        transitionId,
        withGoal,
        workspaceId,
        timelineKey: streamSessionKey,
      };
    },
    onSuccess: (
      result,
      variables,
      mutationContext?: WorkspaceLifecycleMutationContext,
    ) => {
      const context = mutationContext || {
        ...variables,
        workspaceId,
        timelineKey: streamSessionKey,
      };
      const targetWorkspaceId = context.workspaceId;
      const nextStatus = String(
        result?.status || (context.action === "pause" ? "paused" : "active"),
      );
      const nextHeartbeatEnabled = context.action === "start";
      queryClient.setQueryData<Workspace[]>(["workspaces"], (current) =>
        current?.map((item) =>
          item.id === targetWorkspaceId
            ? { ...item, status: nextStatus, heartbeat_enabled: nextHeartbeatEnabled }
            : item,
        ),
      );
      queryClient.setQueryData<Workspace>(["workspace", targetWorkspaceId], (current) =>
        current
          ? { ...current, status: nextStatus, heartbeat_enabled: nextHeartbeatEnabled }
          : current,
      );
      void queryClient.invalidateQueries({ queryKey: ["workspaces"] });
      void queryClient.invalidateQueries({ queryKey: ["workspace", targetWorkspaceId] });
      void queryClient.invalidateQueries({ queryKey: ["workspace-app-view", targetWorkspaceId] });
      void queryClient.invalidateQueries({ queryKey: ["workspace-heartbeat", targetWorkspaceId] });
      void queryClient.invalidateQueries({ queryKey: ["workspace-activity", targetWorkspaceId] });
      void queryClient.invalidateQueries({ queryKey: ["workspace-chat", targetWorkspaceId] });
      if (context.action === "start") {
        void queryClient.invalidateQueries({ queryKey: ["workspace-goals", targetWorkspaceId] });
        void queryClient.invalidateQueries({ queryKey: ["workspace-goals-graph", targetWorkspaceId] });
        void queryClient.invalidateQueries({ queryKey: ["goals"] });
      }
      const isCurrentTimeline =
        context.workspaceId === workspaceId && context.timelineKey === streamSessionKey;
      if (isCurrentTimeline) {
        appendWorkspaceLifecycleActivity(
          context.action === "pause"
            ? t("component.workspace_chat.workspace_runtime_paused")
            : t(
                result?.use_goals === false
                  ? "component.workspace_chat.workspace_runtime_started_without_goals"
                  : "component.workspace_chat.workspace_runtime_started",
              ),
          "completed",
          context.action,
          context.transitionId,
          result?.lifecycle_message_id,
        );
      }
      if (workspaceLifecycleTransitionIdRef.current === context.transitionId) {
        workspaceLifecycleTransitionIdRef.current = null;
      }
      if (!isCurrentTimeline) return;
      toast.success(
        context.action === "pause"
          ? t("page.workspace_detail.workspace_paused")
          : t("page.workspace_detail.workspace_resumed"),
      );
    },
    onError: (
      err: Error,
      _variables,
      mutationContext?: WorkspaceLifecycleMutationContext,
    ) => {
      if (!mutationContext) return;
      const isCurrentTimeline =
        mutationContext.workspaceId === workspaceId &&
        mutationContext.timelineKey === streamSessionKey;
      if (isCurrentTimeline) {
        appendWorkspaceLifecycleActivity(
          mutationContext.action === "pause"
            ? t("component.workspace_chat.workspace_runtime_pause_failed")
            : t("component.workspace_chat.workspace_runtime_start_failed"),
          "failed",
          mutationContext.action,
          mutationContext.transitionId,
        );
      }
      if (workspaceLifecycleTransitionIdRef.current === mutationContext.transitionId) {
        workspaceLifecycleTransitionIdRef.current = null;
      }
      if (!isCurrentTimeline) return;
      toast.error(t("page.dashboard.failed"), err.message);
    },
  });
  const workspaceLifecycleActionLabel = toggleWorkspaceLifecycle.isPending
    ? t("component.workspace_chat.updating_workspace_runtime")
    : autonomousRunning
      ? t("component.workspace_chat.pause_workspace_runtime")
      : workspace?.status === "paused"
        ? t("component.workspace_chat.resume_workspace_runtime")
        : t("component.workspace_chat.start_workspace_runtime");
  const startWorkspaceAutonomy = (close: () => void) => {
    const transitionId = `local-workspace-lifecycle-${workspaceId}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    toggleWorkspaceLifecycle.mutate({
      action: "start",
      transitionId,
      withGoal: workspaceAutonomyGoalsQuery.isSuccess
        ? workspaceAutonomyGoals.length > 0
        : undefined,
    }, { onSuccess: close });
  };
  const runWorkspaceLifecycleFromPanel = (close: () => void) => {
    if (!autonomousRunning) {
      startWorkspaceAutonomy(close);
      return;
    }
    const transitionId = `local-workspace-lifecycle-${workspaceId}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    toggleWorkspaceLifecycle.mutate({
      action: "pause",
      transitionId,
    }, { onSuccess: close });
  };

  const autonomyGoalEditorForm = autonomyGoalEditor ? (
    <form
      className="workspace-chat-autonomy-editor"
      data-existing-goal={Boolean(autonomyGoalEditor.id)}
      aria-label={autonomyGoalEditor.id
        ? t("component.workspace_chat.autonomy_goal_edit_label")
        : t("page.goal_explorer.add_goal")}
      onSubmit={(event) => {
        event.preventDefault();
        if (!autonomyGoalEditor.title.trim() || saveWorkspaceAutonomyGoal.isPending) return;
        saveWorkspaceAutonomyGoal.mutate(autonomyGoalEditor);
      }}
    >
      <Input
        className="workspace-chat-autonomy-editor-input"
        ariaLabel={t("component.workspace_chat.goal_title_label")}
        placeholder={t("component.workspace_chat.autonomy_goal_placeholder")}
        value={autonomyGoalEditor.title}
        onChange={(event) => setAutonomyGoalEditor({
          ...autonomyGoalEditor,
          title: event.target.value,
        })}
        onKeyDown={(event) => {
          if (event.key !== "Escape") return;
          event.preventDefault();
          event.stopPropagation();
          closeAutonomyGoalEditor();
        }}
        disabled={saveWorkspaceAutonomyGoal.isPending}
        autoFocus
        required
        maxLength={200}
      />
      {autonomyGoalEditor.id && (
        <button
          type="button"
          className="workspace-chat-autonomy-editor-action workspace-chat-autonomy-editor-action--delete"
          aria-label={t("component.workspace_chat.delete_goal")}
          disabled={saveWorkspaceAutonomyGoal.isPending}
          onClick={() => {
            const persistedGoal = workspaceAutonomyGoals.find(
              (goal) => goal.id === autonomyGoalEditor.id,
            );
            setAutonomyGoalToDelete(persistedGoal || {
              id: autonomyGoalEditor.id as string,
              title: autonomyGoalEditor.title,
            });
          }}
        >
          <IconTrash size={15} />
        </button>
      )}
      <button
        type="submit"
        className="workspace-chat-autonomy-editor-action workspace-chat-autonomy-editor-action--save"
        aria-label={t("component.workspace_chat.save_goal")}
        disabled={!autonomyGoalEditor.title.trim() || saveWorkspaceAutonomyGoal.isPending}
      >
        {saveWorkspaceAutonomyGoal.isPending ? (
          <LoadingSpinner size={14} />
        ) : (
          <IconCheck size={15} />
        )}
      </button>
      <button
        type="button"
        className="workspace-chat-autonomy-editor-action"
        aria-label={t("component.workspace_chat.cancel_goal_edit")}
        disabled={saveWorkspaceAutonomyGoal.isPending}
        onClick={() => closeAutonomyGoalEditor()}
      >
        <IconClose size={15} />
      </button>
    </form>
  ) : null;

  // Resolve typing user ids → display names from messages we already have.
  const memberNames = useMemo(() => {
    const map = new Map<string, string>();
    for (const m of wsMessages as WsMessage[]) {
      if (m.author_user_id && m.author_user_name) {
        map.set(m.author_user_id, m.author_user_name);
      }
    }
    return map;
  }, [wsMessages]);

  // Live "X is typing…" — other members only.
  const [typingUserIds, setTypingUserIds] = useState<string[]>([]);
  const typingTimersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const lastTypingSentRef = useRef(0);

  const handleTyping = useCallback(
    (data: Record<string, any>) => {
      const uid = data?.user_id;
      if (!uid || uid === currentUser?.id) return;
      if (!wsConversationId || data?.conversation_id !== wsConversationId) return;
      setTypingUserIds((prev) => (prev.includes(uid) ? prev : [...prev, uid]));
      if (typingTimersRef.current[uid]) clearTimeout(typingTimersRef.current[uid]);
      typingTimersRef.current[uid] = setTimeout(() => {
        setTypingUserIds((prev) => prev.filter((x) => x !== uid));
        delete typingTimersRef.current[uid];
      }, 4000);
    },
    [currentUser?.id, wsConversationId],
  );

  useEffect(
    () => () => {
      Object.values(typingTimersRef.current).forEach(clearTimeout);
    },
    [],
  );

  const typingLabel = useMemo(() => {
    if (typingUserIds.length === 0) return null;
    if (typingUserIds.length === 1) {
      const name = memberNames.get(typingUserIds[0]) || t("page.users.role_member");
      return t("component.workspace_chat.is_typing").replace("{name}", name);
    }
    return t("component.workspace_chat.several_typing");
  }, [typingUserIds, memberNames]);

  // WebSocket: auto-refresh + typing
  const { sendTyping } = useWebSocket({
    onWorkspaceChatMessage: useCallback(
      (data: Record<string, any>) => {
        if (data.workspace_id === workspaceId) {
          if (data.agent_greeting === true && data.message_id) {
            realtimeAgentGreetingIdsRef.current.add(String(data.message_id));
          }
          if (
            isWorkspaceMainChat &&
            data.message_kind === "strategist_activity" &&
            data.message_id &&
            data.strategist_activity &&
            typeof data.strategist_activity === "object"
          ) {
            const messageId = String(data.message_id);
            const activity = data.strategist_activity as Record<string, any>;
            const terminalActivity = isStrategistActivityTerminalState(
              activity.state,
            );
            const loadedActivity = (wsMessages as WsMessage[]).find(
              (message) => message.id === messageId,
            )?.meta?.strategist_activity;
            const reconciliationStopped = Boolean(
              activity.state === "running" &&
                strategistActivityReconciliationStopped(loadedActivity),
            );
            if (!reconciliationStopped) {
              setRealtimeStrategistActivityById((current) => {
                const currentActivity = current.get(messageId);
                if (!canApplyStrategistActivityState(
                  currentActivity?.state,
                  activity.state,
                )) {
                  return current;
                }
                const next = new Map(current);
                next.set(messageId, {
                  ...(currentActivity || {}),
                  ...activity,
                });
                return next;
              });
              if (activity.state === "running") {
                setRealtimeStrategistActivityIds((current) => {
                  if (current.has(messageId)) return current;
                  const next = new Set(current);
                  next.add(messageId);
                  return next;
                });
              }
            }
            if (terminalActivity) {
              strategistActivityReconciliationStateRef.current.delete(messageId);
              // A terminal event is emitted after the database commit. Apply
              // it to the local union as well as the realtime overlay so a
              // message that has aged out of the latest 75-row refetch cannot
              // remain locally "running" forever.
              setWsMessages((current) =>
                applyStrategistActivityTransition(
                  current,
                  messageId,
                  activity,
                ),
              );
            }
          }
          if (data.action_resolved && data.resolved_message_id) {
            // Answered from the run bar, the App page or another tab: the card
            // may be older than the refetched page, so close the loaded copy.
            const resolvedId = String(data.resolved_message_id);
            setWsMessages((current) =>
              current.map((message) =>
                message.id === resolvedId && !message.resolved_at
                  ? {
                      ...message,
                      resolved_at:
                        typeof data.resolved_at === "string"
                          ? data.resolved_at
                          : new Date().toISOString(),
                      resolution: data.resolution ?? message.resolution,
                    }
                  : message,
              ),
            );
          }
          const loadedMessage = (wsMessages as WsMessage[]).find(
            (message) => message.id === data.message_id,
          );
          const changedRunId = workflowRunIdForMessage(
            loadedMessage || {
              id: String(data.message_id || ""),
              meta: { workflow_run_id: data.workflow_run_id },
            },
          );
          // A run's row moves on each step's announcement without reading the
          // chat again; an ending or a question on the row itself is read again.
          const progressed = loadedMessage && data.message_kind === "workflow_activity" && data.workflow_progress
            ? (data.has_pending_action ? null : applyWorkflowProgress(loadedMessage, data.workflow_progress))
            : undefined;
          if (progressed) {
            const updatedAt = new Date().toISOString();
            setWsMessages((current) =>
              current.map((message) =>
                message.id === progressed.id ? { ...progressed, updated_at: updatedAt } : message,
              ),
            );
          }
          const refreshPlan = workspaceRealtimeRefreshPlan({
            messageKind: typeof data.message_kind === "string"
              ? data.message_kind
              : null,
            isKnownMessage: Boolean(loadedMessage),
            workflowRunId: changedRunId,
            progressApplied: progressed === undefined ? undefined : Boolean(progressed),
          });
          if (refreshPlan.invalidateChat) {
            void queryClient.invalidateQueries({
              queryKey: ["workspace-chat", workspaceId],
            });
          }
          if (refreshPlan.workflowRunId) {
            workflowRunInvalidationScheduler.schedule(refreshPlan.workflowRunId);
          }
        }
      },
      [
        isWorkspaceMainChat,
        workspaceId,
        queryClient,
        workflowRunInvalidationScheduler,
        wsMessages,
      ],
    ),
    onTaskUpdate: useCallback(
      (data: Record<string, any>) => {
        const taskId = String(data.task_id || data.id || "");
        const status = typeof data.status === "string" ? data.status : "";
        if (!taskId || !status) return;
        // A Task this conversation shows changed state: its label re-reads
        // the live status instead of waiting for a page refresh.
        const stale = wsMessages.some((msg) =>
          taskRefs(msg).some((ref) => ref.id === taskId && ref.status !== status),
        );
        if (stale) {
          void queryClient.invalidateQueries({
            queryKey: ["workspace-chat", workspaceId],
          });
        }
      },
      [queryClient, workspaceId, wsMessages],
    ),
    onTyping: handleTyping,
  });

  const completeRealtimeStrategistActivityStream = useCallback(
    (messageId: string) => {
      setRealtimeStrategistActivityIds((current) => {
        if (!current.has(messageId)) return current;
        const next = new Set(current);
        next.delete(messageId);
        return next;
      });
    },
    [],
  );

  const strategistActivityReconciliationIdsKey = useMemo(() => {
    const stoppedMessageIds = new Set(
      (wsMessages as WsMessage[])
        .filter((message) =>
          strategistActivityReconciliationStopped(
            message.meta?.strategist_activity,
          ),
        )
        .map((message) => message.id),
    );
    const ids = new Set<string>(
      Array.from(realtimeStrategistActivityById.keys()).filter(
        (messageId) => !stoppedMessageIds.has(messageId),
      ),
    );
    for (const message of wsMessages as WsMessage[]) {
      if (
        message.meta?.strategist_activity?.state === "running" &&
        !strategistActivityReconciliationStopped(
          message.meta?.strategist_activity,
        )
      ) {
        ids.add(message.id);
      }
    }
    return Array.from(ids).sort().join(",");
  }, [realtimeStrategistActivityById, wsMessages]);

  useEffect(() => {
    if (!isWorkspaceMainChat || !strategistActivityReconciliationIdsKey) return;
    const reconciliationWorkspaceId = workspaceId;
    const messageIds = strategistActivityReconciliationIdsKey.split(",");
    const missingMessageIds = new Set<string>();
    const terminalMessageIds = new Set<string>();
    let cancelled = false;
    let timer: number | null = null;
    const reconciliationAbortController = new AbortController();
    const reconciliationState =
      strategistActivityReconciliationStateRef.current;
    const reconciliationStartedAt = Date.now();
    messageIds.forEach((messageId) => {
      if (!reconciliationState.has(messageId)) {
        reconciliationState.set(messageId, {
          startedAt: reconciliationStartedAt,
          attempt: 0,
        });
      }
    });

    const stopRemainingReconciliation = (remainingMessageIds: string[]) => {
      if (
        cancelled ||
        strategistActivityWorkspaceIdRef.current !== reconciliationWorkspaceId ||
        remainingMessageIds.length === 0
      ) {
        return;
      }
      const stoppedAt = new Date().toISOString();
      const remainingMessageIdSet = new Set(remainingMessageIds);
      setWsMessages((current) => {
        let changed = false;
        const next = current.map((message) => {
          const activity = message.meta?.strategist_activity;
          if (
            !remainingMessageIdSet.has(message.id) ||
            activity?.state !== "running" ||
            strategistActivityReconciliationStopped(activity)
          ) {
            return message;
          }
          changed = true;
          return {
            ...message,
            meta: {
              ...(message.meta || {}),
              strategist_activity: {
                ...activity,
                reconciliation_stopped_at: stoppedAt,
              },
            },
          };
        });
        return changed ? next : current;
      });
      setRealtimeStrategistActivityIds((current) => {
        const next = new Set(current);
        remainingMessageIds.forEach((messageId) => next.delete(messageId));
        return next;
      });
      setRealtimeStrategistActivityById((current) => {
        const next = new Map(current);
        remainingMessageIds.forEach((messageId) => next.delete(messageId));
        return next;
      });
      remainingMessageIds.forEach((messageId) => {
        reconciliationState.delete(messageId);
      });
    };

    const reconcile = async () => {
      if (cancelled || reconciliationAbortController.signal.aborted) return;
      const roundAbortController = new AbortController();
      const abortRound = () => roundAbortController.abort();
      reconciliationAbortController.signal.addEventListener("abort", abortRound, {
        once: true,
      });
      const roundTimeout = window.setTimeout(
        abortRound,
        STRATEGIST_ACTIVITY_RECONCILE_TIMEOUT_MS,
      );
      try {
        await Promise.all(
          messageIds
            .filter((messageId) => !missingMessageIds.has(messageId))
            .map(async (messageId) => {
              try {
                const message = await api.workspaces.chat.getMessage(
                  reconciliationWorkspaceId,
                  messageId,
                  roundAbortController.signal,
                ) as WsMessage;
                if (
                  cancelled ||
                  strategistActivityWorkspaceIdRef.current !== reconciliationWorkspaceId
                ) {
                  return;
                }
                const activity = message.meta?.strategist_activity;
                setWsMessages((current) => {
                  const loaded = current.find((item) => item.id === messageId);
                  if (!canApplyStrategistActivityState(
                    loaded?.meta?.strategist_activity?.state,
                    activity?.state,
                  )) {
                    return current;
                  }
                  return mergeWorkspaceMessages(current, [message]);
                });
                if (isStrategistActivityTerminalState(activity?.state)) {
                  terminalMessageIds.add(messageId);
                  reconciliationState.delete(messageId);
                  setRealtimeStrategistActivityById((current) => {
                    if (!canApplyStrategistActivityState(
                      current.get(messageId)?.state,
                      activity?.state,
                    )) {
                      return current;
                    }
                    const next = new Map(current);
                    next.set(messageId, {
                      ...(current.get(messageId) || {}),
                      ...activity,
                    });
                    return next;
                  });
                }
              } catch (error) {
                if (
                  !cancelled &&
                  strategistActivityWorkspaceIdRef.current === reconciliationWorkspaceId &&
                  error instanceof ApiError &&
                  error.status === 404
                ) {
                  missingMessageIds.add(messageId);
                  reconciliationState.delete(messageId);
                  setWsMessages((current) => {
                    const next = current.filter((message) => message.id !== messageId);
                    return next.length === current.length ? current : next;
                  });
                  setRealtimeStrategistActivityIds((current) => {
                    if (!current.has(messageId)) return current;
                    const next = new Set(current);
                    next.delete(messageId);
                    return next;
                  });
                  setRealtimeStrategistActivityById((current) => {
                    if (!current.has(messageId)) return current;
                    const next = new Map(current);
                    next.delete(messageId);
                    return next;
                  });
                }
                // A transient reconciliation failure must not discard a live
                // streaming row. The next bounded poll retries the durable receipt.
              }
            }),
        );
      } finally {
        window.clearTimeout(roundTimeout);
        reconciliationAbortController.signal.removeEventListener("abort", abortRound);
        if (
          !cancelled &&
          strategistActivityWorkspaceIdRef.current === reconciliationWorkspaceId
        ) {
          const remainingMessageIds = messageIds.filter(
            (messageId) =>
              !missingMessageIds.has(messageId) &&
              !terminalMessageIds.has(messageId),
          );
          const now = Date.now();
          const expiredMessageIds = remainingMessageIds.filter(
            (messageId) =>
              now - (reconciliationState.get(messageId)?.startedAt || now) >=
              STRATEGIST_ACTIVITY_RECONCILE_MAX_MS,
          );
          stopRemainingReconciliation(expiredMessageIds);
          const retryMessageIds = remainingMessageIds.filter(
            (messageId) => !expiredMessageIds.includes(messageId),
          );
          if (retryMessageIds.length > 0) {
            const nextDelay = Math.min(
              ...retryMessageIds.map((messageId) => {
                const state = reconciliationState.get(messageId);
                return Math.min(
                  STRATEGIST_ACTIVITY_RECONCILE_MS *
                    2 ** Math.min(state?.attempt || 0, 4),
                  STRATEGIST_ACTIVITY_RECONCILE_MAX_DELAY_MS,
                );
              }),
            );
            retryMessageIds.forEach((messageId) => {
              const state = reconciliationState.get(messageId);
              if (state) state.attempt += 1;
            });
            timer = window.setTimeout(
              () => void reconcile(),
              nextDelay,
            );
          }
        }
      }
    };

    void reconcile();
    return () => {
      cancelled = true;
      reconciliationAbortController.abort();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [
    isWorkspaceMainChat,
    strategistActivityReconciliationIdsKey,
    workspaceId,
  ]);

  useEffect(() => {
    const terminalPersistedStrategistActivityIds = new Set(
      (wsMessages as WsMessage[])
        .filter((message) => {
          const state = message.meta?.strategist_activity?.state;
          return isStrategistActivityTerminalState(state);
        })
        .map((message) => message.id),
    );
    if (terminalPersistedStrategistActivityIds.size === 0) return;

    terminalPersistedStrategistActivityIds.forEach((messageId) => {
      strategistActivityReconciliationStateRef.current.delete(messageId);
    });

    setRealtimeStrategistActivityById((current) => {
      let next = current;
      for (const messageId of terminalPersistedStrategistActivityIds) {
        if (
          realtimeStrategistActivityIds.has(messageId) ||
          !current.has(messageId)
        ) {
          continue;
        }
        if (next === current) next = new Map(current);
        next.delete(messageId);
      }
      return next;
    });
  }, [realtimeStrategistActivityIds, wsMessages]);

  const sorted = useMemo(
    () =>
      [...(wsMessages as WsMessage[])].sort((a, b) => {
        const aTime = messageTimestampMs(a.created_at);
        const bTime = messageTimestampMs(b.created_at);
        const timeDelta =
          (Number.isFinite(aTime) ? aTime : 0) -
          (Number.isFinite(bTime) ? bTime : 0);
        if (timeDelta !== 0) return timeDelta;

        const rankDelta = persistedMessageSortRank(a) - persistedMessageSortRank(b);
        if (rankDelta !== 0) return rankDelta;

        return a.id.localeCompare(b.id);
      }),
    [wsMessages],
  );

  useLayoutEffect(() => {
    if (threadRef || hasAgentGreetingPlaybackCompleted(workspaceId)) return;
    const allGreetings = sorted
      .filter(isAgentGreetingMessage)
      .sort((a, b) => agentGreetingSequence(a) - agentGreetingSequence(b));
    const greetings = allGreetings.filter(
      (message) => !hasAgentGreetingMessagePlayed(workspaceId, message.id),
    );
    if (greetings.length === 0) return;

    const hasRealtimeGreeting = greetings.some((message) =>
      realtimeAgentGreetingIdsRef.current.has(message.id),
    );
    if (
      !agentGreetingPlaybackStartedRef.current &&
      !hasRealtimeGreeting &&
      !isFreshWorkspaceForAgentGreetings(workspace?.created_at)
    ) {
      return;
    }
    agentGreetingPlaybackStartedRef.current = true;

    const messageIds = greetings.map((message) => message.id);
    const expectedTotal = allGreetings.reduce((total, message) => {
      const declared = Number(message.meta?.agent_greeting_total);
      return Number.isFinite(declared) ? Math.max(total, declared) : total;
    }, greetings.length);
    setAgentGreetingPlayback((previous) => {
      if (!previous) {
        return {
          messageIds,
          activeIndex: 0,
          visibleCharacters: 0,
          expectedTotal,
        };
      }
      const nextIds = Array.from(new Set([...previous.messageIds, ...messageIds]));
      if (
        nextIds.length === previous.messageIds.length &&
        expectedTotal === previous.expectedTotal
      ) {
        return previous;
      }
      return {
        ...previous,
        messageIds: nextIds,
        expectedTotal: Math.max(previous.expectedTotal, expectedTotal),
      };
    });
  }, [sorted, threadRef, workspace?.created_at, workspaceId]);

  const activeAgentGreetingId = agentGreetingPlayback
    ? agentGreetingPlayback.messageIds[agentGreetingPlayback.activeIndex] || null
    : null;
  const activeAgentGreeting = useMemo(
    () => sorted.find((message) => message.id === activeAgentGreetingId) || null,
    [activeAgentGreetingId, sorted],
  );
  const activeAgentGreetingCharacters = useMemo(
    () => Array.from(String(activeAgentGreeting?.body || "")),
    [activeAgentGreeting?.body],
  );

  useEffect(() => {
    if (!agentGreetingPlayback || !activeAgentGreetingId || !activeAgentGreeting) return;
    const visibleCharacters = agentGreetingPlayback.visibleCharacters;
    const totalCharacters = activeAgentGreetingCharacters.length;
    const reduceMotion = prefersReducedMotion();

    if (visibleCharacters < totalCharacters) {
      const timer = window.setTimeout(() => {
        setAgentGreetingPlayback((current) => {
          if (
            !current ||
            current.messageIds[current.activeIndex] !== activeAgentGreetingId
          ) {
            return current;
          }
          if (reduceMotion) {
            return { ...current, visibleCharacters: totalCharacters };
          }
          const remaining = activeAgentGreetingCharacters
            .slice(current.visibleCharacters)
            .join("");
          const [nextChunk] = nextTypewriterSlice(remaining);
          return {
            ...current,
            visibleCharacters: Math.min(
              totalCharacters,
              current.visibleCharacters + Math.max(1, Array.from(nextChunk).length),
            ),
          };
        });
      }, reduceMotion ? 0 : TYPEWRITER_TICK_MS);
      return () => window.clearTimeout(timer);
    }

    markAgentGreetingMessagePlayed(
      workspaceId,
      activeAgentGreetingId,
      agentGreetingPlayback.expectedTotal,
    );

    const timer = window.setTimeout(() => {
      setAgentGreetingPlayback((current) => {
        if (
          !current ||
          current.messageIds[current.activeIndex] !== activeAgentGreetingId
        ) {
          return current;
        }
        return {
          ...current,
          activeIndex: current.activeIndex + 1,
          visibleCharacters: 0,
        };
      });
    }, reduceMotion ? 0 : AGENT_GREETING_BETWEEN_MESSAGE_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [
    activeAgentGreeting,
    activeAgentGreetingCharacters,
    activeAgentGreetingId,
    agentGreetingPlayback,
    workspaceId,
  ]);

  useEffect(() => {
    if (
      !agentGreetingPlayback ||
      agentGreetingPlayback.activeIndex < agentGreetingPlayback.messageIds.length
    ) {
      return;
    }
    setAgentGreetingPlayback(null);
  }, [agentGreetingPlayback]);

  // Each Workflow run is one event row; its waits stay bubbles on their messages.
  const workflowRunFold = useMemo(() => foldWorkflowRunRows(sorted), [sorted]);
  const responseSurfaceSubmissionReceipts = useMemo(
    () => collectResponseSurfaceSubmissionReceipts([...sorted, ...localMsgs]),
    [localMsgs, sorted],
  );
  const responseSurfaceSubmissionFailureMessageIds = useMemo(
    () => collectResponseSurfaceSubmissionFailureMessageIds(
      [...sorted, ...localMsgs],
      responseSurfaceSubmissionReceipts,
    ),
    [localMsgs, responseSurfaceSubmissionReceipts, sorted],
  );
  const visibleSortedMessages = useMemo(
    () => sorted.filter((msg) => (
      !isResponseSurfaceSubmissionMessage(msg, responseSurfaceSubmissionReceipts)
      && !responseSurfaceSubmissionFailureMessageIds.has(msg.id)
    ))
      .filter((msg) =>
        !isResolutionReceipt(msg)
        && !isRedundantApprovalResolutionReceipt({
          role: msg.author_kind,
          content: msg.body,
          message_kind: msg.message_kind,
          refs: msg.refs,
        }),
      ),
    [
      responseSurfaceSubmissionFailureMessageIds,
      responseSurfaceSubmissionReceipts,
      sorted,
    ],
  );
  useLayoutEffect(() => {
    if (
      !agentGreetingPlayback ||
      !hasNewerNonGreetingMessage(
        visibleSortedMessages,
        agentGreetingPlayback.messageIds,
      )
    ) {
      return;
    }

    agentGreetingPlayback.messageIds.forEach((messageId) => {
      markAgentGreetingMessagePlayed(
        workspaceId,
        messageId,
        agentGreetingPlayback.expectedTotal,
      );
    });
    setAgentGreetingPlayback(null);
  }, [agentGreetingPlayback, visibleSortedMessages, workspaceId]);

  const hiddenAgentGreetingIds = useMemo(
    () => new Set(
      agentGreetingPlayback?.messageIds.slice(agentGreetingPlayback.activeIndex + 1) || [],
    ),
    [agentGreetingPlayback],
  );
  const presentedVisibleSortedMessages = useMemo(
    () => visibleSortedMessages
      .filter((message) => !hiddenAgentGreetingIds.has(message.id))
      .map((message) => {
        // A run's wait is asked by the agent on that step.
        const speaker = workflowRunFold.speakerByMessageId.get(message.id);
        const presented = speaker ? { ...message, author_subscription_id: speaker } : message;
        return message.id === activeAgentGreetingId
          ? {
              ...presented,
              body: activeAgentGreetingCharacters
                .slice(0, agentGreetingPlayback?.visibleCharacters || 0)
                .join(""),
            }
          : presented;
      }),
    [
      activeAgentGreetingCharacters,
      activeAgentGreetingId,
      agentGreetingPlayback?.visibleCharacters,
      hiddenAgentGreetingIds,
      visibleSortedMessages,
      workflowRunFold,
    ],
  );

  const pendingActions = useMemo(
    () => sorted.filter(isOpenPendingAction),
    [sorted],
  );

  // Resolve pending action
  const resolvingActionIdsRef = useRef(new Set<string>());
  const [actionResetTokens, setActionResetTokens] = useState<Record<string, number>>({});
  /** Why the last answer to a card was not accepted, shown quietly on it. */
  const [actionErrors, setActionErrors] = useState<Record<string, string>>({});
  const resolveMutation = useMutation({
    mutationFn: async ({
      msgId,
      choice,
      note,
      payload,
      files,
    }: {
      msgId: string;
      choice: string;
      note?: string;
      payload?: Record<string, any>;
      files?: File[];
    }) => {
      const uploadedAttachments = files?.length
        ? await uploadPendingInputFiles({ workspaceId, messageId: msgId }, files)
        : [];
      const existingAttachments = Array.isArray(payload?.attachments)
        ? payload.attachments
        : [];
      const resolvedPayload = uploadedAttachments.length > 0
        ? {
            ...(payload || {}),
            attachments: [...existingAttachments, ...uploadedAttachments],
          }
        : payload;
      return api.workspaces.chat.resolveAction(
        workspaceId,
        msgId,
        choice,
        note,
        resolvedPayload,
      );
    },
    onSuccess: (resolved, { msgId }) => {
      setActionErrors(({ [msgId]: _cleared, ...rest }) => rest);
      // Close the card locally on the server's own response. The refetch below
      // cannot be relied on for this: a card pinned from outside the page
      // window drops out of the pinned set the instant it is answered, so the
      // next page simply omits it and merge-by-id has nothing to overwrite.
      setWsMessages((prev) =>
        prev.map((msg) =>
          msg.id === msgId
            ? {
                ...msg,
                resolved_at:
                  (resolved as WsMessage | undefined)?.resolved_at ||
                  new Date().toISOString(),
                resolution:
                  (resolved as WsMessage | undefined)?.resolution ?? msg.resolution,
              }
            : msg,
        ),
      );
      queryClient.invalidateQueries({
        queryKey: ["workspace-chat", workspaceId],
      });
      queryClient.invalidateQueries({ queryKey: ["workspaces"] });
      // The resolve response is post-commit. Refresh the current workspace's
      // actual setup state now instead of waiting for the connection poll;
      // realtime action-resolved events can arrive before the commit.
      queryClient.invalidateQueries({ queryKey: ["workspace", workspaceId], exact: true });
      queryClient.invalidateQueries({ queryKey: ["workspace-app-view", workspaceId] });
      // Recent outputs and Needs-you follow the answer at once, not on their next poll.
      queryClient.invalidateQueries({ queryKey: ["workspace-app-section", workspaceId] });
      queryClient.invalidateQueries({ queryKey: ["workspace-setup-status", workspaceId], exact: true });
      queryClient.invalidateQueries({
        queryKey: ["workspace-connection-status", currentUser?.entity_id, currentUser?.id, workspaceId],
        exact: true,
      });
      queryClient.invalidateQueries({
        queryKey: ["workspace-simulation-run", workspaceId],
      });
      // Task updates are broadcast before the approval transaction commits,
      // so a realtime refetch can still see the old `proposed` status.  The
      // resolve response is returned after commit; refresh once more here.
      queryClient.invalidateQueries({ queryKey: ["taskBoard"] });
      queryClient.invalidateQueries({ queryKey: ["tasks"] });
      queryClient.invalidateQueries({ queryKey: ["workflow-run"] });
      queryClient.invalidateQueries({
        queryKey: ["workspace-workflow-runs", workspaceId],
      });
      window.dispatchEvent(
        new CustomEvent("manor:workspace-actions-refresh", {
          detail: { workspaceId },
        }),
      );
      resolveMutation.reset();
    },
    onError: (error: Error, { msgId }) => {
      // A failed card may retry without unlocking other in-flight approvals.
      setActionResetTokens((previous) => ({
        ...previous,
        [msgId]: (previous[msgId] || 0) + 1,
      }));
      // The answer did not go through: the card keeps its options and says why.
      setActionErrors((previous) => ({ ...previous, [msgId]: error.message || t("lib.api.request_failed") }));
      // The shared API client reports other failures, but leaves 403s to the
      // caller so permission failures on background reads do not create noise.
      if (error instanceof ApiError && error.status === 403) {
        toast.error(
          t("lib.api.request_failed"),
          error.code ? t(error.code, error.vars) : error.message,
        );
      }
    },
    onSettled: (_data, _error, { msgId }) => {
      resolvingActionIdsRef.current.delete(msgId);
    },
  });
  const handleResolve = useCallback(
    (
      msgId: string,
      choice: string,
      note?: string,
      payload?: Record<string, any>,
      files?: File[],
    ) => {
      if (resolvingActionIdsRef.current.has(msgId)) return;
      resolvingActionIdsRef.current.add(msgId);
      resolveMutation.mutate({ msgId, choice, note, payload, files });
    },
    [resolveMutation],
  );
  /* ── Tool-call HITL (metadata channel) ──
   *
   * These cards normally have no `pending_action` row, so `/messages/{id}/resolve`
   * cannot see them — that endpoint keys off `Message.pending_action`. (The one
   * kind that has both, the workspace-operation review, is rendered from its
   * `pending_action` row instead; see `hitlCards` in the message renderer.)
   * The runtime resolves them the way FloatingChat/EmbeddedChat do: reply
   * into the chat stream with a structured `{hitl_id, action}` body, which
   * `/chat/stream` hands to `resolve_chat_approval_turn` before the model
   * ever sees it. Workspace chat already sends every normal message through
   * that same endpoint (see `handleSend`), so this is the existing path, not
   * a new one. The server persists `resolved` back into the message metadata
   * and saves a readable transcript line in place of the raw JSON.
   */
  const refreshWorkspaceChat = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ["workspace-chat", workspaceId] });
  }, [queryClient, workspaceId]);
  const handleHitlAction = useCallback(
    async (hitlId: string, action: string, review?: unknown) => {
      if (!hitlId || streamingRef.current) return;
      resumeAutoFollow();
      const now = new Date().toISOString();
      // The card itself collapses to "You chose …"; no separate receipt bubble.
      const initialMessages: WorkspaceLocalMsg[] = [
        {
          id: `local-bot-${Date.now()}`,
          role: "assistant",
          content: "",
          agentName: MANOR_AGENT_NAME,
          agentColor: "#1d1d1f",
          timestamp: now,
        },
      ];
      try {
        await startStream(
          () =>
            api.chat.stream(
              JSON.stringify({
                hitl_id: hitlId,
                action,
                ...(review !== undefined ? { payload: { review } } : {}),
              }),
              wsConversationId || undefined,
              { workspaceId, workspaceContext: true, threadRef },
            ),
          wsConversationId || undefined,
          initialMessages,
          () => {},
          streamSessionKey,
        );
      } catch {
        // startStream owns user-visible error state in the shared session.
      }
      await invalidateAgentInitiativeQueries(queryClient);
      await queryClient.invalidateQueries({
        queryKey: ["workspace-chat", workspaceId],
      });
      if (!threadRef) {
        void queryClient.invalidateQueries({ queryKey: ["workspace-app-view", workspaceId] });
        void queryClient.invalidateQueries({ queryKey: ["workspace-chat-entrypoints", workspaceId] });
      }
      window.dispatchEvent(
        new CustomEvent("manor:workspace-actions-refresh", {
          detail: { workspaceId },
        }),
      );
    },
    [
      resumeAutoFollow,
      queryClient,
      startStream,
      streamSessionKey,
      threadRef,
      workspaceId,
      wsConversationId,
    ],
  );
  const handleTaskCompletionFeedback = useCallback(
    async (
      msgId: string,
      feedbackKey: string,
      rating: ChatMessageFeedbackRating,
    ) => {
      try {
        await submitMessageFeedback(feedbackKey, rating, (queuedRating) =>
          api.workspaces.chat.feedback(workspaceId, msgId, queuedRating),
        );
        await Promise.all([
          queryClient.invalidateQueries({
            queryKey: ["workspace-chat", workspaceId],
          }),
          queryClient.invalidateQueries({
            queryKey: ["workspace-runtime-evidence", workspaceId],
          }),
        ]);
      } catch {}
    },
    [queryClient, submitMessageFeedback, workspaceId],
  );
  const handleMessageFeedback = useCallback(
    async (
      messageId: string,
      messageConversationId: string | null | undefined,
      rating: ChatMessageFeedbackRating,
      contentPreview: string,
    ) => {
      const conversationId = messageConversationId || wsConversationId;
      if (!messageId || !conversationId) return;

      try {
        await submitMessageFeedback(messageId, rating, (queuedRating) =>
          api.chat.feedback(conversationId, messageId, {
            rating: queuedRating,
            content_preview: contentPreview.slice(0, 1000),
          }),
        );
      } catch {}
    },
    [submitMessageFeedback, wsConversationId],
  );

  /* ── @mention detection on input change ── */
  function handleInputChange(val: string) {
    setInputDraft(val);
    setMentionAgent((current) =>
      current && !val.includes(`@${current.name}`) ? null : current,
    );
    // Throttle typing pings so other members see "X is typing…" live.
    if (wsConversationId && val.trim()) {
      const now = Date.now();
      if (now - lastTypingSentRef.current > 2500) {
        lastTypingSentRef.current = now;
        sendTyping(wsConversationId);
      }
    }
  }

  useEffect(() => {
    const handleInsertChatPrompt = (event: Event) => {
      const detail =
        (event as CustomEvent<InsertChatComposerDetail>).detail || {};
      const prompt = (detail.prompt || "").trim();
      if (!prompt) return;
      const current = input.trim();
      setInputDraft(current ? `${input.trimEnd()}\n\n${prompt}` : prompt);
      window.setTimeout(() => composerEditorRef.current?.focus(), 0);
    };

    window.addEventListener(
      INSERT_CHAT_COMPOSER_EVENT,
      handleInsertChatPrompt as EventListener,
    );
    return () =>
      window.removeEventListener(
        INSERT_CHAT_COMPOSER_EVENT,
        handleInsertChatPrompt as EventListener,
      );
  }, [input, setInputDraft]);

  function handleMentionSelect(mention: MentionOption) {
    const agent = agentList.find((item) => item.id === mention.id);
    if (!agent) return;
    setMentionAgent(agent);
  }

  function handleMentionRemove() {
    setMentionAgent(null);
  }

  /* ── Resolve inline @mention on send ── */
  function resolveInlineMention(value: string): AgentInfo | null {
    if (mentionAgent) return mentionAgent;
    const val = value;
    const atIdx = val.lastIndexOf("@");
    if (atIdx < 0 || (atIdx > 0 && !/\s/.test(val[atIdx - 1]))) return null;
    const q = val
      .substring(atIdx + 1)
      .trim()
      .toLowerCase();
    if (!q) return null;
    const match =
      agentList.find((a) => a.name.toLowerCase() === q) ||
      agentList.find((a) => a.name.toLowerCase().startsWith(q)) ||
      agentList.find((a) => a.name.toLowerCase().includes(q));
    return match || null;
  }

  const requestChatMode = isSimple || chatMode === "auto" ? undefined : chatMode;

  const handleChatModeChange = useCallback((mode: ChatBoxMode) => {
    setChatMode(mode);
    setChatModePayload(getDefaultChatModePayload(mode));
  }, []);

  const resetChatModeAfterTurn = useCallback(() => {
    setChatMode("auto");
    setChatModePayload(getDefaultChatModePayload("auto"));
  }, []);

  /* ── Send message with SSE streaming ── */
  const handleSend = useCallback(
    async (
      rawText: string,
      attachments: AttachedItem[],
      manualSkills: ManualSkillItem[] = [],
      workflow?: WorkflowInvokeItem | null,
      sendContext?: ChatComposerSendContext,
      sendOptions: {
        responseSurfaceSubmission?: ResponseSurfaceSubmissionReceipt;
        appAgentId?: string;
        appAction?: string;
      } = {},
    ) => {
      if (streamingRef.current || remoteRunInFlight) {
        if (!waitingOnApprovalRef.current) return false;
        // Supersede the parked run: its approval closes and its card settles.
        await stopStream(streamSessionKey);
        streamingRef.current = false;
        waitingOnApprovalRef.current = false;
      }
      const isResponseSurfaceSubmission = Boolean(sendOptions.responseSurfaceSubmission);

      // Sending is an explicit jump back to the newest message.
      resumeAutoFollow();

      // Resolve explicit @mentions for this turn only; an unmentioned turn
      // returns to Manor AI regardless of channel bindings or earlier replies.
      const appAgent = sendOptions.appAgentId
        ? agentList.find((agent) => agent.id === sendOptions.appAgentId)
        : null;
      if (sendOptions.appAgentId && !appAgent) return false;
      const mentionedAgent = isSimple || isTaskSession || appAgent
        ? null
        : isResponseSurfaceSubmission
          ? null
          : resolveInlineMention(rawText);
      const effectiveManualSkills = isSimple || workflow || isResponseSurfaceSubmission ? [] : manualSkills;
      const requestedManualSkillRefs =
        effectiveManualSkills.length > 0
          ? manualSkillReferences(effectiveManualSkills)
          : undefined;
      let manualSkillRefs = requestedManualSkillRefs;
      if (requestedManualSkillRefs?.some((reference) => reference.kind === "slug")) {
        try {
          const availableSkills = await queryClient.fetchQuery(
            skillListQueryOptions(catalogScope, { include_platform: true }),
          );
          manualSkillRefs = resolveManualSkillReferenceIds(
            requestedManualSkillRefs,
            availableSkills,
          );
        } catch (error) {
          toast.error(
            t("lib.api.chat_failed"),
            error instanceof Error ? error.message : undefined,
          );
          return false;
        }
      }
      let text = stripWorkflowInvokeToken(
        stripManualSkillTokens(rawText, manualSkills),
        workflow,
      ).trim();

      // The mention is a routing control, not part of the message body.
      if (mentionedAgent) {
        text = stripWorkspaceAgentMention(text, mentionedAgent.name);
      }
      if (
        !text &&
        attachments.length === 0 &&
        effectiveManualSkills.length === 0 &&
        !workflow
      )
        return false;

      const now = new Date().toISOString();
      // `% Flow` is an explicit invocation and takes precedence over agent and
      // Skill routing when users combine control tokens in one draft.
      // Ordinary Workspace chat defaults to scoped Manor AI. Only an explicit
      // mention selects a specialist; channel bindings belong to their gateway.
      const targetAgent = workflow || isTaskSession
        ? null
        : appAgent || mentionedAgent;
      const starterBindingId = workflow?.bindingId || "";
      const targetName = isTaskSession
        ? taskSession?.hostName || MANOR_AGENT_NAME
        : targetAgent?.name || MANOR_AGENT_NAME;
      const targetColor = targetName === MANOR_AGENT_NAME
        ? "#1d1d1f"
        : agentColor(targetName);

      if (!isResponseSurfaceSubmission) {
        setInputDraft("");
        setMentionAgent(null);
      }

      const workflowMessage = workflow ? workflowInvokeMessage(workflow) : "";
      const clientMessageId = crypto.randomUUID();
      const replyToMessageId = starterBindingId ? undefined : cardReplyRef.current?.messageId;
      setCardReply(null);
      // Keep content as user text; the shared renderer owns attachment/Skill
      // chips from structured fields, independent of the current UI language.
      const displayContent = [
        text || workflowMessage,
        workflow && text
          ? `[${t("nav.flows")}: ${workflow.title}]`
          : "",
      ]
        .filter(Boolean)
        .join("\n\n");

      // Optimistic messages live in the shared stream store, so they survive
      // closing/reopening the workspace panel while the request is running.
      const initialMessages: WorkspaceLocalMsg[] = [
        {
          id: `local-user-${clientMessageId}`,
          conversation_id: activeConversationId,
          role: "user",
          content: displayContent,
          timestamp: now,
          attachments: attachments.map((attachment) => ({
            name: attachment.name,
            document_id: attachment.id,
            fsPath: attachment.fsPath,
            type: attachment.type,
            fileType: attachment.fileType,
            mimeType: attachment.mimeType || attachment.file?.type,
            previewUrl: attachment.previewUrl,
          })),
          manualSkills: effectiveManualSkills.map((skill) => ({
            id: skill.id,
            name: manualSkillLabel(skill),
            slug: skill.slug || undefined,
          })),
          meta: {
            client_message_id: clientMessageId,
            author_user_id: currentUser?.id,
            ...(replyToMessageId ? { reply_to_message_id: replyToMessageId } : {}),
            ...(starterBindingId ? {
                workflow_binding_id: starterBindingId,
                workflow_route_source: "explicit",
              } : sendOptions.responseSurfaceSubmission
              ? responseSurfaceSubmissionMeta(sendOptions.responseSurfaceSubmission)
              : {}),
          },
        },
        {
          id: `local-bot-${Date.now()}`,
          role: "assistant",
          content: "",
          agentName: targetName,
          agentColor: targetColor,
          timestamp: now,
        },
      ];

      const localFiles = attachments
        .filter((a) => a.type === "file" && a.file)
        .map((a) => a.file!);
      const documentIds = attachments
        .filter((a) => a.type === "knowledge" && a.id)
        .map((a) => a.id!);

      let sendSucceeded = true;
      let responseSurfaceResult: ResponseSurfaceSubmissionResult = {
        status: "succeeded",
        serverAccepted: false,
        terminalObserved: false,
      };
      try {
        await startStream(
          () =>
            starterBindingId
              ? api.workspaces.chat.streamEntrypoint(
                  workspaceId,
                  starterBindingId,
                  text || workflowMessage,
                  activeConversationId,
                  {
                    clientMessageId,
                    files: localFiles.length > 0 ? localFiles : undefined,
                    documentIds: documentIds.length > 0 ? documentIds : undefined,
                    localWorkerId: sendContext?.localWorkerId,
                    threadRef,
                  },
                )
              : api.chat.stream(
              text ||
                "Use the manually selected skill with the current conversation context.",
              activeConversationId,
              {
                clientMessageId,
                workspaceId,
                workspaceContext: true,
                agentId: targetAgent?.id,
                workspaceAppAction: sendOptions.appAction,
                replyToMessageId,
                localWorkerId: sendContext?.localWorkerId,
                threadRef,
                files: localFiles.length > 0 ? localFiles : undefined,
                documentIds: documentIds.length > 0 ? documentIds : undefined,
                manualSkillRefs,
                chatMode: sendOptions.responseSurfaceSubmission
                  ? undefined
                  : requestChatMode,
                chatModePayload: !sendOptions.responseSurfaceSubmission && requestChatMode
                  ? chatModePayload
                  : undefined,
                responseSurfaceSubmission: sendOptions.responseSurfaceSubmission,
              },
            ),
          activeConversationId,
          initialMessages,
          () => {},
          streamSessionKey,
          (status, details) => {
            sendSucceeded = status === ChatStreamCompletionStatus.Succeeded;
            responseSurfaceResult = {
              status: status === ChatStreamCompletionStatus.Succeeded
                ? "succeeded"
                : status === ChatStreamCompletionStatus.Cancelled
                  ? "cancelled"
                  : "failed",
              serverAccepted: details.serverAccepted,
              terminalObserved: details.terminalObserved,
            };
          },
        );
        if (sendSucceeded && !isResponseSurfaceSubmission && requestChatMode) {
          resetChatModeAfterTurn();
        }
      } catch {
        // startStream owns user-visible error state in the shared session.
        sendSucceeded = false;
        responseSurfaceResult = {
          status: "failed",
          serverAccepted: false,
          terminalObserved: false,
        };
      }

      await invalidateAgentInitiativeQueries(queryClient);
      await queryClient.invalidateQueries({
        queryKey: ["workspace-chat", workspaceId],
      });
      if (!threadRef) {
        void queryClient.invalidateQueries({ queryKey: ["workspace-app-view", workspaceId] });
        void queryClient.invalidateQueries({ queryKey: ["workspace-chat-entrypoints", workspaceId] });
      }
      // The agent may have written artifacts during this turn (not only when
      // the user attached files), so refresh file/knowledge views every turn.
      await queryClient.invalidateQueries({
        queryKey: ["workspace-documents", workspaceId],
      });
      await invalidateKnowledgeQueries(queryClient);
      return isResponseSurfaceSubmission ? responseSurfaceResult : sendSucceeded;
    },
    [
      activeConversationId,
      resumeAutoFollow,
      catalogScope,
      isSimple,
      remoteRunInFlight,
      currentUser?.id,
      localMsgs,
      workspaceId,
      threadRef,
      mentionAgent,
      agentList,
      queryClient,
      setInputDraft,
      startStream,
      stopStream,
      streamSessionKey,
      requestChatMode,
      chatModePayload,
      resetChatModeAfterTurn,
      isTaskSession,
      taskSession?.hostName,
      toast,
    ],
  );

  const handleResponseSurfaceSubmit = useCallback(
    async (receipt: ResponseSurfaceSubmissionReceipt) => {
      const rollback = () => {
        setSessionMessages(streamSessionKey, (current) => (
          rollbackResponseSurfaceSubmissionMessages(current, receipt.eventId)
        ));
      };
      try {
        const accepted = await handleSend(
          responseSurfaceSubmissionMessage(receipt),
          [],
          [],
          null,
          undefined,
          { responseSurfaceSubmission: receipt },
        );
        if (typeof accepted === "object") {
          if (!accepted.serverAccepted) {
            rollback();
          } else if (accepted.status !== "succeeded" && accepted.terminalObserved) {
            setSessionMessages(streamSessionKey, (current) => (
              settleResponseSurfaceSubmissionFailure(
                current,
                receipt.eventId,
                accepted.status === "cancelled" ? "interrupted" : "failed",
              )
            ));
          }
        } else if (accepted === false) rollback();
        return accepted;
      } catch (error) {
        rollback();
        throw error;
      }
    },
    [handleSend, setSessionMessages, streamSessionKey],
  );

  const handleStopRequest = useCallback(() => {
    const convId = conversationId || wsConversationId;
    if (convId) {
      void api.chat.cancelPendingFileApprovals(convId, pendingHITLIds(localMsgs)).then(
        () =>
          queryClient.invalidateQueries({
            queryKey: ["workspace-chat", workspaceId],
          }),
        () => undefined,
      );
    }
    void stopStream(streamSessionKey);
  }, [
    conversationId,
    localMsgs,
    queryClient,
    stopStream,
    streamSessionKey,
    workspaceId,
    wsConversationId,
  ]);

  const pendingActionHighlight = usePendingActionHighlight(
    `${currentUser?.id || ""}:${streamSessionKey}`,
    pendingActions.map((message) => message.id),
  );
  useEffect(() => {
    if (!attentionTargetKey || !attentionTargetMessageId || !workspaceMessagesPage) return;
    const navigationKey = `${workspaceId}:${location.key}:${attentionTargetKey}`;
    if (locatedAttentionNavigationRef.current === navigationKey) return;
    pauseAutoFollow();
    let frame = 0;
    let located = false;
    const locate = () => {
      if (located) return;
      const message = document.getElementById(`workspace-chat-message-${attentionTargetMessageId}`);
      const card = Array.from(message?.querySelectorAll<HTMLElement>("[data-workspace-attention-key]") || [])
        .find((node) => node.dataset.workspaceAttentionKey === attentionTargetKey) || message;
      if (!card || card.getClientRects().length === 0) return;
      located = true;
      observer.disconnect();
      frame = window.requestAnimationFrame(() => {
        locatedAttentionNavigationRef.current = navigationKey;
        card.tabIndex = -1;
        card.focus({ preventScroll: true });
        scrollToMessage(card, "auto");
        pendingActionHighlight.highlight(attentionTargetMessageId);
      });
    };
    const observer = new MutationObserver(locate);
    if (workspaceChatHistoryStageRef.current) observer.observe(workspaceChatHistoryStageRef.current, { childList: true, subtree: true, attributes: true });
    locate();
    return () => { observer.disconnect(); window.cancelAnimationFrame(frame); };
  }, [workspaceId, location.key, attentionTargetKey, attentionTargetMessageId, workspaceMessagesPage, pendingActionHighlight.highlight, pauseAutoFollow, scrollToMessage]);

  const visibleLocalMsgs = useMemo(
    () =>
      localMsgs.filter(
        (msg) =>
          !isResponseSurfaceSubmissionMessage(msg, responseSurfaceSubmissionReceipts)
          && !(typeof msg.id === "string"
            && responseSurfaceSubmissionFailureMessageIds.has(msg.id))
          && !sorted.some((persisted) =>
            msg.role === "user"
              ? isDuplicatePersistedUserMessage(persisted, msg)
              : isDuplicatePersistedAssistantMessage(persisted, msg),
          ),
      ),
    [
      localMsgs,
      responseSurfaceSubmissionFailureMessageIds,
      responseSurfaceSubmissionReceipts,
      sorted,
    ],
  );
  const activeWorkspaceMessage = useMemo(
    () => {
      const last = localMsgs.at(-1);
      return last && workspaceMessageOwnsStream(last, localMsgs, streaming) ? last : null;
    },
    [streaming, localMsgs],
  );
  const activeWorkspaceActivity = useMemo(
    () => inferAgentActivity(activeWorkspaceMessage),
    [activeWorkspaceMessage],
  );

  const hasVisibleLocalAssistant = visibleLocalMsgs.some(
    (msg) => msg.role === "assistant",
  );
  const liveQuestionRequestId = runtimeHumanInput?.requestId;
  const timelinePersistedMessages = useMemo(
    () =>
      presentedVisibleSortedMessages.filter((msg) => {
        if (hasVisibleLocalAssistant && isRunningStreamPlaceholder(msg)) return false;
        // While its live card asks the question, the saved copy of the same question
        // would say it twice; the copy is the record once the card is answered.
        if (isLiveRuntimeQuestion(msg, liveQuestionRequestId)) return false;
        const persisted = msg.meta?.strategist_activity?.state;
        const state = isStrategistActivityTerminalState(persisted)
          ? persisted
          : realtimeStrategistActivityById.get(msg.id)?.state || persisted;
        return state !== "completed" && state !== "skipped";
      }),
    [hasVisibleLocalAssistant, liveQuestionRequestId, presentedVisibleSortedMessages, realtimeStrategistActivityById],
  );
  // A turn restored after a reload starts without the name of the Agent answering it;
  // its saved message knows that Agent.
  const persistedById = useMemo(
    () => new Map((wsMessages as WsMessage[]).map((message) => [message.id, message])),
    [wsMessages],
  );

  // Same-kind open authorizations are one question in the timeline, asked
  // where the first of them is. "Review each" brings back the single cards.
  const [reviewEachBatches, setReviewEachBatches] = useState<Set<string>>(() => new Set());
  const pendingBatches = useMemo(
    () => collectPendingBatches(timelinePersistedMessages).filter((group) => !reviewEachBatches.has(group.key)),
    [timelinePersistedMessages, reviewEachBatches],
  );
  const repliedCardIds = useMemo(() => new Set(
    wsMessages.map((message) => message.meta?.reply_to_message_id).filter(Boolean) as string[],
  ), [wsMessages]);
  const batchedCardIds = useMemo(
    () => new Set(pendingBatches.flatMap((group) => group.items.map((item) => item.id))),
    [pendingBatches],
  );
  const batchLeadByMessage = useMemo(
    () => new Map(pendingBatches.map((group) => [group.items[0].msgId, group])),
    [pendingBatches],
  );
  const decideBatch = useCallback(async (group: BatchGroup, decision: "approve" | "reject") => {
    for (const item of group.items) {
      if (item.kind === "action") handleResolve(item.msgId, decision);
      // Tool-call approvals resume their run one at a time.
      else await handleHitlAction(item.id, decision);
    }
  }, [handleResolve, handleHitlAction]);

  const timelineItems = useMemo(() => {
    const persistedItems = timelinePersistedMessages.map((msg, index) => {
      const time = messageTimestampMs(msg.created_at);
      return {
        kind: "persisted" as const,
        key: `persisted-${msg.id}`,
        msg,
        time: Number.isFinite(time) ? time : 0,
        rank: persistedMessageSortRank(msg),
        order: index,
      };
    });
    const latestPersistedTime = persistedItems.reduce(
      (latest, item) => (item.time > latest ? item.time : latest),
      Number.NEGATIVE_INFINITY,
    );
    const localItems = visibleLocalMsgs.map((msg, index) => {
      const time = messageTimestampMs(msg.timestamp || "");
      const localTime = Number.isFinite(time) ? time : Number.MAX_SAFE_INTEGER;
      const minLocalTime =
        Number.isFinite(latestPersistedTime) && latestPersistedTime > 0
          ? latestPersistedTime + index + 1
          : localTime;
      return {
        kind: "local" as const,
        key: msg.id || `local-${msg.role}-${msg.timestamp || index}`,
        msg,
        localIndex: index,
        time: Math.max(localTime, minLocalTime),
        rank: localMessageSortRank(msg),
        order: visibleSortedMessages.length + index,
      };
    });
    return [...persistedItems, ...localItems].sort((a, b) => {
      const timeDelta = a.time - b.time;
      if (timeDelta !== 0) return timeDelta;
      const rankDelta = a.rank - b.rank;
      if (rankDelta !== 0) return rankDelta;
      return a.order - b.order;
    });
  }, [timelinePersistedMessages, visibleLocalMsgs, visibleSortedMessages.length]);

  // Fold every step/plan status message of the same plan into ONE collapsible
  // activity-run line, regardless of interleaving with other plans or chat.
  // The run is anchored at the plan's first appearance; all later same-plan
  // status messages are absorbed. This is the core de-noising step.
  const renderTimeline = useMemo(() => {
    type RunItem = { kind: "activity-run"; key: string; msgs: WsMessage[] };
    /** One Workflow run, anchored at its first message and shown as of now. */
    type WorkflowRunItem = { kind: "workflow-run"; key: string; msg: WsMessage; row: WorkflowRunRow };
    type Folded = (typeof timelineItems)[number] | RunItem | WorkflowRunItem;
    const out: Folded[] = [];
    const runByPlan = new Map<string, RunItem>();
    const shownWorkflowRuns = new Set<string>();
    for (const it of timelineItems) {
      const previous = out[out.length - 1];
      if (it.kind === "persisted" && previous?.kind === "persisted" && repeatsWorkspaceLifecycle(previous.msg, it.msg)) {
        out[out.length - 1] = it;
        continue;
      }
      const workflowRunKey = it.kind === "persisted"
        ? workflowRunFold.rowKeyByMessageId.get(it.msg.id)
        : undefined;
      const workflowRun = workflowRunKey ? workflowRunFold.rows.get(workflowRunKey) : undefined;
      if (it.kind === "persisted" && workflowRun) {
        if (!shownWorkflowRuns.has(workflowRun.key)) {
          shownWorkflowRuns.add(workflowRun.key);
          out.push({ kind: "workflow-run", key: `workflow-run-${workflowRun.key}`, msg: it.msg, row: workflowRun });
        }
        // A status update that asks something keeps its question as a bubble.
        if (!hasOwnBubble(it.msg)) continue;
      }
      if (it.kind === "persisted" && isActivityMessage(it.msg)) {
        const pid = planRefId(it.msg);
        if (pid) {
          const existing = runByPlan.get(pid);
          if (existing) {
            existing.msgs.push(it.msg);
          } else {
            const run: RunItem = {
              kind: "activity-run",
              key: `run-${pid}`,
              msgs: [it.msg],
            };
            runByPlan.set(pid, run);
            out.push(run);
          }
          continue;
        }
      }
      out.push(it);
    }
    // While a run waits on an approval its card reads under the run's own
    // "Waiting for approval" line, never above it.
    const parkedRunId = waitingOnApproval ? currentSession?.runtimeRunId : undefined;
    if (parkedRunId) {
      const isParkedCard = (item: Folded) => item.kind === "persisted"
        && (item.msg.hitl_requests || []).some((hitl) => hitl?.runtime_run_id === parkedRunId);
      return [...out.filter((item) => !isParkedCard(item)), ...out.filter(isParkedCard)];
    }
    return out;
  }, [timelineItems, workflowRunFold, waitingOnApproval, currentSession?.runtimeRunId]);

  // A date divider opens each calendar day; consecutive bubbles of one speaker
  // share one avatar and name for the rest of that day; every bubble keeps its
  // own time underneath.
  const timelineDecorations = useMemo(() => {
    let previousDay = "";
    let previousSpeaker = "";
    let previousTime = Number.NaN;
    const decorations = renderTimeline.map((item) => {
      const timestamp = item.kind === "activity-run"
        ? item.msgs[0]?.created_at
        : item.kind === "persisted" || item.kind === "workflow-run"
          ? item.msg.created_at
          : item.msg.timestamp;
      const day = chatDayKey(timestamp);
      const divider = day && day !== previousDay ? formatChatDayLabel(timestamp) : "";
      if (day) previousDay = day;
      const speaker = item.kind === "local"
        ? item.msg.role === "user"
          ? `user:${currentUser?.id || "self"}`
          : `agent:${item.msg.agentName || MANOR_AGENT_NAME}`
        : item.kind === "persisted" && !isActivityMessage(item.msg)
          ? persistedSpeakerKey(item.msg, subToAgent)
          : "";
      const continuation = Boolean(speaker && !divider && speaker === previousSpeaker);
      const time = messageTimestampMs(timestamp || "");
      const continuationTime = continuation && (
        !Number.isFinite(time) || !Number.isFinite(previousTime) ||
        time - previousTime >= BUBBLE_CONTINUATION_TIME_GAP_MS
      );
      previousSpeaker = speaker;
      previousTime = speaker ? time : Number.NaN;
      return { divider, continuation, continuationTime, speaker, joinedAbove: false, joinedBelow: false };
    });
    // A reply that continues past a decision card (the answer after "You
    // chose …", or the card of a run waiting under its status line) is the
    // same reply: one bubble, one name and one time, never a second message.
    const hasDecisionCard = (item: (typeof renderTimeline)[number]) => item.kind !== "activity-run" && Boolean(
      (item.msg.hitl_requests || []).length
      || (item.kind === "persisted" && (item.msg.pending_action?.kind || (item.msg.resolved_at && item.msg.resolution))),
    );
    const isParkedCard = (item: (typeof renderTimeline)[number]) => item.kind === "persisted"
      && (item.msg.hitl_requests || []).some((hitl) => Boolean(hitl?.runtime_run_id));
    for (let index = 1; index < decorations.length; index += 1) {
      const item = renderTimeline[index];
      const previous = renderTimeline[index - 1];
      if (!decorations[index].continuation || !decorations[index].speaker.startsWith("agent:")) continue;
      if (!hasDecisionCard(previous) && !isParkedCard(item)) continue;
      decorations[index].joinedAbove = true;
      decorations[index - 1].joinedBelow = true;
      decorations[index].continuationTime = false;
    }
    return decorations;
  }, [currentUser?.id, renderTimeline, subToAgent]);

  // A joined reply has one process line, at the top: the first saved part
  // takes every part's steps and time (a still-streaming part keeps its own
  // live line until it settles).
  const joinedReplyBlocks = useMemo(() => {
    const byKey = new Map<string, AssistantBlock[] | undefined>();
    for (let start = 0; start < renderTimeline.length; start += 1) {
      if (!timelineDecorations[start]?.joinedBelow || timelineDecorations[start]?.joinedAbove) continue;
      let end = start;
      while (timelineDecorations[end]?.joinedBelow && end + 1 < renderTimeline.length) end += 1;
      const chain = renderTimeline.slice(start, end + 1);
      if (chain.some((item) => item.kind !== "persisted")) continue;
      const joined = joinReplyProcesses(chain.map((item) => (item.kind === "persisted" ? item.msg.assistant_blocks : null)));
      chain.forEach((item, index) => byKey.set(item.key, joined[index]));
    }
    return byKey;
  }, [renderTimeline, timelineDecorations]);

  const activeOutputArtifact = useMemo(() => {
    if (!selectedArtifact || !selectedArtifactAnchor) return selectedArtifact;
    const selectedKey = artifactDedupKey(selectedArtifact);
    for (const item of renderTimeline) {
      if (item.kind === "activity-run" || item.kind === "workflow-run") continue;
      const itemAnchor =
        item.kind === "local"
          ? `workspace-chat-message-${item.msg.id || item.key}`
          : `workspace-chat-message-${item.msg.id}`;
      if (itemAnchor !== selectedArtifactAnchor) continue;
      let artifacts: OutputArtifact[] = [];
      if (item.kind === "local") {
        if (item.msg.role === "assistant") {
          artifacts = workspaceFileArtifacts(
            {
              ...item.msg,
              tool_calls: (item.msg.tool_calls || []) as ToolCall[],
            },
            workspaceMessageOwnsStream(item.msg, localMsgs, streaming),
          );
        }
      } else {
        const isUser =
          item.msg.author_kind === "user" &&
          !isExternalCustomerMessage(item.msg);
        if (!isUser) {
          const visibleTools = parseToolCalls(item.msg.tool_calls) || [];
          const fileReferences = chatMessageReferencesFromAttachments(
            item.msg.attachments,
          );
          artifacts = workspaceFileArtifacts(
            {
              role: "assistant",
              content: String(item.msg.body || ""),
              tool_calls: visibleTools,
              attachments: fileReferences.map((reference) => ({
                name: reference.name,
                document_id: reference.document_id,
                type: reference.kind,
                fileType: reference.fileType,
                mimeType: reference.mimeType,
                previewUrl: reference.previewUrl || reference.url,
                openUrl: reference.openUrl,
                fsPath: reference.fsPath,
              })),
            },
            workspaceMessageOwnsStream(item.msg, localMsgs, streaming),
          );
        }
      }
      const current = artifacts.find(
        (artifact) => artifactDedupKey(artifact) === selectedKey,
      );
      if (current) return current;
    }
    return selectedArtifact;
  }, [
    renderTimeline,
    selectedArtifact,
    selectedArtifactAnchor,
    streaming,
    localMsgs,
  ]);

  const workspaceThreadLoading = workspaceMessagesLoading && timelineItems.length === 0;

  const chatScrollRailMarkers = useMemo<ChatScrollRailMarker[]>(
    () => {
      const sources = renderTimeline.map<ChatScrollRailTurnSource>((item, index) => {
        if (item.kind === "workflow-run") {
          const line = workflowRunRowText(item.row);
          return {
            id: item.key,
            sourceIndex: index,
            role: "action",
            tone: "action",
            title: line,
            excerpt: "",
            text: line,
          };
        }
        if (item.kind === "activity-run") {
          const first = item.msgs[0];
          const body = first ? formatUserFacingStructuredText(first.body) : "";
          const preview = workspaceRailPreviewFromText(
            body,
            "Action update",
          );
          return {
            id: item.key,
            sourceIndex: index,
            role: "action",
            tone: "action",
            title: preview.title,
            excerpt: preview.excerpt,
            text: body,
          };
        }
        if (item.kind === "local") {
          const fallbackTitle =
            item.msg.role === "user"
              ? currentUserName || "You"
              : item.msg.agentName || MANOR_AGENT_NAME;
          const body =
            item.msg.role === "user"
              ? item.msg.content
              : formatUserFacingStructuredText(item.msg.content);
          const preview = workspaceRailPreviewFromText(body, fallbackTitle);
          const attachment =
            Array.isArray(item.msg.attachments) && item.msg.attachments.length > 0
              ? item.msg.attachments[0]
              : null;
          const attachmentRecord = attachment as Record<string, unknown> | null;
          const fileLabel =
            String(
              attachmentRecord?.name ||
                attachmentRecord?.filename ||
                attachmentRecord?.title ||
                "",
            ) || "";
          const fileKindSource =
            fileLabel.includes(".") ? fileLabel.split(".").pop() : "file";
          return {
            id: item.key || item.msg.id || `workspace-chat-local-${index}`,
            sourceIndex: index,
            role: item.msg.role,
            tone: item.msg.role === "user" ? "user" : "assistant",
            title: preview.title,
            excerpt: preview.excerpt,
            text: body,
            fileKind: String(fileKindSource).slice(0, 4).toUpperCase(),
            fileLabel,
          };
        }
        const msg = item.msg;
        const hasArtifacts =
          Array.isArray(msg.attachments) && msg.attachments.length > 0;
        const agent = msg.author_subscription_id
          ? subToAgent.get(msg.author_subscription_id)
          : null;
        const authorUserId = workspaceMessageAuthorUserId(msg);
        const fallbackTitle =
          msg.author_kind === "user"
            ? isCurrentWorkspaceUserMessage(msg, currentUser?.id)
              ? currentUserName
              : authorUserId
                ? msg.author_user_name || msg.author_user_email || t("component.workspace_chat.unknown_participant")
                : t("component.workspace_chat.unknown_participant")
            : msg.author_kind === "system"
              ? systemSenderName(msg)
              : agent?.name || MANOR_AGENT_NAME;
        const body =
          msg.author_kind === "user"
            ? msg.body || ""
            : formatUserFacingStructuredText(msg.body);
        const preview = workspaceRailPreviewFromText(body, fallbackTitle);
        const attachment =
          Array.isArray(msg.attachments) && msg.attachments.length > 0
            ? msg.attachments[0]
            : null;
        const ref =
          Array.isArray(msg.refs) && msg.refs.length > 0 ? msg.refs[0] : null;
        const fileLabel =
          attachment?.name ||
          attachment?.filename ||
          attachment?.title ||
          ref?.title ||
          ref?.name ||
          "";
        const fileKindSource =
          attachment?.type ||
          ref?.type ||
          (fileLabel.includes(".") ? fileLabel.split(".").pop() : "") ||
          "file";
        const role =
          msg.author_kind === "user"
            ? "user"
            : msg.pending_action
              ? "action"
              : hasArtifacts
                ? "artifact"
                : isActivityMessage(msg)
                  ? "system"
                  : "assistant";
        return {
          id: item.key || msg.id || `workspace-chat-${index}`,
          sourceIndex: index,
          role,
          tone: role,
          title: preview.title,
          excerpt: preview.excerpt,
          text: body,
          fileKind: String(fileKindSource).slice(0, 4).toUpperCase(),
          fileLabel,
        };
      });
      return buildChatScrollRailTurnMarkers(sources);
    },
    [currentUserName, renderTimeline, subToAgent],
  );

  useEffect(() => {
    if (
      streaming ||
      localMsgs.length === 0 ||
      visibleLocalMsgs.length === localMsgs.length
    ) {
      return;
    }
    setSessionMessages(streamSessionKey, visibleLocalMsgs);
  }, [
    streaming,
    localMsgs.length,
    visibleLocalMsgs,
    streamSessionKey,
    setSessionMessages,
  ]);

  const chatSurface = (
    <div className="embedded-chat-root">
      {taskSession && (
        <details
          className="task-session-chat-header"
          aria-label={t("page.task_detail.interactive_session")}
          data-host-available={taskSession.hostAvailable !== false}
        >
          <summary className="task-session-chat-summary">
            <div className="task-session-chat-host">
              {taskSession.hostName === MANOR_AGENT_NAME ? (
                <ManorAvatar size={28} />
              ) : (
                <UserAvatar
                  name={taskSession.hostName}
                  avatarUrl={taskSession.hostAvatarUrl}
                  type="agent"
                  size={28}
                />
              )}
              <div>
                <span className="task-session-chat-eyebrow">
                  {t("page.task_detail.session_host_label")}
                </span>
                <strong className="task-session-chat-host-name">{taskSession.hostName}</strong>
              </div>
            </div>
            {taskSession.objective && (
              <p className="task-session-chat-summary-objective">{taskSession.objective}</p>
            )}
            <div className="task-session-chat-summary-actions">
              <ConversationInitiativesButton
                conversationId={initiativeConversationId}
                fallbackTitle={taskSession.objective || workspaceName}
                openDirectly
                stopClickPropagation
              />
              <span
                className={`task-session-chat-context-trigger ${
                  taskSession.hostAvailable === false
                    ? "task-session-chat-context-trigger--unavailable"
                    : ""
                }`}
              >
                {t(taskSession.hostAvailable === false
                  ? "page.task_detail.session_host_unavailable"
                  : "page.task_detail.session_plan_label")}
                <span className="task-session-chat-context-chevron" aria-hidden="true" />
              </span>
            </div>
          </summary>
          <div className="task-session-chat-context">
            {taskSession.hostAvailable === false && (
              <p className="task-session-chat-host-error" role="status">
                {t("page.task_detail.session_host_unavailable_copy")}
              </p>
            )}
            {taskSession.objective && (
              <div className="task-session-chat-objective">
                <span className="task-session-chat-eyebrow">
                  {t("page.task_detail.session_goal_label")}
                </span>
                <p>{taskSession.objective}</p>
              </div>
            )}
            {Boolean(taskSession.phases?.length) && (
              <div className="task-session-chat-plan">
                <span className="task-session-chat-eyebrow">
                  {t("page.task_detail.session_plan_label")}
                </span>
                <ol className="task-session-chat-phases">
                  {taskSession.phases?.map((phase, index) => (
                    <li className="task-session-chat-phase" key={`${index}:${phase}`}>
                      <span className="task-session-chat-phase-index" aria-hidden="true">
                        {index + 1}
                      </span>
                      <span>{phase}</span>
                    </li>
                  ))}
                </ol>
              </div>
            )}
          </div>
        </details>
      )}
      {/* ── Header ── */}
      {!isTaskSession && (
      <div className="embedded-chat-header embedded-chat-header--workspace">
        <div className="workspace-chat-header-main">
          {(() => {
            if (workspaceCoverUrl) {
              return (
                <img
                  src={workspaceCoverUrl}
                  alt=""
                  className="workspace-chat-header-icon"
                  style={{
                    objectFit: "cover",
                  }}
                />
              );
            }
            if (workspace) {
              return (
                <WorkspaceIconTile
                  workspace={workspace}
                  size={32}
                  iconSize={16}
                  style={{ borderRadius: 10, flexShrink: 0 }}
                />
              );
            }
            const abbr = (workspaceName || "WS")
              .split(/\s+/)
              .map((w) => w[0])
              .join("")
              .slice(0, 2)
              .toUpperCase();
            const colors = [
              "#6d6fb2",
              "#9079c2",
              "#c96a98",
              "#cf9b44",
              "#4f9c84",
              "#5f84bd",
            ];
            const colorIdx =
              (workspaceName || "")
                .split("")
                .reduce((a, c) => a + c.charCodeAt(0), 0) % colors.length;
            return (
              <div
                style={{
                  width: 32,
                  height: 32,
                  borderRadius: 10,
                  flexShrink: 0,
                  background: colors[colorIdx],
                  color: "#fff",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  fontSize: 15,
                  fontWeight: 700,
                }}
              >
                {abbr}
              </div>
            );
          })()}
          <div style={{ minWidth: 0 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <h2
                className="workspace-chat-title"
                style={{
                  fontSize: 15,
                  fontWeight: 600,
                  lineHeight: 1.2,
                  margin: 0,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {workspaceName || t("component.workspace_chat.workspace_chat")}
              </h2>
              {showSimulationRuntime && <WorkspaceSimulationChip />}
              {/* Just you is the normal state; the count only says something once there are others. */}
              {workspaceParticipantCount > 1 && (
              <AnchoredPopover
                align="left"
                width={320}
                ariaLabel={t("component.workspace_chat.participants")}
                panelClassName="workspace-chat-members-popover"
                trigger={(
                  <button
                    type="button"
                    className="chat-model-badge workspace-chat-members-trigger"
                    aria-label={t("component.workspace_chat.participant_count", {
                      count: workspaceParticipantCount,
                    })}
                  >
                    <IconUsers size={12} />
                    <span>
                      {workspaceParticipantCount} {t("component.workspace_chat.members")}
                    </span>
                  </button>
                )}
              >
                <div className="workspace-chat-members-panel">
                  <div className="workspace-chat-members-heading">
                    <strong>{t("component.workspace_chat.participants")}</strong>
                    <span>{workspaceParticipantCount}</span>
                  </div>
                  <div className="workspace-chat-members-section">
                    <span className="workspace-chat-members-section-label">
                      {t("component.workspace_chat.team_members")}
                    </span>
                    <div className="workspace-chat-members-list" role="list">
                      {humanMembers.map((member) => {
                        const name = member.display_name || member.email || t("page.users.role_member");
                        return (
                          <div
                            className="workspace-chat-member-row"
                            role="listitem"
                            key={member.user_id || member.id}
                          >
                            <UserAvatar
                              name={name}
                              avatarUrl={member.avatar_url}
                              type="user"
                              size={30}
                            />
                            <span className="workspace-chat-member-copy">
                              <strong>{name}</strong>
                              <small>
                                {member.user_id === currentUser?.id
                                  ? t("component.workspace_chat.you")
                                  : member.role || t("page.users.role_member")}
                              </small>
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                  {agentList.length > 0 && (
                    <div className="workspace-chat-members-section">
                      <span className="workspace-chat-members-section-label">
                        {t("component.workspace_chat.ai_agents")}
                      </span>
                      <div className="workspace-chat-members-list" role="list">
                        {agentList.map((agent) => (
                          <div
                            className="workspace-chat-member-row"
                            role="listitem"
                            key={agent.id}
                          >
                            <UserAvatar
                              name={agent.name}
                              avatarUrl={agent.avatar_url}
                              type="agent"
                              seed={agentAvatarSeed(agent)}
                              size={30}
                            />
                            <span className="workspace-chat-member-copy">
                              <strong>{agent.name}</strong>
                              <small>{t("component.workspace_chat.ai_agent")}</small>
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </AnchoredPopover>
              )}
            </div>
            {showSimulationRuntime && <WorkspaceSimulationStatus runtime={simulationRuntime} />}
            {streaming && !waitingOnApproval ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 6,
                  marginTop: 2,
                }}
              >
                <AgentActivityOrb activity={activeWorkspaceActivity} />
              </div>
            ) : null}
            {/* Who you are talking to lives in the composer placeholder. */}
          </div>
        </div>
        <div className="workspace-chat-header-actions">
          {usageGuide && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setGuideOpen(true)}
              ariaLabel={t("page.blueprint_detail.workspace_usage_guide", { name: workspaceName || workspace?.name || "Workspace" })}
              title={t("page.blueprint_detail.workspace_usage_guide", { name: workspaceName || workspace?.name || "Workspace" })}
              style={{ width: 30, padding: 0, display: "inline-flex", alignItems: "center", justifyContent: "center" }}
            >
              <IconHelp size={18} />
            </Button>
          )}
          <WorkspaceConnectionNotice workspaceId={workspaceId} variant="icon" />
          {!isSimple && threadRef && !isTaskSession && (
            <ConversationInitiativesButton
              conversationId={initiativeConversationId}
              fallbackTitle={workspaceName}
            />
          )}
          {!isSimple && !threadRef && (
            <>
            {canToggleWorkspace && !showSimulationRuntime && (
              <AnchoredPopover
                align="right"
                width={360}
                openOnHover
                onOpenChange={(open) => {
                  if (!open) return;
                  setAutonomyGoalsWanted(true);
                  if (workspaceAutonomyGoalsQuery.data !== undefined) {
                    void workspaceAutonomyGoalsQuery.refetch();
                  }
                }}
                ariaLabel={workspaceLifecycleActionLabel}
                panelClassName="workspace-chat-autonomy-popover"
                trigger={(
                  <button
                    type="button"
                    ref={workspaceLifecycleTriggerRef}
                    className="btn-manor-ghost workspace-chat-lifecycle-trigger"
                    disabled={toggleWorkspaceLifecycle.isPending}
                    aria-label={workspaceLifecycleActionLabel}
                  >
                    {toggleWorkspaceLifecycle.isPending ? (
                      <LoadingSpinner size={16} />
                    ) : (
                      <span
                        className="workspace-chat-lifecycle-icon"
                        data-state={autonomousRunning ? "active" : "paused"}
                        aria-hidden="true"
                      >
                        {autonomousRunning ? <IconPause size={17} /> : <IconPlay size={17} />}
                      </span>
                    )}
                  </button>
                )}
              >
                  {({ close }) => (
                    <div className="workspace-chat-autonomy-panel">
                      <div className="workspace-chat-autonomy-header">
                        <strong>{t("component.workspace_chat.workspace_goals_title")}</strong>
                        <button
                          type="button"
                          ref={autonomyGoalAddButtonRef}
                          className="workspace-chat-autonomy-header-add"
                          aria-label={t("page.goal_explorer.add_goal")}
                          title={t("page.goal_explorer.add_goal")}
                          disabled={
                            workspaceAutonomyGoalsQuery.isLoading
                            || workspaceAutonomyGoalsQuery.isError
                            || Boolean(autonomyGoalEditor)
                            || saveWorkspaceAutonomyGoal.isPending
                          }
                          onClick={() => {
                            autonomyGoalEditorOriginRef.current = { kind: "add" };
                            setAutonomyGoalEditor({ id: null, title: "" });
                          }}
                        >
                          <IconPlus size={17} />
                        </button>
                      </div>

                      <div className="workspace-chat-autonomy-body">
                        {workspaceAutonomyGoalsQuery.isLoading ? (
                          <div className="workspace-chat-autonomy-state" aria-live="polite">
                            <LoadingSpinner size={18} />
                            <span className="sr-only">{t("page.workspace_detail.loading_goals")}</span>
                          </div>
                        ) : workspaceAutonomyGoalsQuery.isError ? (
                          <div className="workspace-chat-autonomy-state workspace-chat-autonomy-state--error" role="alert">
                            <strong>{t("component.workspace_chat.workspace_goals_load_failed")}</strong>
                            <Button
                              variant="outline"
                              size="sm"
                              onClick={() => void workspaceAutonomyGoalsQuery.refetch()}
                            >
                              <IconRefresh size={14} />
                              {t("page.workspace_stats.try_again")}
                            </Button>
                          </div>
                        ) : (
                          <>
                            {autonomyGoalEditor?.id === null && autonomyGoalEditorForm}
                            {workspaceAutonomyGoals.length === 0 && !autonomyGoalEditor && (
                              <div className="workspace-chat-autonomy-state workspace-chat-autonomy-state--empty">
                                <strong>{t("page.workspace_detail.no_goals_yet")}</strong>
                              </div>
                            )}
                            {workspaceAutonomyGoals.length > 0 && (
                              <div className="workspace-chat-autonomy-list" role="list">
                                {workspaceAutonomyGoals.map((goal) => (
                                  autonomyGoalEditor?.id === goal.id ? (
                                    <div role="listitem" key={goal.id}>
                                      {autonomyGoalEditorForm}
                                    </div>
                                  ) : (
                                    <div className="workspace-chat-autonomy-row" role="listitem" key={goal.id}>
                                      <strong title={goal.title || undefined}>
                                        {goal.title || t("component.session_switcher.untitled")}
                                      </strong>
                                      <button
                                        type="button"
                                        ref={(node) => {
                                          if (node) autonomyGoalEditButtonRefs.current.set(goal.id, node);
                                          else autonomyGoalEditButtonRefs.current.delete(goal.id);
                                        }}
                                        className="workspace-chat-autonomy-row-action"
                                        aria-label={t("component.workspace_chat.edit_goal_named").replace(
                                          "{name}",
                                          goal.title || t("component.session_switcher.untitled"),
                                        )}
                                        disabled={Boolean(autonomyGoalEditor) || saveWorkspaceAutonomyGoal.isPending}
                                        onClick={() => {
                                          autonomyGoalEditorOriginRef.current = {
                                            kind: "edit",
                                            goalId: goal.id,
                                          };
                                          setAutonomyGoalEditor({
                                            id: goal.id,
                                            title: goal.title || "",
                                          });
                                        }}
                                      >
                                        <IconEdit size={15} />
                                      </button>
                                    </div>
                                  )
                                ))}
                              </div>
                            )}
                          </>
                        )}
                      </div>

                      <div className="workspace-chat-autonomy-footer">
                        <Button
                          variant="outline"
                          size="sm"
                          className="workspace-chat-autonomy-start"
                          ariaLabel={workspaceLifecycleActionLabel}
                          disabled={
                            Boolean(autonomyGoalEditor)
                            || saveWorkspaceAutonomyGoal.isPending
                            || toggleWorkspaceLifecycle.isPending
                          }
                          loading={toggleWorkspaceLifecycle.isPending}
                          onClick={() => runWorkspaceLifecycleFromPanel(close)}
                        >
                          {!toggleWorkspaceLifecycle.isPending && (
                            autonomousRunning ? <IconPause size={14} /> : <IconPlay size={14} />
                          )}
                          {workspaceLifecycleActionLabel}
                        </Button>
                      </div>
                    </div>
                  )}
              </AnchoredPopover>
            )}
            <WorkspaceStatsQuickAccess
              workspaceId={workspaceId}
              workspace={workspace}
              workspaceName={workspaceName}
              initiativeConversationId={initiativeConversationId}
              enabled={supportingQueriesEnabled}
              canManage={Boolean(workspace && canManageWorkspace(currentUser, workspaceStaff || []))}
            />
            </>
          )}
          {!threadRef && (
            <>
              {appSwitchVisible && appDiscovery.badgeVisible && (
                <FeatureDiscoveryBadge
                  label={t("component.feature_discovery.new")}
                  onClick={appDiscovery.reveal}
                  expanded={appDiscovery.open}
                  controls="workspace-app-feature-discovery"
                />
              )}
              {appSwitchVisible && <div className="workspace-app-display-switch" role="group" aria-label={t("component.workspace_app_view.page_tab")}>
                {(["chat", "split", "app"] as const).map((mode) => {
                  const active = (appOpen && !outputOpen ? appDisplayMode : "chat") === mode;
                  return (
                    <button
                      key={mode}
                      type="button"
                      className={active ? "is-active" : ""}
                      aria-pressed={active}
                      onClick={() => {
                        if (mode !== "chat") setAppUsed(true);
                        setOutputOpen(false);
                        changeAppDisplay(mode);
                      }}
                    >
                      {t(`component.workspace_app_view.display_${mode}`)}
                    </button>
                  );
                })}
              </div>}
            </>
          )}
        </div>
      </div>
      )}

      {!isTaskSession && !threadRef && appSwitchVisible && appDiscovery.open && (
        <FeatureDiscoveryHint
          id="workspace-app-feature-discovery"
          title={t("component.feature_discovery.workspace_app_title")}
          description={t("component.feature_discovery.workspace_app_description")}
          actionLabel={t("component.feature_discovery.explore_workspace_app")}
          laterLabel={t("component.feature_discovery.later")}
          onAction={() => {
            setAppUsed(true);
            setOutputOpen(false);
            changeAppDisplay("split");
          }}
          onDismiss={appDiscovery.dismiss}
        />
      )}

      {/* ── Agent chips (simple: team visibility; professional: quick view) ── */}
      {!isTaskSession && (workspaceAgentsLoading ? (
        <div className="embedded-agents-row" aria-hidden="true">
          <SkeletonLine width={112} height={24} radius={999} />
          <SkeletonLine width={92} height={24} radius={999} />
          <SkeletonLine width={84} height={24} radius={999} />
        </div>
      ) : agentList.length > 0 && (
        <div className="embedded-agents-row">
          <span className="agent-chip agent-chip--selected">
            <ManorAvatar size={14} />
            {MANOR_AGENT_NAME}
          </span>
          {(agentsExpanded ? agentList : agentList.slice(0, 5)).map((agent) => {
            const content = <>
              <UserAvatar
                name={agent.name}
                avatarUrl={agent.avatar_url}
                type="agent"
                seed={agentAvatarSeed(agent)}
                size={14}
              />
              {agent.name}
            </>;
            return isSimple ? (
              <span key={agent.id} className="agent-chip" style={{ cursor: "default" }}>
                {content}
              </span>
            ) : (
              <button
                key={agent.id}
                type="button"
                className="agent-chip"
                onClick={() => openAgentQuickView(agent)}
              >
                {content}
              </button>
            );
          })}
          {agentList.length > 5 && (
            <button
              type="button"
              className="agent-chip agent-chip--more"
              onClick={() => setAgentsExpanded((v) => !v)}
            >
              {agentsExpanded
                ? t("component.workspace_chat.show_less")
                : `+${agentList.length - 5}`}
            </button>
          )}
        </div>
      ))}

      {showSimulationRuntime && canToggleWorkspace && (
        <PromoteWorkspaceModal
          open={promoteSimulationOpen}
          onClose={() => setPromoteSimulationOpen(false)}
          workspaceId={workspaceId}
          workspaceName={workspaceName || workspace?.name}
        />
      )}

      {/* ── Messages and floating run status ── */}
      <div
        ref={workspaceChatHistoryStageRef}
        className={`workspace-chat-history-stage${
          isTaskSession ? "" : " workspace-chat-history-stage--floating"
        }`}
      >
        <div className="embedded-chat-body-wrap workspace-chat-body-wrap chat-scroll-rail-host">
        <div
          ref={chatBodyRef}
          tabIndex={0}
          className={`embedded-chat-body ${
            timelineItems.length === 0 &&
            !showSimulationRuntime &&
            !showBlueprintAssetInitialization
              ? "embedded-chat-body--empty workspace-chat-body--empty"
              : ""
          }`}
        >
        <div ref={chatContentRef} className="chat-scroll-content">
        {workspaceThreadLoading ? (
          <ChatMessagesSkeleton rows={5} />
        ) : timelineItems.length === 0 &&
          !showSimulationRuntime &&
          !showBlueprintAssetInitialization && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              height: "100%",
            }}
          >
            {!isTaskSession ? (
              <div className="chat-empty-welcome workspace-chat-welcome">
                {workspace && <WorkspaceIconTile workspace={workspace} size={56} iconSize={26} style={{ borderRadius: 16 }} />}
                {/* Arriving from Create: say it is made and where its work will happen. */}
                {justCreated ? (
                  <>
                    <h1 className="chat-empty-welcome-title">
                      {t(autonomousRunning ? "component.workspace_chat.created_title_running" : "component.workspace_chat.created_title")}
                    </h1>
                    <p className="workspace-chat-empty-copy">
                      {t("component.workspace_chat.created_copy", { name: workspaceName || workspace?.name || "" })}
                    </p>
                  </>
                ) : (
                  <>
                    <h1 className="chat-empty-welcome-title">{workspace?.description?.split(/(?<=[.!?。！？])\s*/)[0] || workspaceName || workspace?.name}</h1>
                    <p className="workspace-chat-empty-copy">
                      {t(isSimple ? "component.chat_input_footer.simple_placeholder" : "component.workspace_chat.empty_copy")}
                    </p>
                  </>
                )}
                {!isSimple && workflowStarterOptions.length > 0 && (
                  <div className="manor-welcome-chips">
                    {workflowStarterOptions.slice(0, 4).map((workflow) => (
                      <button
                        key={workflow.bindingId}
                        type="button"
                        className="manor-welcome-chip"
                        title={workflow.description || undefined}
                        onClick={() => setAppWorkflowSeed({ key: crypto.randomUUID(), workflow })}
                      >
                        {workflow.title}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            ) : (
            <div style={{ textAlign: "center" }}>
              <div
                style={{
                  width: 64,
                  height: 64,
                  borderRadius: 16,
                  background: "linear-gradient(135deg, #f2f6f5, #e5eeeb)",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  margin: "0 auto 16px",
                }}
              >
                <IconChatBubble size={32} style={{ color: "#4f7d75" }} />
              </div>
              <p className="workspace-chat-empty-title">
                {t(taskSession?.hostAvailable === false
                  ? "page.task_detail.session_host_unavailable"
                  : "page.task_detail.session_ready_title")}
              </p>
              <p className="workspace-chat-empty-copy">
                {taskSession?.hostAvailable === false
                  ? t("page.task_detail.session_host_unavailable_copy")
                  : t("page.task_detail.session_ready_copy", {
                      agent: taskSession?.hostName || MANOR_AGENT_NAME,
                    })}
              </p>
            </div>
            )}
          </div>
        )}

        {timelineItems.length > 0 && workspaceHistoryState.hasMore && (
          <div className="chat-history-load-more">
            <button
              type="button"
              className="chat-history-load-more-button"
              disabled={loadingOlderMessages}
              onClick={handleLoadOlderMessages}
            >
              {loadingOlderMessages && <LoadingSpinner size={13} />}
              {t("page.chat_history.load_earlier_messages")}
            </button>
          </div>
        )}

        {renderTimeline.map((item, itemIndex) => {
          const { divider, continuation, continuationTime, joinedAbove, joinedBelow } = timelineDecorations[itemIndex] || {
            divider: "",
            continuation: false,
            continuationTime: false,
            joinedAbove: false,
            joinedBelow: false,
          };
          const joinClass = `${joinedAbove ? "chat-message-row--joined-above" : ""} ${joinedBelow ? "chat-message-row--joined-below" : ""}`;
          const rendered = (() => {
          if (item.kind === "activity-run") {
            return (
              <WsActivityRun
                key={item.key}
                markerId={item.key}
                msgs={item.msgs}
              />
            );
          }
          if (item.kind === "workflow-run") {
            return (
              <WsWorkflowRunLine
                key={item.key}
                markerId={item.key}
                anchorId={item.msg.id}
                anchorOwnsBubble={hasOwnBubble(item.msg)}
                row={item.row}
                workspaceId={workspaceId}
                appEntryKey={appRunEntryKey(item.row)}
                onRequestChanges={openRunInApp}
              />
            );
          }
          if (item.kind === "persisted") {
            if (isActivityMessage(item.msg)) {
              const persistedStrategistActivity =
                item.msg.meta?.strategist_activity;
              const realtimeStrategistActivity =
                realtimeStrategistActivityById.get(item.msg.id);
              const persistedStrategistState =
                persistedStrategistActivity?.state;
              const persistedStrategistActivityIsTerminal =
                isStrategistActivityTerminalState(persistedStrategistState);
              const strategistActivity =
                realtimeStrategistActivity &&
                !persistedStrategistActivityIsTerminal
                ? {
                    ...(persistedStrategistActivity || {}),
                    ...realtimeStrategistActivity,
                  }
                : persistedStrategistActivity;
              const strategistActivityReconciliationIsStopped =
                strategistActivityReconciliationStopped(strategistActivity);
              return (
                <WsActivityLine
                  key={item.key}
                  markerId={item.key}
                  msg={item.msg}
                  strategistActivity={strategistActivity}
                  announceFailure={realtimeStrategistActivity?.state === "failed"}
                  processing={
                    strategistActivity?.state === "running" &&
                    !strategistActivityReconciliationIsStopped &&
                    (Boolean(realtimeStrategistActivity) ||
                      typeof strategistActivity?.started_at === "string")
                  }
                  stream={
                    item.msg.meta?.workspace_lifecycle !== true &&
                    Boolean(item.msg.meta?.strategist_activity) &&
                    !strategistActivityReconciliationIsStopped &&
                    realtimeStrategistActivityIds.has(item.msg.id)
                  }
                  onStreamComplete={completeRealtimeStrategistActivityStream}
                />
              );
            }
            const completionFeedbackKey = completionFeedbackSubjectKey(item.msg);
            return (
              <WsMessageRow
                key={item.key}
                markerId={item.key}
                workspaceId={workspaceId}
                highlighted={pendingActionHighlight.highlightedMessageId === item.msg.id}
                msg={joinedReplyBlocks.has(item.key)
                  ? { ...item.msg, assistant_blocks: joinedReplyBlocks.get(item.key) }
                  : item.msg}
                attentionKeys={workspaceMessagesPage?.unseen_action_keys?.[item.msg.id]}
                subToAgent={subToAgent}
                currentUserName={currentUserName}
                currentUserAvatar={currentUserAvatar}
                currentUserId={currentUser?.id || null}
                onResolve={handleResolve}
                onHitlAction={handleHitlAction}
                onHitlSettled={refreshWorkspaceChat}
                streaming={workspaceMessageOwnsStream(item.msg, localMsgs, streaming)}
                presentingAgentGreeting={item.msg.id === activeAgentGreetingId}
                actionResetToken={actionResetTokens[item.msg.id] || 0}
                actionError={actionErrors[item.msg.id]}
                batchedCardIds={batchedCardIds}
                repliedCardIds={repliedCardIds}
                batchLead={batchLeadByMessage.get(item.msg.id)}
                onBatchDecision={(group, decision) => { void decideBatch(group, decision); }}
                onBatchReviewEach={(group) => setReviewEachBatches((previous) => new Set([...previous, group.key]))}
                onFeedback={handleTaskCompletionFeedback}
                messageFeedbackValue={
                  messageFeedback[completionFeedbackKey || item.msg.id] || null
                }
                onMessageFeedback={handleMessageFeedback}
                onArtifactOpen={openWorkspaceArtifact}
                suppressedTaskReferenceId={isTaskSession ? threadRef?.id : undefined}
                onResponseSurfaceSubmit={handleResponseSurfaceSubmit}
                responseSurfaceSubmissionReceipts={responseSurfaceSubmissionReceipts}
                onAnswerQuestion={(answer) => { void handleSend(answer, []); }}
                onConfigureLedgers={
                  !isSimple && canToggleWorkspace && !threadRef
                    ? openLedgerConfiguration
                    : undefined
                }
                continuation={continuation}
                continuationTime={continuationTime}
                joinClass={joinClass}
                joinedBelow={joinedBelow}
              />
            );
          }

          const restoredAgent = item.msg.role === "assistant" && !item.msg.agentName && item.msg.id
            ? subToAgent.get(persistedById.get(item.msg.id)?.author_subscription_id || "")
            : undefined;
          const msg = restoredAgent
            ? { ...item.msg, agentName: restoredAgent.name, agentColor: agentColor(restoredAgent.name) }
            : item.msg;
          // The live reply and its saved copy must draw the same avatar: both
          // come from the agent record, never from a name-seeded placeholder.
          const liveAgent = restoredAgent
            || (item.msg.id ? subToAgent.get(persistedById.get(item.msg.id)?.author_subscription_id || "") : undefined)
            || agentList.find((agent) => agent.name === msg.agentName);
          const delegatedRuns =
            msg.role === "assistant" ? msg.sub_agent_events || [] : [];
          const localTools =
            msg.role === "assistant"
              ? ((msg.tool_calls || []) as ToolCall[])
              : [];
          const localCodingNotice =
            msg.role === "assistant" ? maybeLocalCodingRunNoticeForTools(localTools) : null;
          const rawBubbleContent = localCodingNotice || msg.content;
          const isStreamingAssistant = workspaceMessageOwnsStream(msg, localMsgs, streaming);
          const retryableLocalAssistant = isWorkspaceChatFailedTurn(
            msg,
            rawBubbleContent,
          );
          const bubbleContent = retryableLocalAssistant
            ? workspaceChatFailureContent(msg, rawBubbleContent)
            : rawBubbleContent;
          const renderedBubbleDisplay = parseUserMessageDisplay(
            msg,
            { content: bubbleContent, streaming: isStreamingAssistant },
          );
          const renderedBubbleContent = renderedBubbleDisplay.cleanContent;
          const messageDisplay = localCodingNotice
            ? parseUserMessageDisplay(msg, {
                renderedContent: renderedBubbleContent,
                streaming: isStreamingAssistant,
              })
            : renderedBubbleDisplay;
          const messageQueueStatus = msg.role === "assistant" && isStreamingAssistant && !runtimeHumanInput
            ? runtimeQueueStatus : undefined;
          const localAssistantBlocks =
            msg.role === "assistant" &&
            !retryableLocalAssistant &&
            (Boolean(messageQueueStatus) || (isStreamingAssistant && !runtimeHumanInput && localTools.length === 0) || (Array.isArray(msg.assistant_blocks) &&
            msg.assistant_blocks.length > 0));
          const showFallbackProcess = !retryableLocalAssistant && !localAssistantBlocks && localTools.length > 0;
          const actionCopyText = msg.role === "user"
            ? String(bubbleContent || "")
            : retryableLocalAssistant
              ? renderedBubbleContent
              : formatUserFacingStructuredText(
                  chatMessageActionText(msg, bubbleContent, isStreamingAssistant),
                );
          const visibleMessageFileReferences = messageDisplay.references;
          // A reply always has its bubble: speaker, text, then its process.
          const showMessageBubble = msg.role !== "user" || Boolean(
            renderedBubbleContent || visibleMessageFileReferences.length > 0 || messageDisplay.sites.length > 0,
          );
          const messageArtifacts =
            msg.role === "assistant"
              ? withoutFilesUnderReview(
                  filterMessageArtifactsAlreadyRepresented(
                    { ...msg, tool_calls: localTools },
                    workspaceFileArtifacts(
                      { ...msg, tool_calls: localTools },
                      isStreamingAssistant,
                    ),
                    true,
                    {
                      renderedContent: renderedBubbleContent,
                      streaming: isStreamingAssistant,
                    },
                  ),
                  isStreamingAssistant ? runtimeHumanInput?.reviewFiles : undefined,
                )
              : [];
          const canRateLocalMessage = Boolean(
            msg.role === "assistant" &&
              msg.id &&
              (msg.conversation_id || wsConversationId),
          );
          const showLocalMessageActions = Boolean(
            actionCopyText.trim() || canRateLocalMessage,
          );
          const showLocalMessageMeta = !joinedBelow && Boolean(
            !isStreamingAssistant ||
              renderedBubbleContent ||
              localTools.length > 0 ||
              visibleMessageFileReferences.length > 0 ||
              messageDisplay.sites.length > 0 ||
              messageArtifacts.length > 0,
          );
          const messageAnchorId = `workspace-chat-message-${msg.id || item.key}`;
          const messageReturnTo = `${location.pathname}${location.search}#${messageAnchorId}`;
          return (
            <div
              key={item.key}
              id={messageAnchorId}
              data-chat-scroll-marker-id={item.key}
              className={`chat-message-row chat-message-shell ${msg.role === "user" ? "chat-message-row--user" : ""} ${continuation ? "chat-message-row--continuation" : ""} ${joinClass}`}
            >
              {continuation ? (
                <span className="chat-avatar-spacer" aria-hidden="true" />
              ) : msg.role === "user" ? (
                <UserAvatar
                  name={currentUserName}
                  avatarUrl={currentUserAvatar}
                  type="user"
                  size={32}
                />
              ) : msg.agentName === MANOR_AGENT_NAME || !msg.agentName ? (
                <ManorAvatar size={32} />
              ) : (
                <UserAvatar
                  name={msg.agentName}
                  avatarUrl={liveAgent?.avatar_url}
                  type="agent"
                  seed={liveAgent ? agentAvatarSeed(liveAgent) : msg.agentName}
                  size={32}
                />
              )}
              <div
                className={`chat-message-col ${msg.role === "user" ? "chat-message-col--user" : ""}`}
              >
                {showMessageBubble && (
                  <div
                  className={`chat-bubble ${msg.role === "user" ? "chat-bubble--user" : "chat-bubble--bot"} ${
                    msg.role === "assistant" && isStreamingAssistant && !renderedBubbleContent && !localAssistantBlocks
                      ? "chat-bubble--activity"
                      : ""
                  }`}
                >
                  {msg.role !== "user" && (!continuation || continuationTime) && (
                    <div className="chat-bubble-header">
                      {!continuation && (
                        <span
                          className="chat-sender-name chat-sender-name--agent"
                          style={
                            msg.agentColor
                              ? ({ "--chat-agent-name-color": msg.agentColor } as CSSProperties)
                              : undefined
                          }
                        >
                          {msg.agentName || MANOR_AGENT_NAME}
                        </span>
                      )}
                      <ChatTimestamp timestamp={msg.timestamp} className="chat-timestamp chat-bubble-time" />
                    </div>
                  )}
                  {/* The work behind the reply opens the bubble, live or finished. */}
                  {localAssistantBlocks && (
                    <AssistantMessageBlocks
                      blocks={msg.assistant_blocks}
                      content={renderedBubbleContent}
                      keyPrefix={item.key}
                      streaming={isStreamingAssistant}
                      hideProcess={isSimple}
                      minimal
                      part="process"
                      queueStatus={messageQueueStatus}
                          queueActivity={messageQueueStatus ? runtimeWait.activity : undefined}
                          queueFeed={messageQueueStatus ? runtimeWait.feed : undefined}
                      subAgentRuns={delegatedRuns}
                      sourceMessageId={msg.id || ""}
                      pendingActionKind={assistantPendingActionKindForMessage(msg)}
                      hitlRequests={msg.hitl_requests}
                    />
                  )}
                  {showFallbackProcess && (
                    <ToolCallList
                      tools={localTools}
                      hideDetails={isSimple}
                      keyPrefix={item.key}
                      subAgentRuns={delegatedRuns}
                      streaming={isStreamingAssistant}
                      stepsSummary
                    />
                  )}
                  {/* The question reads under the turn's status line, where
                      the reply continues once it is answered. */}
                  {isStreamingAssistant && runtimeHumanInput && (
                    <RuntimeHumanInputCard
                      input={runtimeHumanInput}
                      onSubmit={submitRuntimeHumanInput}
                      busy={runtimeInputBusy}
                      workspaceId={workspaceId}
                    />
                  )}
                  {localAssistantBlocks ? (
                    <AssistantMessageBlocks
                      blocks={msg.assistant_blocks}
                      content={renderedBubbleContent}
                      keyPrefix={item.key}
                      streaming={isStreamingAssistant}
                      hideProcess={isSimple}
                      minimal
                      part="content"
                      collapseLongFinal
                      queueStatus={messageQueueStatus}
                          queueActivity={messageQueueStatus ? runtimeWait.activity : undefined}
                          queueFeed={messageQueueStatus ? runtimeWait.feed : undefined}
                      subAgentRuns={delegatedRuns}
                      onResponseSurfaceSubmit={handleResponseSurfaceSubmit}
                      sourceMessageId={msg.id || ""}
                      pendingActionKind={assistantPendingActionKindForMessage(msg)}
                      hitlRequests={msg.hitl_requests}
                      responseSurfaceSubmissionReceipts={responseSurfaceSubmissionReceipts}
                      onConfigureWorkspaceLedgers={
                        !isSimple && canToggleWorkspace && !threadRef
                          ? openLedgerConfiguration
                          : undefined
                      }
                    />
                  ) : renderedBubbleContent ? (
                    <ExpandableWorkspaceMarkdown
                      content={msg.role === "user" ? renderedBubbleContent : formatUserFacingStructuredText(renderedBubbleContent)}
                      isUser={msg.role === "user"}
                      collapsible
                      streaming={isStreamingAssistant}
                    />
                  ) : isStreamingAssistant && !runtimeQueueStatus ? (
                    <AgentActivityOrb
                      activity={inferAgentActivity(msg)}
                      className="agent-activity-orb--message"
                    />
                  ) : null}
                  <AssistantReplyResults
                    references={visibleMessageFileReferences}
                    sites={messageDisplay.sites}
                    align={msg.role === "user" ? "right" : "left"}
                    returnTo={messageReturnTo}
                    toolCalls={localTools}
                  />
                  {msg.role === "assistant" && (
                    <ArtifactSummaryCards
                      artifacts={messageArtifacts}
                      onOpen={(artifact) =>
                        openWorkspaceArtifact(artifact, messageAnchorId)
                      }
                    />
                  )}
                  </div>
                )}
                {showLocalMessageMeta && (msg.role === "user" || showLocalMessageActions) && (
                  <div
                    className={`chat-message-meta-row ${
                      msg.role === "user" ? "chat-message-meta-row--user" : ""
                    } ${showLocalMessageActions ? "chat-message-meta-row--actions" : ""}`}
                  >
                    {msg.role === "user" ? <ChatTimestamp timestamp={msg.timestamp} /> : <span aria-hidden="true" />}
                    {showLocalMessageActions && (
                      <span className="chat-message-meta-actions">
                        <ChatMessageActions
                          align="right"
                          copyText={actionCopyText}
                          speechText={msg.role === "assistant" ? actionCopyText : undefined}
                          voiceScope={{ workspaceId, conversationId: msg.conversation_id || wsConversationId }}
                          copyLabel={t(
                            msg.role === "user"
                              ? "component.chat_message_actions.copy_request"
                              : "component.chat_message_actions.copy_response",
                          )}
                          feedbackValue={
                            msg.id ? messageFeedback[msg.id] || null : null
                          }
                          disabled={streaming}
                          onFeedback={
                            canRateLocalMessage
                              ? (rating) =>
                                  void handleMessageFeedback(
                                    msg.id || "",
                                    msg.conversation_id || wsConversationId,
                                    rating,
                                    actionCopyText,
                                  )
                              : undefined
                          }
                        />
                      </span>
                    )}
                  </div>
                )}
              </div>
            </div>
          );
          })();
          if (!divider) return rendered;
          return (
            <Fragment key={`day-${item.key}`}>
              <div className="ws-activity-line-row ws-date-divider" role="separator" aria-label={divider}>
                <span className="ws-activity-line">{divider}</span>
              </div>
              {rendered}
            </Fragment>
          );
        })}

        {showSimulationRuntime && (
          <WorkspaceSimulationCompletion
            runtime={simulationRuntime}
            onPromote={canToggleWorkspace ? promoteSimulationToLive : undefined}
          />
        )}

        {isSimple && shouldWatchBlueprintSetup && (blueprintSetupLoading || blueprintSetupError) && (
          <div className="workspace-chat-setup-status" role={blueprintSetupError ? "alert" : "status"}>
            <span className="workspace-chat-setup-status-copy">
              {t(blueprintSetupError
                ? "page.workspace_detail.blueprint_setup_check_failed"
                : "page.workspace_detail.checking_blueprint_setup")}
            </span>
            {blueprintSetupError && (
              <Button variant="ghost" size="sm" onClick={() => void refetchBlueprintSetup()}>
                {t("page.workspace_detail.check_setup_again")}
              </Button>
            )}
          </div>
        )}
        {manualBlueprintSetupChecks.map((check, index) => {
          const kind = check.todo_kind || check.kind || "";
          const tab = kind === "channel" ? "channels"
            : ["mcp_server", "mcp_configuration", "missing_skill"].includes(kind) ? "capabilities"
            : kind === "missing_agent" ? "agents"
            : kind === "knowledge_pack_content" ? "documents" : "settings";
          const destination = ["missing_integration", "browser_session"].includes(kind)
            ? "/integrations"
            : `/workspaces/${encodeURIComponent(workspaceId)}?tab=${tab}&setup=1`;
          return (
            <div className="workspace-chat-setup-status" role="status" key={String(check.key || index)}>
              <span className="workspace-chat-setup-status-copy">
                <strong>{t("page.workspace_detail.blueprint_setup_title")}</strong>
                <span>{String(check.reason || t("page.workspace_detail.setup_item_incomplete"))}</span>
              </span>
              <Link className="workspace-chat-setup-status-action" to={destination}>
                {t("page.workspace_detail.review_setup")}
              </Link>
            </div>
          );
        })}

        {showBlueprintAssetInitialization && (
          <div
            className={`workspace-chat-setup-status${
              blueprintAssetInitializationFailed
                ? " workspace-chat-setup-status--failed"
                : ""
            }`}
            role={blueprintAssetInitializationFailed ? "alert" : "status"}
            aria-live={blueprintAssetInitializationFailed ? "assertive" : "polite"}
          >
            <span className="workspace-chat-setup-status-icon" aria-hidden="true">
              {blueprintAssetInitializationFailed ? (
                <IconWarning size={18} />
              ) : (
                <LoadingSpinner size={18} />
              )}
            </span>
            <span className="workspace-chat-setup-status-copy">
              <strong>{t(
                blueprintAssetInitializationFailed
                  ? "component.workspace_chat.assets_initialization_failed"
                  : blueprintAssetInitializationRetrying
                    ? "component.workspace_chat.assets_initialization_retrying"
                    : "component.workspace_chat.assets_initializing",
              )}</strong>
              <span>{t(
                blueprintAssetInitializationFailed
                  ? "component.workspace_chat.assets_initialization_failed_desc"
                  : blueprintAssetInitializationRetrying
                    ? "component.workspace_chat.assets_initialization_retrying_desc"
                    : "component.workspace_chat.assets_initializing_desc",
              )}</span>
            </span>
            {blueprintAssetInitializationFailed && (
              <Link
                className="workspace-chat-setup-status-action"
                to={`/workspaces/${encodeURIComponent(workspaceId)}?tab=automations`}
              >
                {t("component.workspace_chat.review_setup_automation")}
              </Link>
            )}
          </div>
        )}

        </div>
        </div>
        <ChatScrollRail
          containerRef={chatBodyRef}
          markers={chatScrollRailMarkers}
          onNavigate={scrollToPosition}
        />
        </div>

        {!isTaskSession && (
          <div
            ref={workspaceChatFloatingLayerRef}
            className="workspace-chat-floating-layer"
          >
            {/* Live typing indicator for other members. */}
            {typingLabel && (
              <div className="workspace-chat-typing">
                <span className="chat-typing-dots">
                  <span />
                  <span />
                  <span />
                </span>
                <span>{typingLabel}</span>
              </div>
            )}

          </div>
        )}
      </div>

      {/* ── Footer / Input (shared composer with attach + voice + #) ── */}
      {showSimulationRuntime ? <WorkspaceSimulationComposerNotice /> : <ChatInputFooter
        attachments="documents"
        voiceScope={{ workspaceId, conversationId: voiceScopeConversationId, threadRefKind: threadRef?.kind, threadRefId: threadRef?.id }}
        onVoiceConversation={(id) => {
          setVoiceConversationId(id);
          void queryClient.invalidateQueries({ queryKey: ["workspace-chat", workspaceId] });
        }}
        value={input}
        onChange={handleInputChange}
        enterToSend
        streaming={streaming && !waitingOnApproval}
        showStopButton={!runtimeHumanInput}
        disabled={composerDisabled || remoteRunInFlight || taskSession?.hostAvailable === false}
        onSend={(text, attachments, manualSkills, context) => {
          void handleSend(text, attachments, manualSkills, null, context);
        }}
        onSendWorkflow={(text, attachments, manualSkills, workflow, context) => {
          void handleSend(text, attachments, manualSkills, workflow, context);
        }}
        onStop={handleStopRequest}
        topSlot={
          cardReply ? (
            <div className="composer-card-reply">
              <IconReply size={14} aria-hidden="true" />
              <span>{t("component.workspace_chat.replying_to_card", {
                title: cardReply.title || t("component.workspace_chat.this_card"),
              })}</span>
              <button
                type="button"
                aria-label={t("component.workspace_chat.cancel_card_reply")}
                onClick={() => setCardReply(null)}
              >
                <IconClose size={14} aria-hidden="true" />
              </button>
            </div>
          ) : !isSimple && !isTaskSession && timelineItems.length > 0 ? (
              <ChatModeTemplateGallery
                mode={chatMode}
                disabled={streaming || composerDisabled}
                samples={chatModeTemplateSamples(chatMode)}
                onSelect={async (sample) => {
                  try {
                    const remix = await prepareTemplateRemix(sample);
                    setInputDraft(remix.prompt);
                    setComposerSeed(
                      remix.attachments.length > 0
                        ? {
                            key: `artifact-template-${remix.attachments[0]?.id || Date.now()}-${Date.now()}`,
                            attachments: remix.attachments,
                          }
                        : null,
                    );
                    toast.success(
                      t("component.embedded_chat.template_ready").replace(
                        "{name}", sample.title,
                      ),
                    );
                    window.setTimeout(() => composerEditorRef.current?.focus(), 0);
                  } catch (error) {
                    toast.error(
                      t("component.embedded_chat.template_create_failed"),
                      error instanceof Error ? error.message : undefined,
                    );
                  }
                }}
            />
          ) : undefined
        }
        approvalSlot={<ApprovalModeTrigger scope={{ kind: "workspace", id: workspaceId }} />}
        modeSlot={
          !isTaskSession ? (
            <ChatModeToolbar
              mode={chatMode}
              payload={chatModePayload}
              onModeChange={handleChatModeChange}
              onPayloadChange={setChatModePayload}
              disabled={streaming || composerDisabled}
            />
          ) : undefined
        }
        replaceActionButtons={isTaskSession || chatMode !== "auto"}
        placeholder={
          remoteRunInFlight
            ? t("lib.api.conversation_run_active")
            : isTaskSession
            ? taskSession?.hostAvailable === false
              ? t("page.task_detail.session_host_unavailable_copy")
              : t("page.task_detail.session_reply_placeholder", {
                  agent: taskSession?.hostName || MANOR_AGENT_NAME,
                })
            : composerDisabled
              ? t("page.workspace_detail.workspace_paused")
              : mentionAgent
                ? t("component.chat_input_footer.message_mentioned_agent_placeholder", { agent: mentionAgent.name })
                : requestChatMode
                  ? getChatModeInputPlaceholder(chatMode, chatModePayload)
                  : t("component.workspace_chat.say_something_to", {
                      name: workspaceName || workspace?.name || MANOR_AGENT_NAME,
                    })
        }
        mentions={isTaskSession ? [] : mentionOptions}
        workflows={isTaskSession ? [] : workflowInvokeOptions}
        selectedMentions={isTaskSession ? [] : selectedMentions}
        onMentionSelect={handleMentionSelect}
        onMentionRemove={handleMentionRemove}
        editorRef={composerEditorRef}
        seedAttachments={composerSeed?.attachments}
        seedAttachmentsKey={composerSeed?.key}
        seedWorkflow={appWorkflowSeed?.workflow}
        seedWorkflowKey={appWorkflowSeed?.key}
      />}
    </div>
  );

  const showAppView = !isTaskSession && !threadRef && appOpen && !outputOpen;
  const appPaneAvailable = !isTaskSession && !threadRef && !outputOpen;
  const prepareAppWorkflowChat = (action: WorkspaceAppAction) => {
    const workflow = workflowInvokeOptions.find((item) => item.bindingId === action.binding_id);
    if (!workflow) return;
    setAppWorkflowSeed({ key: crypto.randomUUID(), workflow });
    changeAppDisplay("chat");
    window.requestAnimationFrame(() => composerEditorRef.current?.focus());
  };
  // An App entry's request gets the chat's latest reply; its result step draws it as the chat does:
  // the live session while it streams, then the saved message the chat shows once it is done.
  const latestAssistant = [...localMsgs].reverse().find((message) => message.role === "assistant");
  const latestSaved = [...sorted].reverse().find((message) => message.author_kind === "agent");
  const appLiveReply = streaming && latestAssistant ? { message: latestAssistant, streaming: true }
    : latestSaved ? {
      streaming: false,
      message: {
        id: latestSaved.id, role: "assistant" as const, content: String(latestSaved.body || ""),
        tool_calls: parseToolCalls(latestSaved.tool_calls) || [],
        assistant_blocks: latestSaved.assistant_blocks as ChatMessage["assistant_blocks"],
        sub_agent_events: delegatedAgentRunsFromMeta(latestSaved.meta),
        hitl_requests: (latestSaved.hitl_requests || undefined) as ChatMessage["hitl_requests"],
      },
    } : null;

  const launchAppAction = async (action: WorkspaceAppAction, request: string, documents: WorkflowDocumentRef[] = []) => {
    const prompt = [action.prompt || action.title, request].filter(Boolean).join("\n\n");
    // The form already put these files in Knowledge; the Agent reads them as attached documents.
    const attachments: AttachedItem[] = documents.map((document) => ({
      name: document.name || document.document_id, type: "knowledge", id: document.document_id, fsPath: document.fs_path || undefined,
    }));
    const completed = await handleSend(prompt, attachments, [], null, undefined, { appAgentId: action.agent_id, appAction: action.key });
    // The request and its reply are listed under this entry in Recent outputs.
    void queryClient.invalidateQueries({ queryKey: ["workspace-app-section", workspaceId] });
    if (completed !== true) throw new Error(t("component.workspace_app_view.start_error"));
    const session = useChatStreamStore.getState().sessions[streamSessionKey];
    const assistant = [...(session?.messages || [])].reverse().find((message) => message.role === "assistant");
    return {
      content: assistant?.content || "",
      files: (assistant?.attachments || []).flatMap((file) => file.document_id
        ? [{ id: file.document_id, name: file.name }]
        : []),
    };
  };

  return (
    <div
      className={`embedded-chat-workbench workspace-chat-workbench ${
        isTaskSession ? "workspace-chat-workbench--task-session" : ""
      } ${
        outputOpen || showAppView ? "embedded-chat-workbench--output-open" : ""
      } ${
        showAppView ? "workspace-chat-workbench--app-open" : ""
      } ${
        showAppView && appDisplayMode === "app" ? "workspace-chat-workbench--app-only" : ""
      }`}
    >
      <ResizablePaneGroup
        panes={[
          {
            id: "chat",
            label: workspaceName || t("component.workspace_chat.workspace_chat"),
            initialSize: outputOpen ? 2 : 1,
            minSize: outputOpen ? 420 : showAppView ? 340 : undefined,
            collapsed: appPaneAvailable && appDisplayMode === "app",
            className: "embedded-chat-pane workspace-chat-pane",
            children: chatSurface,
          },
          ...(outputOpen
            ? [
                {
                  id: "output",
                  label: t("component.embedded_chat.output_panel"),
                  initialSize: 1,
                  minSize: 360,
                  className: "embedded-chat-pane embedded-chat-pane--output",
                  children: (
                    <OutputPanel
                      artifact={activeOutputArtifact}
                      updating={streaming}
                      onStop={closeWorkspaceArtifact}
                      returnTo={selectedArtifactReturnTo}
                    />
                  ),
                },
              ]
            : appPaneAvailable
            ? [
                {
                  id: "app",
                  label: t("component.workspace_app_view.title"),
                  initialSize: 1,
                  minSize: 300,
                  collapsed: appDisplayMode === "chat",
                  className: "embedded-chat-pane workspace-chat-app-pane",
                  children: (
                    <WorkspaceAppView
                      key={appPreviewDraftId || "saved"}
                      // Chat alone reads the view only to offer the switch; its sections wait until it is opened.
                      view={appOpen || appUsed ? shownAppViewQuery.data : undefined}
                      contextTitle={workspaceName || workspace?.name}
                      loading={!shownAppViewQuery.data && shownAppViewQuery.isFetching}
                      // The latest read's failure, kept while a busy server is asked again.
                      error={shownAppViewQuery.error ?? shownAppViewQuery.failureReason}
                      busy={streaming || remoteRunInFlight}
                      canStart={Boolean(shownAppViewQuery.data?.can_start) && !composerDisabled}
                      readOnlyNote={showSimulationRuntime ? t("component.workspace_simulation.app_after_promote") : undefined}
                      onRetry={() => { void shownAppViewQuery.refetch(); }}
                      draftPreview={appPreviewDraftId ? { draftId: appPreviewDraftId, onExit: exitAppPreview } : undefined}
                      onUse={() => setAppUsed(true)}
                      onAction={launchAppAction}
                      liveReply={appLiveReply}
                      canUseWorkflowChat={(action) => !isSimple && workflowInvokeOptions.some((item) => item.bindingId === action.binding_id)}
                      onOpenWorkflow={prepareAppWorkflowChat}
                      onEdit={() => {
                        setAppUsed(true);
                        changeAppDisplay("chat");
                        // A guided start: the agent first asks who the page is for, then designs it.
                        const prompt = t("component.workspace_app_view.edit_prompt");
                        if (composerDisabled || streaming || remoteRunInFlight) {
                          setInputDraft(prompt);
                          window.requestAnimationFrame(() => composerEditorRef.current?.focus());
                          return;
                        }
                        void handleSend(prompt, []);
                      }}
                      onClose={() => changeAppDisplay("chat")}
                      onSplit={() => changeAppDisplay("split")}
                    />
                  ),
                },
              ]
            : []),
        ]}
        storageKey={appPaneAvailable ? "workspace-chat-app-panes-v2" : "workspace-chat-output-panes"}
        onPaneCollapse={appPaneAvailable && appDisplayMode === "split" ? (id) => changeAppDisplay(id === "app" ? "chat" : "app") : undefined}
        className="embedded-chat-output-panes workspace-chat-output-panes"
      />
      <WorkspaceLedgerConfigurationDialog
        open={Boolean(ledgerConfiguration)}
        workspaceId={workspaceId}
        initialContractIds={ledgerConfiguration?.initialContractIds || []}
        onClose={() => setLedgerConfiguration(null)}
        onConfigured={handleLedgersConfigured}
      />
      <BlueprintGuideDialog
        open={Boolean(!isTaskSession && usageGuide && (guideOpen || new URLSearchParams(location.search).get("guide") === "1"))}
        guide={usageGuide}
        workspaceName={workspaceName || workspace?.name || "Workspace"}
        onClose={dismissBlueprintGuide}
      />
      <ConfirmDialog
        open={Boolean(autonomyGoalToDelete)}
        onClose={() => {
          if (deleteWorkspaceAutonomyGoal.isPending) return;
          deleteWorkspaceAutonomyGoal.reset();
          setAutonomyGoalToDelete(null);
        }}
        onConfirm={() => {
          if (autonomyGoalToDelete) {
            deleteWorkspaceAutonomyGoal.mutate(autonomyGoalToDelete);
          }
        }}
        title={t("component.workspace_chat.delete_goal")}
        message={t("component.workspace_chat.delete_goal_confirmation").replace(
          "{name}",
          autonomyGoalToDelete?.title || t("component.session_switcher.untitled"),
        )}
        confirmLabel={t("action.delete")}
        cancelLabel={t("action.cancel")}
        danger
        loading={deleteWorkspaceAutonomyGoal.isPending}
        closeOnConfirm={false}
        error={deleteWorkspaceAutonomyGoal.isError
          ? deleteWorkspaceAutonomyGoal.error.message
          : undefined}
        restoreFocusFallback={() => workspaceLifecycleTriggerRef.current?.focus()}
      />
    </div>
  );
}

/* ── Workspace event message row ── */

/** Exported for `scripts/workspace-chat-hitl-card.test.mjs`, which renders this
 *  row for real rather than grepping the source — a tool-call HITL card that
 *  stops rendering must fail a test, not ship. */
export function WsMessageRow({
  markerId,
  workspaceId,
  highlighted = false,
  attentionKeys,
  msg,
  subToAgent,
  currentUserName,
  currentUserAvatar,
  currentUserId,
  onResolve,
  onHitlAction,
  onHitlSettled,
  streaming,
  presentingAgentGreeting,
  actionResetToken,
  actionError,
  batchedCardIds,
  repliedCardIds,
  batchLead,
  onBatchDecision,
  onBatchReviewEach,
  onFeedback,
  messageFeedbackValue,
  onMessageFeedback,
  onArtifactOpen,
  suppressedTaskReferenceId,
  onResponseSurfaceSubmit,
  responseSurfaceSubmissionReceipts = [],
  onConfigureLedgers,
  onAnswerQuestion,
  continuation = false,
  continuationTime = false,
  joinClass = "",
  joinedBelow = false,
}: {
  /** Send an answer to a message's question as the person's reply. */
  onAnswerQuestion?: (answer: string) => void;
  markerId?: string;
  workspaceId: string;
  highlighted?: boolean;
  attentionKeys?: Record<string, string>;
  msg: WsMessage;
  subToAgent: Map<string, AgentInfo>;
  currentUserName: string;
  currentUserAvatar?: string | null;
  currentUserId?: string | null;
  onResolve: (
    msgId: string,
    choice: string,
    note?: string,
    payload?: Record<string, any>,
    files?: File[],
  ) => void;
  /** Answer a tool-call HITL card — a different path from `onResolve`; see
   *  `handleHitlAction`. */
  onHitlAction?: (hitlId: string, action: string, review?: unknown) => void;
  /** A parked run's approval was decided on its own endpoint; refresh. */
  onHitlSettled?: () => void;
  streaming?: boolean;
  presentingAgentGreeting?: boolean;
  actionResetToken?: number;
  /** Why the last answer to this card was not accepted. */
  actionError?: string;
  /** Cards answered together in a same-kind batch question; not shown alone. */
  batchedCardIds?: Set<string>;
  repliedCardIds?: Set<string>;
  /** The batch question this message asks, when it holds the first card of one. */
  batchLead?: BatchGroup;
  onBatchDecision?: (group: BatchGroup, decision: "approve" | "reject") => void;
  onBatchReviewEach?: (group: BatchGroup) => void;
  onFeedback: (
    msgId: string,
    feedbackKey: string,
    rating: "up" | "down",
  ) => void;
  messageFeedbackValue?: ChatMessageFeedbackRating | null;
  onMessageFeedback?: (
    messageId: string,
    conversationId: string,
    rating: ChatMessageFeedbackRating,
    contentPreview: string,
  ) => void | Promise<void>;
  onArtifactOpen: (artifact: OutputArtifact, sourceAnchor?: string) => void;
  suppressedTaskReferenceId?: string;
  onResponseSurfaceSubmit?: (
    submission: ResponseSurfaceSubmissionReceipt,
  ) => void | boolean | ResponseSurfaceSubmissionResult
    | Promise<void | boolean | ResponseSurfaceSubmissionResult>;
  responseSurfaceSubmissionReceipts?: ResponseSurfaceSubmissionReceipt[];
  onConfigureLedgers?: (overview: WorkspaceLedgerOverview) => void;
  /** Same speaker as the bubble just above: avatar and name are not repeated. */
  continuation?: boolean;
  /** A merged bubble after a pause keeps its own time. */
  continuationTime?: boolean;
  /** One reply drawn across rows (see timelineDecorations). */
  joinClass?: string;
  /** The reply continues in the row below, which carries its time. */
  joinedBelow?: boolean;
}) {
  const location = useLocation();
  const isSimple = useDisplayPreferences((s) => s.interfaceMode === "simple");
  const isExternalCustomer = isExternalCustomerMessage(msg);
  const isUser = msg.author_kind === "user" && !isExternalCustomer;
  const authorUserId = workspaceMessageAuthorUserId(msg);
  const isCurrentUser = isUser && isCurrentWorkspaceUserMessage(msg, currentUserId);
  const userSenderName = isCurrentUser
    ? t("component.workspace_chat.you")
    : authorUserId
      ? msg.author_user_name || msg.author_user_email || t("component.workspace_chat.unknown_participant")
      : t("component.workspace_chat.unknown_participant");
  const agent = msg.author_subscription_id
    ? subToAgent.get(msg.author_subscription_id)
    : null;
  const senderName = isUser
    ? userSenderName
    : isExternalCustomer
      ? externalCustomerName(msg)
    : agent?.name ||
      (msg.author_kind === "system" ? systemSenderName(msg) : MANOR_AGENT_NAME);
  const color = isExternalCustomer ? "#436b65" : agent ? agentColor(agent.name) : "#1d1d1f";
  const collapseBody = shouldCollapseWorkspaceMessage(msg, isUser);
  const taskId = messageRefId(msg, "task");
  const linkedTaskRefs = taskRefs(msg);
  const delegatedRuns = delegatedAgentRunsFromMeta(msg.meta);
  const visibleTools = parseToolCalls(msg.tool_calls) || [];
  const fileReferences = chatMessageReferencesFromAttachments(msg.attachments);
  const messageAttachments: NonNullable<ChatMessage["attachments"]> = [
    ...fileReferences.map((reference) => ({
      name: reference.name,
      document_id: reference.document_id,
      type: reference.kind,
      fileType: reference.fileType,
      mimeType: reference.mimeType,
      previewUrl: reference.previewUrl || reference.url,
      openUrl: reference.openUrl,
      fsPath: reference.fsPath,
    })),
    // Published websites stay site attachments so the reply shows their card.
    ...publishedSitesFromAttachments(msg.attachments).map((site) => ({
      name: site.name,
      type: "site",
      url: site.url,
      site_id: site.siteId,
      revision: site.revision,
    })),
  ];
  const localCodingNotice = !isUser ? maybeLocalCodingRunNoticeForTools(visibleTools) : null;
  const bodyContent = String(localCodingNotice || msg.body || "");
  const baseWorkspaceChatMessage: ChatMessage = {
    role: isUser ? "user" : "assistant",
    content: String(msg.body || ""),
    tool_calls: visibleTools,
    assistant_blocks: msg.assistant_blocks as ChatMessage["assistant_blocks"],
    attachments: messageAttachments,
    meta: msg.meta,
    stop_reason: String(msg.meta?.stop_reason || "") || undefined,
    stream_error: msg.meta?.stream_error === true || msg.meta?.stream_status === "error",
  };
  const retryableAssistant = !isUser && isWorkspaceChatFailedTurn(
    baseWorkspaceChatMessage,
    bodyContent,
  );
  const displayBodyContent = retryableAssistant
    ? workspaceChatFailureContent(baseWorkspaceChatMessage, bodyContent)
    : bodyContent;
  const hasAssistantBlocks =
    !isUser &&
    !retryableAssistant &&
    ((Array.isArray(msg.assistant_blocks) && msg.assistant_blocks.length > 0)
      || (msg.message_kind === "text" && Boolean(displayBodyContent) && visibleTools.length === 0));
  const workspaceChatMessage: ChatMessage = {
    ...baseWorkspaceChatMessage,
    assistant_blocks: hasAssistantBlocks
      ? msg.assistant_blocks as ChatMessage["assistant_blocks"]
      : undefined,
  };
  const messageReturnTo = `${location.pathname}${location.search}#workspace-chat-message-${msg.id}`;
  const renderedBodyDisplay = parseUserMessageDisplay(
    { ...workspaceChatMessage, content: displayBodyContent },
    { streaming: Boolean(streaming) },
  );
  const renderedBodyContent = renderedBodyDisplay.cleanContent;
  const messageDisplay = localCodingNotice
    ? parseUserMessageDisplay(workspaceChatMessage, {
        renderedContent: renderedBodyContent,
        streaming: Boolean(streaming),
      })
    : renderedBodyDisplay;
  const visibleFileReferences = messageDisplay.references;
  const messageArtifacts = !isUser
    ? filterMessageArtifactsAlreadyRepresented(
        workspaceChatMessage,
        workspaceFileArtifacts(workspaceChatMessage, Boolean(streaming)),
        true,
        {
          renderedContent: renderedBodyContent,
          streaming: Boolean(streaming),
        },
      )
    : [];
  const messageFeedbackTarget = messageFeedbackTargetKind(msg);
  const isCompletionReceipt = !isUser && isCompletionFeedbackMessage(msg);
  const completionFeedbackKey = completionFeedbackSubjectKey(msg);
  const visibleTaskRefs = linkedTaskRefs
    .map((ref, index) => ({ ref, index }))
    .filter(({ ref }) => ref.id !== suppressedTaskReferenceId);
  const showCompletionTaskLink = Boolean(
    isCompletionReceipt && taskId && taskId !== suppressedTaskReferenceId,
  );
  const actionCopyText = isUser || isExternalCustomer
    ? String(bodyContent || "")
    : retryableAssistant
      ? renderedBodyContent
    : formatUserFacingStructuredText(
        chatMessageActionText(
          {
            role: "assistant",
            content: msg.body,
            assistant_blocks: msg.assistant_blocks,
          },
          bodyContent,
          Boolean(streaming),
        ),
      );
  const canRateMessage = Boolean(
    !isUser &&
      !isExternalCustomer &&
      msg.author_kind === "agent" &&
      messageFeedbackTarget === ChatFeedbackTargetKind.RESPONSE &&
      onMessageFeedback,
  );
  const canRateCompletion = Boolean(
    isCompletionReceipt && completionFeedbackKey,
  );
  const showMessageActions = Boolean(
    actionCopyText.trim() || canRateMessage || canRateCompletion,
  );
  const feedback = messageFeedbackValue || null;
  const canRetryFailedProposalApproval = Boolean(
    msg.resolved_at &&
      msg.pending_action?.kind === PendingActionKind.APPROVE_PROPOSALS &&
      ["approve", "approve_all"].includes(
        String(msg.resolution?.choice || "").toLowerCase(),
      ) &&
      linkedTaskRefs.some((ref) => ref.status === "proposed"),
  );
  const displayPendingAction = workflowStarterAction(msg);
  const cardReplyIdentity = useMemo(() => ({
    messageId: msg.id,
    title: displayPendingAction?.kind === PendingActionKind.WORKSPACE_OPERATION_REVIEW
      ? t("component.chat_action_card.workspace_changes_title")
      : String(displayPendingAction?.title || "").trim() || undefined,
  }), [msg.id, displayPendingAction]);
  const pendingAttentionKey = attentionKeys?.[String(msg.pending_action?.approval_request_id || msg.pending_action?.approval_token || msg.id)];
  const inputQuestion = displayPendingAction?.kind === PendingActionKind.HUMAN_INPUT
    ? String(displayPendingAction.payload?.question || displayPendingAction.prompt || "").trim()
    : "";
  // The body is the text-only rendering (notifications, email) of the card:
  // a lead line naming the asker, the question, its options, who should answer
  // and by when. The card shows the question, open or answered, so in chat the
  // card is the message. Decided by the structured card, never by matching the
  // body's wording, which every sender writes differently.
  const redundantInputBody = Boolean(inputQuestion);
  // An answered Workflow wait restates its prompt in the bubble; the body says
  // the same words, so it is not shown twice. An answered review is named by its
  // card, and its prompt only said how to decide, so that goes too.
  const answeredWorkflowPrompt = msg.resolved_at
    && WORKFLOW_WAIT_ACTION_KINDS.has(String(displayPendingAction?.kind || ""))
    && (displayPendingAction?.review != null
      || !["title", "review_title", "action_summary", "context_summary", "description"]
        .some((key) => String(displayPendingAction?.[key] || "").trim()))
    ? String(displayPendingAction?.prompt || "").trim()
    : "";
  const redundantWorkflowPromptBody = Boolean(
    answeredWorkflowPrompt
    && renderedBodyContent.trim().replace(/\s+/g, " ") === answeredWorkflowPrompt.replace(/\s+/g, " "),
  );
  // The bubble already says the action's prompt; its card does not repeat it.
  const actionPrompt = String(displayPendingAction?.prompt || "").trim().replace(/\s+/g, " ");
  const actionPromptShown = Boolean(
    actionPrompt && !redundantWorkflowPromptBody
    && renderedBodyContent.trim().replace(/\s+/g, " ") === actionPrompt,
  );
  const structuredProposalPayload = structuredProposal(msg);
  const resolvedByName =
    msg.resolved_by_user_id && msg.resolved_by_user_id !== currentUserId
      ? msg.resolved_by_user_name || msg.resolved_by_user_email || undefined
      : undefined;
  const inlineProposalDecision = Boolean(
    !canRetryFailedProposalApproval &&
      msg.message_kind === "proposal" &&
      msg.resolved_at &&
      proposalApprovedRowIds(msg.resolution, []) !== null,
  );
  const proposalActionRowIds = displayPendingAction?.kind === PendingActionKind.APPROVE_PROPOSALS
    ? [
        ...(Array.isArray(displayPendingAction.task_ids)
          ? displayPendingAction.task_ids.map((id: unknown) => String(id || ""))
          : []),
        ...(Array.isArray(displayPendingAction.items)
          ? displayPendingAction.items.map((item: any) => String(item?.item_id || ""))
          : []),
      ].filter(Boolean)
    : [];
  const proposalActionRowKey = proposalActionRowIds.join("|");
  const [proposalSelectedRowIds, setProposalSelectedRowIds] = useState<Set<string>>(
    () => new Set(proposalActionRowIds),
  );
  const [proposalSelectionLocked, setProposalSelectionLocked] = useState(false);
  useEffect(() => {
    setProposalSelectedRowIds(new Set(proposalActionRowIds));
    setProposalSelectionLocked(false);
  }, [msg.id, proposalActionRowKey, actionResetToken]);
  const proposalRowsRenderedInline = Boolean(
    !hasAssistantBlocks &&
      renderedBodyContent &&
      msg.message_kind === "proposal" &&
      !isUser &&
      structuredProposalPayload &&
      displayPendingAction?.kind === PendingActionKind.APPROVE_PROPOSALS &&
      !msg.resolved_at,
  );
  const toggleProposalRow = (rowId: string) => {
    if (proposalSelectionLocked) return;
    setProposalSelectedRowIds((previous) => {
      const next = new Set(previous);
      if (next.has(rowId)) next.delete(rowId); else next.add(rowId);
      return next;
    });
  };
  // Every entry needs an id: it is what the resolve reply is keyed on, so a
  // card without one would render buttons that can never resolve anything.
  //
  // A workspace-operation review is persisted twice on one message: in
  // `meta.hitl_requests` (the channel the personal-chat surfaces read) and as
  // the durable `pending_action` row this surface's own resolve endpoint keys
  // off. Both describe the same reviewed version, so drop the hitl copy here and let the
  // `pending_action` card below (diff, validation, blocked Approve) be the one
  // card — otherwise the operator sees two Approve/Reject pairs for one
  // decision, one of which is happy to approve a draft that fails validation.
  const pendingReviewToken =
    msg.pending_action?.kind === PendingActionKind.WORKSPACE_OPERATION_REVIEW
      ? String(msg.pending_action.approval_token || msg.pending_action.draft_id || "")
      : "";
  // A Workflow wait is likewise written twice; its `pending_action` is the
  // one bubble with options.
  const workflowWait = WORKFLOW_WAIT_ACTION_KINDS.has(String(msg.pending_action?.kind || ""));
  const hitlCards = (
    Array.isArray(msg.hitl_requests) ? msg.hitl_requests : []
  ).filter(
    (hitl) =>
      hitl &&
      typeof hitl === "object" &&
      hitl.id &&
      !workflowWait &&
      !(pendingReviewToken && String(hitl.id) === pendingReviewToken) &&
      !batchedCardIds?.has(String(hitl.id)),
  );
  // A Workflow review is answered on its message; its metadata copy is not updated.
  const hitlResolved = (hitl: { resolved?: unknown; action?: unknown }) => Boolean(hitl.resolved)
    || (hitl.action === "workflow.review" && Boolean(msg.resolved_at));
  // A review kept in the run's history is read from there into the bubble.
  const showsWorkflowReviewCard = !msg.resolved_at
    && msg.pending_action?.kind === PendingActionKind.WORKFLOW_APPROVAL
    && msg.pending_action.review == null
    && msg.pending_action.review_location === "workflow_history";
  const showFallbackProcess = !retryableAssistant && !hasAssistantBlocks && visibleTools.length > 0;
  // Bubble layer 1: speaker · time. Your own bubbles need neither; a
  // continuation of the same speaker does not repeat them.
  const showBubbleHeader = !isCurrentUser && !continuation;

  return (
    <div
      id={`workspace-chat-message-${msg.id}`}
      data-chat-scroll-marker-id={markerId || msg.id}
      tabIndex={-1}
      className={`chat-message-row chat-message-shell ${isCurrentUser ? "chat-message-row--user" : ""} ${continuation ? "chat-message-row--continuation" : ""} ${joinClass} ${highlighted ? "workspace-chat-message--highlighted" : ""}`}
    >
      {continuation ? (
        <span className="chat-avatar-spacer" aria-hidden="true" />
      ) : isUser ? (
        <UserAvatar
          name={isCurrentUser ? currentUserName : userSenderName}
          avatarUrl={isCurrentUser ? currentUserAvatar : msg.author_user_avatar_url}
          type="user"
          size={32}
        />
      ) : isExternalCustomer ? (
        <UserAvatar
          name={senderName}
          type="user"
          size={32}
        />
      ) : msg.author_kind === "system" && isGovernanceApprovalMessage(msg) ? (
        <UserAvatar type="governance" name={senderName} size={32} />
      ) : agent ? (
        <UserAvatar
          name={agent.name}
          avatarUrl={agent.avatar_url}
          type="agent"
          seed={agentAvatarSeed(agent)}
          size={32}
        />
      ) : (
        <ManorAvatar size={32} />
      )}

      <div
        className={`chat-message-col ${isCurrentUser ? "chat-message-col--user" : ""}`}
      >
        <div
          className={`chat-bubble ${isCurrentUser ? "chat-bubble--user" : "chat-bubble--bot"}`}
          aria-busy={presentingAgentGreeting || undefined}
        >
          {(showBubbleHeader || (!isCurrentUser && continuationTime)) && (
            <div className="chat-bubble-header">
              {showBubbleHeader && (
                <span
                  className={`chat-sender-name ${isUser ? "chat-sender-name--user" : "chat-sender-name--agent"}`}
                  style={color ? ({ "--chat-agent-name-color": color } as CSSProperties) : undefined}
                >
                  {senderName}
                </span>
              )}
              <ChatTimestamp timestamp={msg.created_at} className="chat-timestamp chat-bubble-time" />
            </div>
          )}
          {/* The work behind the reply opens the bubble, live or finished. */}
          {hasAssistantBlocks && (
            <AssistantMessageBlocks
              blocks={msg.assistant_blocks}
              content={renderedBodyContent}
              keyPrefix={`ws-${msg.id}`}
              streaming={Boolean(streaming)}
              hideProcess={isSimple}
              minimal
              part="process"
              subAgentRuns={delegatedRuns}
              sourceMessageId={msg.id}
              pendingActionKind={assistantPendingActionKindForMessage(msg)}
              hitlRequests={msg.hitl_requests}
            />
          )}
          {showFallbackProcess && (
            <ToolCallList
              tools={visibleTools}
              hideDetails={isSimple}
              keyPrefix={`ws-${msg.id}`}
              subAgentRuns={delegatedRuns}
              streaming={Boolean(streaming)}
              stepsSummary
            />
          )}
          <PreviewsStartFolded.Provider value={!isUser && workspaceResultStartsFolded(msg)}>
          {hasAssistantBlocks && (
            <AssistantMessageBlocks
              blocks={msg.assistant_blocks}
              content={renderedBodyContent}
              keyPrefix={`ws-${msg.id}`}
              streaming={Boolean(streaming)}
              hideProcess={isSimple}
              minimal
              part="content"
              collapseLongFinal={collapseBody}
              subAgentRuns={delegatedRuns}
              onResponseSurfaceSubmit={onResponseSurfaceSubmit}
              sourceMessageId={msg.id}
              pendingActionKind={assistantPendingActionKindForMessage(msg)}
              hitlRequests={msg.hitl_requests}
              responseSurfaceSubmissionReceipts={responseSurfaceSubmissionReceipts}
              onConfigureWorkspaceLedgers={onConfigureLedgers}
            />
          )}

          {!hasAssistantBlocks &&
            msg.message_kind !== "workflow_activity" &&
            renderedBodyContent &&
            !redundantInputBody &&
            !redundantWorkflowPromptBody &&
            !showsWorkflowReviewCard &&
            // An open approval renders a clean action card below; suppress the
            // raw governance body so internal keys/payloads never leak. Proposal
            // approvals are the exception: ProposalMessageContent reads their
            // typed payload and gives the operator the rationale before approval.
            // The input card owns its question; keep distinct body context.
            !(
              msg.pending_action?.kind &&
              msg.pending_action.kind !== PendingActionKind.HUMAN_INPUT &&
              !(
                msg.message_kind === "proposal" &&
                msg.pending_action.kind === PendingActionKind.APPROVE_PROPOSALS
              ) &&
              !msg.resolved_at
            ) && (
            msg.message_kind === "proposal" && !isUser ? (
              <div data-workspace-attention-key={pendingAttentionKey}>
                <ProposalMessageContent
                  content={formatUserFacingStructuredText(renderedBodyContent)}
                  structured={structuredProposalPayload}
                  action={displayPendingAction}
                  resolution={msg.resolution}
                  resolvedByName={resolvedByName}
                  // A card decided as whole combinations has no per-row picks.
                  selectedRowIds={proposalRowsRenderedInline && !displayPendingAction?.option_details ? proposalSelectedRowIds : undefined}
                  onToggleRow={proposalRowsRenderedInline && !displayPendingAction?.option_details ? toggleProposalRow : undefined}
                  selectionDisabled={proposalSelectionLocked}
                />
              </div>
            ) : (
              <>
              {isUser && typeof msg.meta?.reply_to_message_id === "string" && (
                <button
                  type="button"
                  className="chat-card-reply-quote"
                  onClick={() => document
                    .querySelector(`[data-card-message-id="${msg.meta?.reply_to_message_id}"]`)
                    ?.scrollIntoView({ behavior: "smooth", block: "center" })}
                >
                  <IconReply size={13} aria-hidden="true" />
                  {t("component.workspace_chat.reply_to_card_quote")}
                </button>
              )}
              <ExpandableWorkspaceMarkdown
                content={isUser ? renderedBodyContent : formatUserFacingStructuredText(renderedBodyContent)}
                isUser={isCurrentUser}
                collapsible={collapseBody}
                streaming={presentingAgentGreeting}
              />
              </>
            )
          )}

          {/* A question answered by replying ("which workflow?"): its options
              send the answer as the person's message, the best match first. */}
          {!isUser && msg.meta?.question?.answer_as === "message" && onAnswerQuestion && (
            <MessageQuestionOptions question={msg.meta.question} onAnswer={onAnswerQuestion} disabled={Boolean(streaming)} />
          )}

          {presentingAgentGreeting && (
            <span className="chat-streaming-cursor" aria-hidden="true" />
          )}

          {/* The result is this bubble's text and files; one quiet link opens its run. */}
          <AssistantReplyResults
            references={visibleFileReferences}
            sites={messageDisplay.sites}
            align={isCurrentUser ? "right" : "left"}
            returnTo={messageReturnTo}
            toolCalls={isUser ? undefined : visibleTools}
            workflowResult={isUser ? undefined : msg.meta?.workflow_result}
            simulationArtifacts={!isUser && Array.isArray(msg.meta?.simulation_artifacts) ? msg.meta.simulation_artifacts : undefined}
          />
          </PreviewsStartFolded.Provider>

          {!isUser && (
            <ArtifactSummaryCards
              artifacts={messageArtifacts}
              onOpen={(artifact) =>
                onArtifactOpen(artifact, `workspace-chat-message-${msg.id}`)
              }
            />
          )}


          {/* Tool-call HITL cards, decided in this bubble like every other
              actionable card here (`pending_action`, just below). An open
              approval uses the decision card every chat surface shares. */}
          {batchLead && onBatchDecision && onBatchReviewEach && (
            <PendingBatchQuestion
              group={batchLead}
              disabled={Boolean(streaming)}
              onDecideAll={(decision) => onBatchDecision(batchLead, decision)}
              onReviewEach={() => onBatchReviewEach(batchLead)}
            />
          )}
          {hitlCards.length > 0 && (
            <div className="chat-hitl-cards">
              {hitlCards.map((hitl) => {
                const decideHitl = (choice: string, review?: unknown) =>
                  hitl.runtime_run_id
                    ? decideRuntimeApproval(
                        String(hitl.runtime_run_id),
                        String(hitl.id),
                        parkedApprovalDecision(choice),
                      ).finally(() => onHitlSettled?.())
                    : onHitlAction?.(String(hitl.id), choice, review);
                // An open approval is decided with the card every chat
                // surface uses; a typed card keeps its own words.
                const opensDecisionCard = hitl.type === "approval"
                  && !hitlResolved(hitl) && !structuredApprovalCopy(hitl.payload);
                return opensDecisionCard ? (
                <div
                  key={String(hitl.id)}
                  data-workspace-attention-key={attentionKeys?.[String(hitl.id)]}
                  className="chat-hitl-card chat-hitl-card--approval"
                >
                  <ApprovalDecisionCard
                    hitl={hitl as ApprovalHITLRequest}
                    disabled={Boolean(streaming)}
                    onResolve={(_id, choice, review) => decideHitl(choice, review)}
                  />
                </div>
                ) : (
                <div
                  key={String(hitl.id)}
                  data-workspace-attention-key={attentionKeys?.[String(hitl.id)]}
                  className={`chat-hitl-card ${hitl.type === "approval" ? "chat-hitl-card--approval" : ""}`}
                >
                  {hitl.type === "approval" && isTikTokPublishApproval(hitl) && hitl.review ? (
                    <TikTokPostSummary review={hitl.review} argsPreview={hitl.args_preview} />
                  ) : hitl.type === "approval" ? (
                    <ApprovalSummary
                      prompt={hitl.prompt}
                      action={hitl.action}
                      tool={hitl.tool}
                      hasWorkspace={Boolean(
                        hitl.workspace?.id || hitl.workspace?.name,
                      )}
                      paths={hitl.paths}
                      content={hitl.content}
                      argsPreview={hitl.args_preview}
                      operation={hitl.operation}
                      hitlType={hitl.hitl_type}
                      payload={hitl.payload}
                      review={hitl.review}
                    />
                  ) : (
                    <p className="chat-hitl-prompt">{hitl.prompt}</p>
                  )}
                  {/* A TikTok post is approved only with its review form;
                      a bare Approve stays pending and posts nothing. */}
                  {!hitlResolved(hitl) && !hitl.runtime_run_id && isTikTokPublishApproval(hitl) ? (
                    <RecommendedOptions
                      question={{ recommendation: hitl.recommendation }}
                      options={["approve", "reject"]}
                      labelFor={(option) => t(option === "reject"
                        ? "component.approval_action_bar.reject"
                        : "component.approval_action_bar.review_and_approve")}
                      disabled={Boolean(streaming)}
                      onChoose={(option) => option === "reject"
                        ? onHitlAction?.(String(hitl.id), "reject")
                        : openTikTokPublishReview(String(hitl.id), {
                          disabled: Boolean(streaming),
                          onApprove: (review) => onHitlAction?.(String(hitl.id), "approve", review),
                          onReject: () => onHitlAction?.(String(hitl.id), "reject"),
                        })}
                    />
                  ) : <ChatActionCard
                    workspaceId={workspaceId}
                    action={{
                      kind:
                        hitl.type === "approval" ? "approve" : "human_input",
                      options: hitl.options || ["approve", "reject"],
                      // The question's recommended answer and the words of
                      // its options ("Always …"); "Always" needs the request.
                      recommendation: hitl.recommendation,
                      option_details: hitl.option_details,
                      allow_other: hitl.allow_other,
                      ...((hitl.options || []).includes(ALWAYS_ALLOW_CHOICE)
                        ? { approval_request_id: String(hitl.id) }
                        : {}),
                    }}
                    resolved={hitlResolved(hitl)}
                    resolution={
                      hitl.resolved
                        ? { choice: hitl.resolution || "approved" }
                        : hitlResolved(hitl) ? msg.resolution ?? null : null
                    }
                    currentUserName={currentUserName}
                    disabled={Boolean(streaming) || hitlResolved(hitl)}
                    onResolve={(choice) => decideHitl(choice)}
                  />}
                </div>
                );
              })}
            </div>
          )}

          {/* Persisted actions use their own endpoint; only their own
              submission locks them. A paused workspace stops the autonomous
              loop, not the operator: cards stay answerable while paused. */}
          {!inlineProposalDecision && !batchedCardIds?.has(msg.id) &&
            ((msg.pending_action && msg.pending_action.kind) ||
              (msg.resolved_at && msg.resolution)) && (
              <div data-workspace-attention-key={pendingAttentionKey} data-card-message-id={msg.id}>
                <CardReplyContext.Provider value={cardReplyIdentity}>
                {showsWorkflowReviewCard ? (
                  // The deliverables and a change request that keeps its note.
                  <WorkflowReviewChatCard
                    workspaceId={workspaceId}
                    action={msg.pending_action as WorkflowRunAction}
                    currentUserName={currentUserName}
                    promptShown={actionPromptShown}
                    disabled={Boolean(streaming)}
                    onResolve={(choice, note, payload) => onResolve(msg.id, choice, note, payload)}
                  />
                ) : <ChatActionCard
                  workspaceId={workspaceId}
                  action={displayPendingAction || { kind: "unknown" }}
                  promptShown={actionPromptShown}
                  hasTaskReference={Boolean(
                    displayPendingAction?.task_id && visibleTaskRefs.slice(0, 5).some(
                      ({ ref }) => ref.id === String(displayPendingAction.task_id).trim(),
                    )
                  )}
                  resolved={!!msg.resolved_at && !canRetryFailedProposalApproval}
                  resolution={
                    canRetryFailedProposalApproval ? null : msg.resolution
                  }
                  resolvedByName={resolvedByName}
                  currentUserName={currentUserName}
                  resetToken={actionResetToken}
                  error={actionError}
                  proposalSelectedRowIds={
                    proposalRowsRenderedInline ? proposalSelectedRowIds : undefined
                  }
                  onProposalSelectedRowIdsChange={
                    proposalRowsRenderedInline ? setProposalSelectedRowIds : undefined
                  }
                  proposalRowsRenderedElsewhere={proposalRowsRenderedInline}
                  onResolve={(choice, note, payload, files) => {
                    if (proposalRowsRenderedInline) setProposalSelectionLocked(true);
                    onResolve(msg.id, choice, note, payload, files)
                  }}
                />}
                </CardReplyContext.Provider>
                {!msg.resolved_at && repliedCardIds?.has(msg.id) && (
                  <p className="chat-card-replied">{t("component.workspace_chat.card_replied")}</p>
                )}
              </div>
            )}

          {showCompletionTaskLink && (
            <div className="task-completion-actions">
              <Link
                className="task-completion-link"
                to={`/tasks/${taskId || ""}`}
              >
                {t("component.workspace_chat.view_task")}
              </Link>
            </div>
          )}

          {!showCompletionTaskLink && visibleTaskRefs.length > 0 && (
            <div
              className={`task-reference-actions ${isCurrentUser ? "task-reference-actions--user" : ""}`}
              aria-label={t("component.workspace_chat.related_tasks")}
            >
              <span className="task-reference-label">
                {t("component.workspace_chat.related_tasks")}
              </span>
              <div className="task-reference-links">
                {visibleTaskRefs.slice(0, 5).map(({ ref, index }) => (
                  <Link
                    key={`${ref.id}-${index}`}
                    className="task-reference-link"
                    to={`/tasks/${ref.id}`}
                    title={`${taskRefLabel(msg, index)}${taskRefMeta(ref) ? ` · ${taskRefMeta(ref)}` : ""}`}
                    aria-label={`${t("component.workspace_chat.view_task")}: ${taskRefLabel(msg, index)}`}
                  >
                    <span className="task-reference-link-title">{taskRefLabel(msg, index)}</span>
                    {taskRefMeta(ref) && (
                      <span className="task-reference-link-meta">{taskRefMeta(ref)}</span>
                    )}
                  </Link>
                ))}
              </div>
            </div>
          )}
        </div>
        {!joinedBelow && (isCurrentUser || showMessageActions) && (
        <div
          className={`chat-message-meta-row ${
            isCurrentUser ? "chat-message-meta-row--user" : ""
          } ${showMessageActions ? "chat-message-meta-row--actions" : ""}`}
        >
          {isCurrentUser ? <ChatTimestamp timestamp={msg.created_at} /> : <span aria-hidden="true" />}
          {showMessageActions && (
            <span className="chat-message-meta-actions">
              <ChatMessageActions
                align="right"
                copyText={actionCopyText}
                speechText={!isUser && !isExternalCustomer ? actionCopyText : undefined}
                voiceScope={{ conversationId: msg.conversation_id }}
                copyLabel={t(
                  isUser || isExternalCustomer
                    ? "component.chat_message_actions.copy_request"
                    : "component.chat_message_actions.copy_response",
                )}
                feedbackValue={feedback}
                disabled={Boolean(streaming)}
                onFeedback={
                  canRateCompletion && completionFeedbackKey
                    ? (rating) =>
                        onFeedback(msg.id, completionFeedbackKey, rating)
                    : canRateMessage
                    ? (rating) =>
                        void onMessageFeedback?.(
                          msg.id,
                          msg.conversation_id,
                          rating,
                          actionCopyText,
                        )
                    : undefined
                }
              />
            </span>
          )}
        </div>
        )}
      </div>
    </div>
  );
}

function activityRunTitle(msgs: WsMessage[]): string {
  for (const m of msgs) {
    const title = m.meta?.task_title;
    if (typeof title === "string" && title.trim()) return title.trim();
  }
  for (const m of msgs) {
    const match = (m.body || "").match(/for task:\s*\*?(.+?)\*?\s*$/im);
    if (match) return match[1].trim();
  }
  for (const m of msgs) {
    const ref = (m.refs || []).find(
      (r) => r.type === "task" && (r.title || r.name),
    );
    if (ref) return (ref.title || ref.name || "").trim();
  }
  return t("component.workspace_chat.activity_default_title");
}

function activityRunTaskId(msgs: WsMessage[]): string | null {
  for (const m of msgs) {
    const id = messageRefId(m, "task");
    if (id) return id;
  }
  return null;
}

function AgentMiniAvatar({
  agent,
  size,
}: {
  agent: AgentInfo | null;
  size: number;
}) {
  return agent ? (
    <UserAvatar
      name={agent.name}
      avatarUrl={agent.avatar_url}
      type="agent"
      seed={agentAvatarSeed(agent)}
      size={size}
    />
  ) : (
    <ManorAvatar size={size} />
  );
}

// Collapses all step/plan status messages of one plan into a single event
// row, linking to the task, so a burst of step receipts and retries reads as
// one background activity rather than a wall of bubbles. The row updates in
// place as later steps arrive.
function WsActivityRun({
  markerId,
  msgs,
}: {
  markerId?: string;
  msgs: WsMessage[];
}) {
  const stepMsgs = msgs.filter((m) => m.message_kind === "step_event");
  const failed = stepMsgs.filter((m) => /failed|✗/i.test(m.body || "")).length;
  // New receipts carry the count independently of their display language.
  // Keep the English text fallback for historical messages.
  let total = stepMsgs.length;
  for (const m of msgs) {
    const stepCount = m.meta?.step_count;
    if (typeof stepCount === "number" && Number.isInteger(stepCount) && stepCount >= 0) {
      total = Math.max(total, stepCount);
      continue;
    }
    const declared = (m.body || "").match(/—\s*(\d+)\s*step/i);
    if (declared) total = Math.max(total, parseInt(declared[1], 10));
  }
  const title = activityRunTitle(msgs);
  const last = msgs[msgs.length - 1];
  const taskId = activityRunTaskId(msgs);
  const summary = (
    <>
      <span className="ws-activity-run-title">{title}</span>
      <span className="ws-activity-run-meta">
        {" · "}
        {t(
          total === 1
            ? "component.workspace_chat.activity_steps_one"
            : "component.workspace_chat.activity_steps",
          { count: total },
        )}
        {failed > 0 &&
          ` · ${t("component.workspace_chat.activity_failed", { count: failed })}`}
      </span>
    </>
  );
  return (
    <div
      className="ws-activity-line-row"
      data-chat-scroll-marker-id={markerId || last?.id || title}
    >
      <span className="ws-activity-line ws-activity-run-bar" data-tone={failed > 0 ? "attention" : "neutral"}>
        <EventRowGlyph tone={failed > 0 ? "attention" : "neutral"} />
        {taskId ? (
          <Link
            to={`/tasks/${taskId}`}
            className="ws-activity-line-text ws-activity-run-main--link"
            title={title}
          >
            {summary}
          </Link>
        ) : (
          <span className="ws-activity-line-text" title={title}>{summary}</span>
        )}
        <span className="ws-activity-line-time mono">
          {formatChatTime(last.created_at)}
        </span>
      </span>
    </div>
  );
}

const WORKFLOW_RUN_ROW_TONE: Record<WorkflowRunRow["state"], EventTone> = {
  running: "running",
  waiting: "attention",
  paused: "attention",
  completed: "done",
  failed: "attention",
  cancelled: "neutral",
};

/** "Weekly report · step 3/6", "Weekly report · Completed · recovered after 1 retry". */
function workflowRunRowText(row: WorkflowRunRow): string {
  const title = formatUserFacingText(row.title || t("component.workspace_chat.workflow"));
  if (row.state === "running" && row.totalSteps > 0) {
    return t("component.workspace_chat.workflow_step_progress", {
      title,
      current: row.currentStep,
      total: row.totalSteps,
    });
  }
  const label = row.state === "waiting"
    ? t("component.workspace_chat.workflow_waiting_on_you")
    : t(`component.workflow_run.status.${row.state}`);
  const recovered = row.state === "completed" && row.retries > 0
    ? ` · ${t(`component.workspace_chat.workflow_recovered_after_retries_${row.retries === 1 ? "one" : "other"}`, { count: row.retries })}`
    : "";
  return `${title} · ${label}${recovered}`;
}

/** One Workflow run: an event row, updated in place. What it needs from
 *  someone is a bubble with options on the wait's own message; the run page
 *  ("View") holds pause, stop, retry and the full step history. A finished
 *  result its Flow can revise offers "Request changes", which opens the run in
 *  its App entry, where its revise box is. */
function WsWorkflowRunLine({
  markerId,
  anchorId,
  anchorOwnsBubble,
  row,
  workspaceId,
  appEntryKey,
  onRequestChanges,
}: {
  markerId: string;
  anchorId: string;
  anchorOwnsBubble: boolean;
  row: WorkflowRunRow;
  workspaceId: string;
  /** The App entry this run opens in, when the App has one. */
  appEntryKey?: string | null;
  onRequestChanges?: (actionKey: string, runId: string) => void;
}) {
  const location = useLocation();
  const flows = usePreviewFeatureAccess("flows");
  const text = workflowRunRowText(row);
  const tone = WORKFLOW_RUN_ROW_TONE[row.state];
  const href = flows.enabled && row.state !== "completed"
    ? workflowRunPath(row.workflowId, row.runId, workspaceId)
    : "";
  // Only a finished run that opens in an App entry reads its summary, which
  // says whether its Flow revises results and whether this viewer may.
  const entryKey = row.state === "completed" && onRequestChanges ? appEntryKey || "" : "";
  const runSummary = useQuery({
    queryKey: ["workspace-app-run", row.runId],
    queryFn: ({ signal }) => api.workflows.getRun(
      row.runId, false, AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
    ) as Promise<WorkflowRunRowRevisableRun>,
    enabled: Boolean(entryKey),
    staleTime: 60_000,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const revisable = Boolean(entryKey) && workflowRunRowRevisable(row, runSummary.data);
  const returnTo = `${location.pathname}${location.search}#workspace-chat-message-${anchorId}`;
  return (
    <div
      // The anchor's own bubble, when it asks something, keeps the message id.
      id={anchorOwnsBubble ? undefined : `workspace-chat-message-${anchorId}`}
      className="ws-activity-line-row ws-workflow-run-row"
      data-chat-scroll-marker-id={markerId}
      data-run-state={row.state}
    >
      <span className="ws-activity-line" data-tone={tone}>
        <EventRowGlyph tone={tone} />
        <span className="ws-activity-line-text" title={text}>{text}</span>
        {href && (
          <Link
            className="ws-activity-line-link"
            to={href}
            state={{ returnTo, chatReturnTo: returnTo }}
            onClick={() => preserveReturnToInHistory(returnTo)}
          >
            {t("component.workspace_chat.workflow_view_run")}
          </Link>
        )}
        {revisable && (
          <button
            type="button"
            className="ws-activity-line-link"
            onClick={() => onRequestChanges?.(entryKey, row.runId)}
          >
            {t("component.workspace_chat.workflow_request_changes")}
          </button>
        )}
        <span className="ws-activity-line-time mono">
          {formatChatTime(row.updatedAt)}
        </span>
      </span>
    </div>
  );
}

function WsActivityLine({
  markerId,
  msg,
  strategistActivity,
  announceFailure = false,
  processing = false,
  stream = false,
  onStreamComplete,
}: {
  markerId?: string;
  msg: WsMessage;
  strategistActivity?: Record<string, any> | null;
  announceFailure?: boolean;
  processing?: boolean;
  stream?: boolean;
  onStreamComplete?: (messageId: string) => void;
}) {
  const text = activityLineText(msg);
  const strategistState = typeof strategistActivity?.state === "string"
    ? strategistActivity.state
    : undefined;
  const displayText = strategistState === "failed" && !/failed|✗/i.test(text)
    ? `${text} — failed`
    : text;
  const textCharacters = useMemo(() => Array.from(displayText), [displayText]);
  const [visibleCharacters, setVisibleCharacters] = useState(() =>
    stream ? 0 : textCharacters.length,
  );
  const streamCompleteNotifiedRef = useRef(!stream);
  const previousStreamRef = useRef(stream);
  const previousStrategistStateRef = useRef(strategistState);
  const [failureShouldAnnounce, setFailureShouldAnnounce] = useState(
    () => announceFailure && strategistState === "failed",
  );
  const isStrategistActivity = msg.message_kind === "strategist_activity";
  const strategistStage = typeof strategistActivity?.stage === "string"
    ? strategistActivity.stage
    : "";
  const workspaceLifecycleActivity = msg.meta?.workspace_lifecycle === true;
  const lifecyclePhase = typeof msg.meta?.workspace_lifecycle_phase === "string"
    ? msg.meta.workspace_lifecycle_phase
    : undefined;
  const failed =
    lifecyclePhase === "failed" ||
    strategistState === "failed" ||
    (msg.message_kind === "workflow_activity"
      ? workflowActivityEventTone(msg) === "attention"
      : /failed|✗/i.test(msg.body || ""));
  const lifecycleAction: WorkspaceLifecycleAction = msg.meta?.workspace_lifecycle_action === "pause"
    ? "pause"
    : "start";
  // A Workspace server's release outcome: live is done; waiting for an account or not live needs a look.
  const serverOutcome = msg.meta?.workspace_server_outcome as { released?: number; hosted?: boolean } | undefined;
  const rawServerUrl = msg.meta?.workspace_server_url;
  // Only an http(s) address Manor posted becomes a link.
  const serverUrl = typeof rawServerUrl === "string" && /^https?:\/\//.test(rawServerUrl) ? rawServerUrl : null;
  const tone: EventTone = serverOutcome
    ? (serverOutcome.released || serverOutcome.hosted ? "done" : "attention")
    : failed || msg.message_kind === "goal_alert"
    ? "attention"
    : msg.message_kind === "workflow_activity"
      ? workflowActivityEventTone(msg)
      // A Strategist row spins only while its review is still being followed;
      // one whose worker is gone settles instead of spinning forever.
      : (isStrategistActivity && processing)
        || lifecyclePhase === "starting"
        || lifecyclePhase === "pausing"
        ? "running"
        : workspaceLifecycleActivity
          ? "done"
          : "neutral";

  useLayoutEffect(() => {
    const streamStarted = stream && !previousStreamRef.current;
    previousStreamRef.current = stream;
    if (streamStarted) {
      streamCompleteNotifiedRef.current = false;
      setVisibleCharacters(0);
      return;
    }
    if (!stream) {
      streamCompleteNotifiedRef.current = true;
      setVisibleCharacters(textCharacters.length);
    }
  }, [stream, textCharacters.length]);

  useEffect(() => {
    const transitionedToFailure =
      strategistState === "failed" &&
      previousStrategistStateRef.current !== "failed";
    previousStrategistStateRef.current = strategistState;
    if (transitionedToFailure || (announceFailure && strategistState === "failed")) {
      setFailureShouldAnnounce(true);
    }
  }, [announceFailure, strategistState]);

  useEffect(() => {
    if (!stream) return;
    if (visibleCharacters >= textCharacters.length) {
      if (!streamCompleteNotifiedRef.current) {
        streamCompleteNotifiedRef.current = true;
        onStreamComplete?.(msg.id);
      }
      return;
    }

    const reduceMotion = prefersReducedMotion();
    const timer = window.setTimeout(() => {
      setVisibleCharacters((current) => {
        if (reduceMotion) return textCharacters.length;
        const remaining = textCharacters.slice(current).join("");
        const [nextChunk] = nextTypewriterSlice(remaining);
        return Math.min(
          textCharacters.length,
          current + Math.max(1, Array.from(nextChunk).length),
        );
      });
    }, reduceMotion ? 0 : TYPEWRITER_TICK_MS);
    return () => window.clearTimeout(timer);
  }, [
    msg.id,
    onStreamComplete,
    stream,
    textCharacters,
    visibleCharacters,
  ]);

  const visibleText = stream
    ? textCharacters.slice(0, visibleCharacters).join("")
    : displayText;
  const activelyStreaming = stream && visibleCharacters < textCharacters.length;
  const shouldAnnounceStrategistStatus =
    isStrategistActivity &&
    ((stream && !activelyStreaming) || failureShouldAnnounce);

  return (
    <div
      className={`ws-activity-line-row${isStrategistActivity ? " ws-activity-line-row--strategist" : ""}${workspaceLifecycleActivity ? " ws-activity-line-row--workspace-lifecycle" : ""}`}
      data-chat-scroll-marker-id={markerId || msg.id}
      data-lifecycle-phase={lifecyclePhase}
      data-lifecycle-action={workspaceLifecycleActivity ? lifecycleAction : undefined}
      data-strategist-stage={isStrategistActivity ? strategistStage : undefined}
      data-strategist-state={isStrategistActivity ? strategistState : undefined}
      data-processing={(isStrategistActivity && processing) || undefined}
      data-streaming={activelyStreaming || undefined}
      aria-live={workspaceLifecycleActivity ? "polite" : undefined}
    >
      <span className="ws-activity-line" data-tone={tone}>
        <EventRowGlyph tone={tone} />
        <span
          className="ws-activity-line-text"
          title={displayText}
          aria-hidden={
            (isStrategistActivity && (stream || shouldAnnounceStrategistStatus)) ||
            undefined
          }
        >
          {serverUrl && !activelyStreaming && visibleText.includes(serverUrl) ? (
            <>
              {visibleText.slice(0, visibleText.indexOf(serverUrl))}
              <a href={serverUrl} target="_blank" rel="noopener noreferrer" className="ws-activity-line-link">
                {serverUrl}
              </a>
              {visibleText.slice(visibleText.indexOf(serverUrl) + serverUrl.length)}
            </>
          ) : visibleText}
          {activelyStreaming && (
            <span className="chat-streaming-cursor" aria-hidden="true" />
          )}
        </span>
        {shouldAnnounceStrategistStatus && (
          <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">
            {displayText}
          </span>
        )}
        <span className="ws-activity-line-time mono">
          {formatChatTime(msg.created_at)}
        </span>
      </span>
    </div>
  );
}

/** The typed payload the backend attaches to every proposal card. */
type StructuredProposal = {
  summary?: string | null;
  notes?: string | null;
  /** Server-recorded approval outcome and the policy that authorized it. */
  approval?: unknown;
  tasks?: unknown;
  /** Non-task cohort members (changes / experiments). */
  items?: unknown;
  /** Informational footers: auto-approval reason, governance block notice. */
  footnotes?: unknown;
};

function structuredProposalItems(source: unknown): {
  item_id?: string;
  kind: string;
  summary: string;
}[] {
  if (!Array.isArray(source)) return [];
  return source
    .filter((item): item is Record<string, any> =>
      Boolean(item && typeof item === "object"),
    )
    .map((item) => ({
      item_id: item.item_id ? String(item.item_id) : undefined,
      kind: formatUserFacingText(String(item.kind || "item").replace(/_/g, " ")),
      summary: formatUserFacingText(String(item.summary || "")),
    }))
    .filter((item) => item.summary || item.kind);
}

function ProposalDecisionStatus({
  approved,
  by,
}: {
  approved: boolean;
  by?: string;
}) {
  return (
    <span
      className={`workspace-proposal-decision ${approved ? "is-approved" : "is-not-approved"}`}
    >
      <span className="workspace-proposal-decision-icon" aria-hidden="true">
        {approved ? "✓" : "—"}
      </span>
      <span>
        {approved && by
          ? t("component.chat_action_card.approved_by").replace("{name}", by)
          : t(
              approved
                ? "component.chat_action_card.approved_items"
                : "component.chat_action_card.not_approved_items",
            )}
      </span>
    </span>
  );
}

function ProposalSelectionToggle({
  rowId,
  label,
  selected,
  disabled,
  onToggle,
}: {
  rowId: string;
  label: string;
  selected: boolean;
  disabled?: boolean;
  onToggle: (rowId: string) => void;
}) {
  return (
    <label className="workspace-proposal-task-select">
      <input
        type="checkbox"
        checked={selected}
        disabled={disabled}
        onChange={() => onToggle(rowId)}
        aria-label={t("component.chat_action_card.select_for_approval").replace(
          "{item}",
          formatUserFacingText(label),
        )}
      />
    </label>
  );
}

/** `meta.proposal` is written for every card; `pending_action.tasks` is the
 *  same list, kept for cards whose meta was pruned by an older writer. */
function structuredProposal(msg: WsMessage): StructuredProposal | null {
  const fromMeta = msg.meta?.proposal;
  const actionTasks = msg.pending_action?.tasks;
  const actionItems = msg.pending_action?.items;
  if (fromMeta && typeof fromMeta === "object") {
    const proposal = fromMeta as StructuredProposal;
    return {
      ...proposal,
      tasks: Array.isArray(proposal.tasks) && proposal.tasks.length > 0
        ? proposal.tasks
        : actionTasks,
      items: Array.isArray(proposal.items) && proposal.items.length > 0
        ? proposal.items
        : actionItems,
    };
  }
  if (Array.isArray(actionTasks) || Array.isArray(actionItems)) {
    return { tasks: actionTasks, items: actionItems };
  }
  return null;
}

function ProposalMessageContent({
  content,
  structured,
  action,
  resolution,
  resolvedByName,
  selectedRowIds,
  onToggleRow,
  selectionDisabled,
}: {
  content: string;
  structured?: StructuredProposal | null;
  action?: WsMessage["pending_action"];
  resolution?: WsMessage["resolution"];
  resolvedByName?: string;
  selectedRowIds?: Set<string>;
  onToggleRow?: (rowId: string) => void;
  selectionDisabled?: boolean;
}) {
  const structuredTasks = proposalTaskEntries(structured?.tasks);
  const proposal: ParsedProposal | null = structured
    ? {
        summary: cleanProposalLine(structured.summary || ""),
        tasks: [],
        notes: splitProposalNotes(structured.notes || "").filter(Boolean),
      }
    : // `parseWorkspaceProposal` survives for ONE reason: proposal cards
      // posted before the structured payload shipped still have to render.
      // Cards written today never reach it — do not extend it.
      parseWorkspaceProposal(content);
  const legacyTasks = structured ? [] : proposal?.tasks || [];
  const hasProposalTasks = structuredTasks.length + legacyTasks.length > 0;
  const structuredItems = structuredProposalItems(structured?.items);
  const actionTaskIds = Array.isArray(action?.task_ids)
    ? action!.task_ids.map((id: unknown) => String(id || ""))
    : [];
  const actionItems = Array.isArray(action?.items) ? action!.items : [];
  const actionItemIds = actionItems.map((item: { item_id?: unknown }) => String(item.item_id || ""));
  const structuredTaskRowIds = structuredTasks.map(
    (task, index) => task.task_id || actionTaskIds[index] || `proposal-task-${index}`,
  );
  const legacyTaskRowIds = legacyTasks.map(
    (_task, index) => actionTaskIds[index] || `proposal-legacy-task-${index}`,
  );
  const itemRowIds = structuredItems.map(
    (item, index) =>
      item.item_id ||
      String(actionItems[index]?.item_id || "") ||
      `proposal-item-${index}`,
  );
  const approvedRowIds = proposalApprovedRowIds(resolution, [
    ...actionTaskIds,
    ...actionItemIds,
  ]);
  const approvalView = proposalApprovalView(structured?.approval, resolution);
  const footnotes = Array.isArray(structured?.footnotes)
    ? structured!.footnotes
      .map((line) => formatUserFacingText(String(line)))
      .filter((line) => line && line !== approvalView?.reason)
    : [];
  // Nothing to decide: the card is just Manor AI's reply, so show it as one.
  const structuredReplyOnly =
    Boolean(structured) &&
    !structuredTasks.length &&
    !structuredItems.length &&
    !(proposal?.notes.length || 0) &&
    !approvalView;
  if (!proposal || structuredReplyOnly) {
    return (
      <ExpandableWorkspaceMarkdown
        content={(proposal?.summary || content).replace(/~~/g, "")}
        isUser={false}
        collapsible={false}
      />
    );
  }

  return (
    <div className="workspace-proposal-card">
      {approvalView && (
        <div className="workspace-proposal-section" data-proposal-approval={approvalView.status}>
          <div className="workspace-proposal-task-title-row">
            <Chip size="sm" variant={approvalView.status === "rejected" ? "red" : "slate"}>
              {approvalView.label}
            </Chip>
          </div>
          {approvalView.reason && (
            <p className="workspace-proposal-footnote">{approvalView.reason}</p>
          )}
        </div>
      )}
      {proposal.summary && (
        <div className="workspace-proposal-summary">
          <div className="workspace-proposal-section-title">
            {t("component.workspace_chat.proposal_summary")}
          </div>
          <p>{proposal.summary}</p>
        </div>
      )}

      {(structuredTasks.length > 0 || legacyTasks.length > 0) && (
        <div className="workspace-proposal-section">
          <div className="workspace-proposal-section-title">
            {t("component.workspace_chat.proposed_work")}
          </div>
          <div className="workspace-proposal-task-list">
            {/* Typed payload: the ordinal stays an ordinal, the priority
                becomes a word, and the predicted delta says what it moves. */}
            {structuredTasks.map((task, index) => {
              const priorityLabel = proposalPriorityLabel(task.priority);
              const impact = proposalImpactLabel(task);
              const basis = proposalBasisView(task);
              const rowId = structuredTaskRowIds[index];
              const isSelectable = Boolean(selectedRowIds && onToggleRow && actionTaskIds.includes(rowId));
              const isSelected = !isSelectable || (selectedRowIds?.has(rowId) ?? true);
              return (
                <div
                  className={`workspace-proposal-task ${isSelectable ? "is-selectable" : ""} ${!isSelected ? "is-unselected" : ""}`}
                  key={task.task_id || `${task.title}-${index}`}
                >
                  {isSelectable && onToggleRow && (
                    <ProposalSelectionToggle
                      rowId={rowId}
                      label={task.title}
                      selected={isSelected}
                      disabled={selectionDisabled}
                      onToggle={onToggleRow}
                    />
                  )}
                  <div className="workspace-proposal-task-rank">{index + 1}</div>
                  <div className="workspace-proposal-task-body">
                    <div className="workspace-proposal-task-title-row">
                      <span className="workspace-proposal-task-title">
                        {formatUserFacingText(task.title)}
                      </span>
                      {approvedRowIds && actionTaskIds.includes(rowId) && (
                        <ProposalDecisionStatus
                          approved={approvedRowIds.has(structuredTaskRowIds[index])}
                          by={resolvedByName}
                        />
                      )}
                      {priorityLabel && (
                        <Chip size="sm" variant={task.priority === 5 ? "red" : "slate"}>
                          {priorityLabel}
                        </Chip>
                      )}
                      {impact && (
                        <span
                          className="workspace-proposal-impact"
                          title={proposalImpactExplainer()}
                        >
                          {impact}
                        </span>
                      )}
                    </div>
                    {task.rationale && (
                      <p className="workspace-proposal-task-detail">
                        {formatUserFacingText(task.rationale)}
                      </p>
                    )}
                    {basis && (
                      <details className="workspace-proposal-basis">
                        <summary>
                          <span>{t("component.workspace_chat.proposal_basis")}</span>
                        </summary>
                        <div className="workspace-proposal-basis-content">
                          {basis.sources.length > 0 && (
                            <div className="workspace-proposal-basis-row">
                              <span className="workspace-proposal-basis-label">
                                {t("component.workspace_chat.proposal_basis_reports")}
                              </span>
                              <span className="workspace-proposal-basis-sources">
                                {basis.sources.join(" · ")}
                              </span>
                            </div>
                          )}
                          {basis.signals.length > 0 && (
                            <div className="workspace-proposal-basis-row">
                              <span className="workspace-proposal-basis-label">
                                {t("component.workspace_chat.proposal_basis_evidence")}
                              </span>
                              <ul className="workspace-proposal-basis-signals">
                                {basis.signals.map((signal) => (
                                  <li key={signal}>{formatUserFacingText(signal)}</li>
                                ))}
                              </ul>
                            </div>
                          )}
                        </div>
                      </details>
                    )}
                  </div>
                </div>
              );
            })}
            {legacyTasks.map((task, index) => {
              const rowId = legacyTaskRowIds[index];
              const isSelectable = Boolean(selectedRowIds && onToggleRow && actionTaskIds.includes(rowId));
              const isSelected = !isSelectable || (selectedRowIds?.has(rowId) ?? true);
              return (
                <div
                  className={`workspace-proposal-task ${isSelectable ? "is-selectable" : ""} ${!isSelected ? "is-unselected" : ""}`}
                  key={`${task.title}-${index}`}
                >
                  {isSelectable && onToggleRow && (
                    <ProposalSelectionToggle
                      rowId={rowId}
                      label={task.title}
                      selected={isSelected}
                      disabled={selectionDisabled}
                      onToggle={onToggleRow}
                    />
                  )}
                  <div className="workspace-proposal-task-rank">
                    {task.rank || index + 1}
                  </div>
                  <div className="workspace-proposal-task-body">
                    <div className="workspace-proposal-task-title-row">
                      <span className="workspace-proposal-task-title">{task.title}</span>
                      {approvedRowIds && actionTaskIds.includes(rowId) && (
                        <ProposalDecisionStatus
                          approved={approvedRowIds.has(legacyTaskRowIds[index])}
                          by={resolvedByName}
                        />
                      )}
                      {task.impact && (
                        <span className="workspace-proposal-impact">{task.impact}</span>
                      )}
                    </div>
                    {task.detail && (
                      <p className="workspace-proposal-task-detail">{task.detail}</p>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Changes / experiments that ride the same cohort. */}
      {structuredItems.length > 0 && (
        <div className="workspace-proposal-section">
          <div className="workspace-proposal-section-title">
            {t("component.workspace_chat.proposed_changes")}
          </div>
          <div className="workspace-proposal-task-list">
            {structuredItems.map((item, index) => (
              <div
                className={`workspace-proposal-task workspace-proposal-task--item ${selectedRowIds && onToggleRow ? "is-selectable" : ""} ${selectedRowIds && !selectedRowIds.has(itemRowIds[index]) ? "is-unselected" : ""}`}
                key={`${item.summary}-${index}`}
              >
                {selectedRowIds && onToggleRow && (
                  <ProposalSelectionToggle
                    rowId={itemRowIds[index]}
                    label={item.summary}
                    selected={selectedRowIds.has(itemRowIds[index])}
                    disabled={selectionDisabled}
                    onToggle={onToggleRow}
                  />
                )}
                <div className="workspace-proposal-task-body">
                  <div className="workspace-proposal-task-title-row">
                    <Chip size="sm" variant="slate">{item.kind}</Chip>
                    <span className="workspace-proposal-task-title">{item.summary}</span>
                    {approvedRowIds && actionItemIds.includes(itemRowIds[index]) && (
                      <ProposalDecisionStatus
                        approved={approvedRowIds.has(itemRowIds[index])}
                        by={resolvedByName}
                      />
                    )}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {proposal.notes.length > 0 && !hasProposalTasks && (
        <div className="workspace-proposal-section workspace-proposal-blocking-notes">
          <div className="workspace-proposal-section-title">
            {t("component.workspace_chat.blocking_reasons")}
          </div>
          <ol>
            {proposal.notes.slice(0, 5).map((note, index) => (
              <li key={`${note}-${index}`}>{note}</li>
            ))}
          </ol>
        </div>
      )}

      {footnotes.map((line, index) => (
        <p className="workspace-proposal-footnote" key={`${line}-${index}`}>{line}</p>
      ))}
      {approvedRowIds && resolution?.note && (
        <p className="workspace-proposal-footnote">
          {formatUserFacingText(resolution.note)}
        </p>
      )}

      {proposal.notes.length > 0 && hasProposalTasks && (
        <details className="workspace-proposal-notes">
          <summary>{t("component.workspace_chat.proposal_context")}</summary>
          <ol>
            {proposal.notes.slice(0, 5).map((note, index) => (
              <li key={`${note}-${index}`}>{note}</li>
            ))}
          </ol>
        </details>
      )}
    </div>
  );
}

function ExpandableWorkspaceMarkdown({
  content,
  isUser,
  collapsible,
  streaming,
}: {
  content: string;
  isUser: boolean;
  collapsible: boolean;
  streaming?: boolean;
}) {
  return (
    <CollapsibleSentMessage text={content} enabled={collapsible && !streaming} tone={isUser ? "user" : "assistant"}>
      <ChatMarkdown content={content} isUser={isUser} streaming={streaming} showFilesInPlace={!isUser} />
    </CollapsibleSentMessage>
  );
}
