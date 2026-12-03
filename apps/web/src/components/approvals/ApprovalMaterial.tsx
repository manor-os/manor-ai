/**
 * What an approval asks about, drawn the same way wherever it is decided: the
 * chat card, the approval bar and the review dialog. One title, then the
 * material by kind — files the call already made (to play, look at or read),
 * the request's own review, the content it will send or write, the change it
 * makes, and the files it will create.
 */
import { t } from "../../lib/i18n";
import { formatFileSize } from "../../lib/format";
import { IconPaperclip } from "../icons";
import { friendlyApprovalActionLabel, friendlyApprovalDescription } from "../../lib/approvalCopy";
import { entityStoragePath } from "../../lib/fileReferences";
import { formatUserFacingText } from "../../lib/taskDisplay";
import InlineFileReferenceCard from "../InlineFileReferenceCard";
import ReviewDeliverables from "../workflows/ReviewDeliverables";
import WorkflowApprovalReview, {
  ApprovalChangePreview,
  workflowReviewArtifacts,
  type ReviewArtifactReference,
} from "../workflows/WorkflowApprovalReview";

export interface ApprovalMaterialRequest {
  prompt?: string;
  action?: string;
  tool?: string;
  hasWorkspace?: boolean;
  /** The request's own `paths`: entity storage paths, opened as such. */
  paths?: string[];
  /** `paths` were scraped from message text, so are never trusted. */
  pathsFromText?: boolean;
  content?: unknown;
  argsPreview?: unknown;
  operation?: unknown;
  review?: unknown;
  reviewTitle?: string;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

/** The files a call already made while its approval waited (`review.staged`). */
export function approvalMadeFiles(review: unknown): ReviewArtifactReference[] {
  return asRecord(review)?.staged === true ? workflowReviewArtifacts(review) : [];
}

function shownPaths(request: ApprovalMaterialRequest): string[] {
  return (request.paths || []).map((path) => String(path || "").trim()).filter(Boolean);
}

export function approvalPathLabel(path: string): string {
  const normalized = String(path || "").trim();
  if ([".", "./", "/"].includes(normalized)) return t("component.chat_action_card.knowledge_root");
  return normalized;
}

export function approvalPreviewText(value: unknown): string | null {
  if (value == null) return null;
  let text = "";
  if (typeof value === "string") {
    text = value.trim();
  } else {
    try {
      text = JSON.stringify(value, null, 2);
    } catch {
      text = String(value || "").trim();
    }
  }
  if (!text || text === "{}" || text === "[]") return null;
  // Preserve the exact text the person is approving to send or write.
  const shown = typeof value === "string" ? text : formatUserFacingText(text);
  return shown.length > 1400 ? `${shown.slice(0, 1400)}\n...` : shown;
}

export interface ApprovalEmail {
  to: string;
  cc: string;
  subject: string;
  body: string;
  attachments: { name: string; size: string | null }[];
}

function addressList(value: unknown): string {
  const list = Array.isArray(value) ? value : [value];
  return list.map((item) => String(item ?? "").trim()).filter(Boolean).join(", ");
}

function attachmentSize(bytes: unknown): string | null {
  const size = Number(bytes);
  if (!Number.isFinite(size) || size < 0) return null;
  return size < 1024 ? `${size} B` : formatFileSize(size);
}

/** An email the call will write or send, as the person would read it; null for anything else. */
export function approvalEmail(request: ApprovalMaterialRequest): ApprovalEmail | null {
  const isEmail = /^email\./.test(String(request.action || "")) || /(^|__)(email|gmail|outlook)__/.test(String(request.tool || ""));
  const args = asRecord(request.argsPreview) || asRecord(asRecord(request.operation)?.args_preview);
  if (!isEmail || !args) return null;
  const to = addressList(args.to ?? args.recipient);
  const subject = String(args.subject ?? "").trim();
  // The request's content is the body as approved (the preview may be shortened), then its attachment list.
  const content = typeof request.content === "string" ? request.content.split(/\n\nAttachments:\n/)[0].trim() : "";
  const body = content || String(args.body ?? args.text ?? "").trim();
  if (!to && !subject) return null;
  const attachments = (Array.isArray(args.attachments) ? args.attachments : []).flatMap((item) => {
    const file = asRecord(item);
    const name = String(file?.filename || file?.name || "").trim();
    return name ? [{ name, size: attachmentSize(file?.size_bytes) }] : [];
  });
  return { to, cc: addressList(args.cc), subject, body, attachments };
}

function ApprovalEmailPreview({ email }: { email: ApprovalEmail }) {
  return (
    <div className="chat-hitl-email" aria-label={t("component.chat_action_card.approval_content_preview")}>
      <dl className="chat-hitl-email__head">
        {email.to && <div><dt>{t("component.chat_action_card.email_to")}</dt><dd>{email.to}</dd></div>}
        {email.cc && <div><dt>{t("component.chat_action_card.email_cc")}</dt><dd>{email.cc}</dd></div>}
        {email.subject && <div><dt>{t("component.chat_action_card.email_subject")}</dt><dd>{email.subject}</dd></div>}
      </dl>
      {email.body && <div className="chat-hitl-email__body">{email.body}</div>}
      {email.attachments.length > 0 && (
        <ul className="chat-hitl-email__files">
          {email.attachments.map((file, index) => (
            <li key={`${file.name}-${index}`}>
              <IconPaperclip size={12} aria-hidden="true" />
              <span>{file.name}</span>
              {file.size && <span className="chat-hitl-email__size">{file.size}</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** The question the approval asks, and the request's own sentence when it says more. */
export function approvalHeadline(request: ApprovalMaterialRequest): { title: string; detail: string | null } {
  const email = approvalEmail(request);
  if (email?.to) return { title: t("component.chat_action_card.email_title", { to: email.to }), detail: null };
  const made = approvalMadeFiles(request.review);
  if (made.length > 0) {
    return {
      title: made.length === 1
        ? t("component.chat_action_card.keep_made_file").replace("{name}", made[0].label || approvalPathLabel(made[0].reference))
        : t("component.chat_action_card.keep_made_files").replace("{count}", String(made.length)),
      detail: null,
    };
  }
  const paths = shownPaths(request);
  const { action } = request;
  const friendly = friendlyApprovalDescription({
    prompt: request.prompt,
    action,
    tool: request.tool,
    hasWorkspace: request.hasWorkspace,
    paths,
    content: request.content,
    argsPreview: request.argsPreview,
    operation: request.operation,
  });
  const label = friendlyApprovalActionLabel(action);
  const title = String(action || "").toLowerCase().startsWith("workspace.file.")
    ? friendly
    : paths.length === 1 && action
      ? `${label}?`
      : paths.length > 1 && action
        ? t("component.chat_action_card.files_question").replace("{action}", label).replace("{count}", String(paths.length))
        : friendly || (action ? `${label}?` : t("component.chat_action_card.approval_needed"));
  return { title, detail: friendly && friendly !== title ? friendly : null };
}

/** The material's text: what will be sent or written, never the raw call payload. */
export function approvalContentText(request: ApprovalMaterialRequest): string | null {
  if (approvalMadeFiles(request.review).length > 0) {
    return typeof request.content === "string" ? approvalPreviewText(request.content) : null;
  }
  const raw = request.content ?? request.argsPreview ?? request.operation;
  // Some requests repeat the target path as their content; that is not content.
  return typeof raw === "string" && !shownPaths(request).includes(raw.trim()) ? approvalPreviewText(raw) : null;
}

export default function ApprovalMaterial({ request, full = false }: {
  request: ApprovalMaterialRequest;
  /** The review dialog: everything, at full size. The card and bar show a compact form. */
  full?: boolean;
}) {
  const made = approvalMadeFiles(request.review);
  const email = made.length === 0 ? approvalEmail(request) : null;
  if (email) return <ApprovalEmailPreview email={email} />;
  const contentText = approvalContentText(request);
  const content = contentText && (
    <pre className="chat-hitl-content" aria-label={t("component.chat_action_card.approval_content_preview")}>
      {contentText}
    </pre>
  );
  if (made.length > 0) {
    return <>{content}<ReviewDeliverables artifacts={made} compact={!full} /></>;
  }
  if (request.review != null && full) {
    return <WorkflowApprovalReview prompt={request.prompt} review={request.review} reviewTitle={request.reviewTitle} full />;
  }
  const paths = shownPaths(request);
  const previewPaths = full ? paths : paths.slice(0, 4);
  const remaining = paths.length - previewPaths.length;
  return (
    <>
      {content}
      {previewPaths.length > 0 && (
        <div className="chat-hitl-paths" aria-label={t("component.chat_action_card.files_requiring_approval")}>
          {previewPaths.map((path) => {
            if ([".", "./", "/"].includes(path)) return <code key={path}>{approvalPathLabel(path)}</code>;
            // Approval paths are storage paths, which free-text file detection
            // refuses; without trust the chip did nothing when clicked.
            const storagePath = request.pathsFromText ? "" : entityStoragePath(path);
            return (
              <InlineFileReferenceCard
                key={path}
                reference={storagePath || path}
                label={path.split("/").pop() || path}
                trustedReference={Boolean(storagePath)}
                creationTarget={!request.pathsFromText && request.action === "workspace.file.create"}
                compact
              />
            );
          })}
          {remaining > 0 && <span>{t("component.chat_action_card.more_count").replace("{count}", String(remaining))}</span>}
        </div>
      )}
      {!contentText && request.argsPreview != null && <ApprovalChangePreview argsPreview={request.argsPreview} />}
    </>
  );
}
