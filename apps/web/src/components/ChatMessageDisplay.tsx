import { useEffect, useState } from "react";
import { api, resolveDisplayMediaUrl } from "../lib/api";
import { useDocumentThumbnail } from "./ui/useDocumentThumbnail";
import { useSeenNearViewport } from "../lib/useElementVisible";
import type { ChatMessage } from "../lib/chatStream";
import { getLocale, t } from "../lib/i18n";
import type { Document } from "../lib/types";
import {
  filterGeneratedFileRecordsAlreadyLinkedInMarkdown,
  filterGeneratedFileRecordsAlreadyRepresented,
  generatedFileDocumentId,
  generatedFileOpenReference,
  isOpenableFileReference,
  markdownContentWithRenderedAssistantFinalText,
  normalizeFileRef,
} from "../lib/fileReferences";
import InlineFileReferenceCard from "./InlineFileReferenceCard";
import GeneratedResultFiles from "./GeneratedResultFiles";
import { ProjectCards } from "./ProjectCard";
import { PublishedSiteCards } from "./PublishedSiteCard";
import { RepositoryCards } from "./RepositoryCard";
import {
  isSiteAttachment,
  publishedSitesFromAttachments,
  type PublishedSiteAttachment,
} from "../lib/publishedSites";
import {
  isRepositoryAttachment,
  repositoryFromAttachment,
  type RepositoryAttachment,
} from "../lib/repositoryAttachments";
import {
  groupByProject,
  projectFileChange,
  projectRefFromAttachment,
  type ProjectFileChange,
  type ProjectRef,
} from "../lib/projectAttachments";
import { partitionGeneratedResultFiles, prioritizeGeneratedResultFiles } from "../lib/resultFiles";
import {
  displayContentForAssistantMessage,
  isRetryableAssistantMessage,
} from "./chat/ChatMessageActions";
import {
  getChatBoxModeConfig,
  type ChatBoxMode,
} from "./ChatModeSelector";

export type ChatMessageDisplayChip = {
  key: string;
  label: string;
  title?: string;
  kind: "mode" | "setting" | "skill" | "reference" | "attachment";
};

export type ChatMessageDisplayReference = {
  key: string;
  name: string;
  document_id?: string;
  kind: "image" | "video" | "audio" | "file";
  fileType?: string;
  mimeType?: string;
  url?: string;
  previewUrl?: string;
  openUrl?: string;
  fsPath?: string;
  isOutput?: boolean;
  file?: File;
  /** The code project the file belongs to: its files are shown as one project card. */
  project?: ProjectRef;
  change?: ProjectFileChange;
  /** Not a file: work that came back as a pull request, shown as a repository card. */
  repository?: RepositoryAttachment;
};

export type ParsedUserMessageDisplay = {
  cleanContent: string;
  chips: ChatMessageDisplayChip[];
  references: ChatMessageDisplayReference[];
  /** Websites an assistant reply published (never files; see lib/publishedSites). */
  sites: PublishedSiteAttachment[];
};

export type ChatMessageDisplayProjectionOptions = {
  /** Override visible source text while retaining the original message identity. */
  content?: string;
  renderedContent?: unknown;
  streaming?: boolean;
};

export const CHAT_MESSAGE_REFERENCE_CARD_LIMIT = 8;

const CHAT_BOX_MODE_KEYS = new Set<ChatBoxMode>([
  "auto",
  "image",
  "video",
  "audio",
  "document",
  "slides",
  "sheet",
  "website",
  "research",
]);

const PRODUCT_CAPABILITY_SKILL_IDS = new Set([
  "solo-business-idea-finder",
  "solo-business-idea-review",
]);

function isProductCapabilitySkill(value: string | null | undefined) {
  const normalized = String(value || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return PRODUCT_CAPABILITY_SKILL_IDS.has(normalized);
}

function normalizeMode(value: string | undefined): ChatBoxMode | undefined {
  const normalized = String(value || "")
    .trim()
    .toLowerCase()
    .replace(/\s+/g, "_");
  if (!normalized) return undefined;
  if (normalized === "图片" || normalized === "image_generation") return "image";
  if (normalized === "视频" || normalized === "video_generation") return "video";
  if (normalized === "音频" || normalized === "audio_generation") return "audio";
  if (normalized === "文档") return "document";
  if (normalized === "幻灯片" || normalized === "presentation") return "slides";
  if (normalized === "表格" || normalized === "spreadsheet") return "sheet";
  if (CHAT_BOX_MODE_KEYS.has(normalized as ChatBoxMode)) {
    return normalized as ChatBoxMode;
  }
  return undefined;
}

function modeLabel(value: string | undefined) {
  const mode = normalizeMode(value);
  return mode ? getChatBoxModeConfig(mode).label : String(value || "").trim();
}

function safeParsePayload(raw: unknown): Record<string, unknown> {
  if (!raw) return {};
  if (typeof raw === "object" && !Array.isArray(raw)) {
    return raw as Record<string, unknown>;
  }
  if (typeof raw !== "string") return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function compactValue(value: unknown): string {
  if (value == null || value === "") return "";
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return String(value).replace(/_/g, " ").trim();
}

function compactDuration(value: unknown): string {
  const text = compactValue(value);
  if (!text) return "";
  return /s$/i.test(text) ? text : `${text}s`;
}

function displayPayloadValue(key: string, value: unknown): string {
  const raw = compactValue(value);
  if (!raw) return "";
  const normalized = raw.toLowerCase().replace(/\s+/g, "_");
  if (key === "output_type") {
    if (normalized === "single_clip" || normalized === "clip") {
      return t("component.chat_message.output_single_clip");
    }
    if (normalized === "final" || normalized === "multi_clip_final") {
      return t("component.chat_message.output_final");
    }
    if (normalized === "edit" || normalized === "editable") {
      return t("component.chat_message.output_edit");
    }
  }
  if (key === "reference_policy") {
    if (normalized === "hash_references") {
      return t("component.chat_message.reference_all_refs");
    }
    if (normalized === "smart_references") {
      return t("component.chat_message.reference_smart_refs");
    }
    if (normalized === "first_last_frames") {
      return t("component.chat_message.reference_first_last");
    }
    if (normalized === "smart_multiframe") {
      return t("component.chat_message.reference_smart_multiframe");
    }
  }
  return raw;
}

function payloadTitle(key: string): string {
  if (key === "aspect_ratio") return t("component.chat_message.aspect_ratio");
  if (key === "resolution") return t("component.chat_message.resolution");
  if (key === "output_type") return t("component.chat_message.output_type");
  if (key === "reference_policy") return t("component.chat_message.reference_policy");
  return key.replace(/_/g, " ");
}

function payloadChips(payload: Record<string, unknown>): ChatMessageDisplayChip[] {
  const chips: ChatMessageDisplayChip[] = [];
  const duration =
    payload.clip_duration_seconds || payload.duration_seconds || payload.duration;
  const durationText = compactDuration(duration);
  if (durationText) {
    chips.push({
      key: "duration",
      kind: "setting",
      label: durationText,
      title: t("component.chat_message.duration"),
    });
  }
  for (const key of ["aspect_ratio", "resolution", "output_type", "reference_policy"]) {
    const value = displayPayloadValue(key, payload[key]);
    if (!value) continue;
    chips.push({
      key,
      kind: "setting",
      label: value,
      title: payloadTitle(key),
    });
  }
  return chips.slice(0, 5);
}

function pushUnique(chips: ChatMessageDisplayChip[], chip: ChatMessageDisplayChip) {
  const normalized = `${chip.kind}:${chip.label}`.toLowerCase();
  if (chips.some((item) => `${item.kind}:${item.label}`.toLowerCase() === normalized)) {
    return;
  }
  chips.push(chip);
}

function extensionFromName(name: string): string {
  const ext = name.split(".").pop() || "";
  return ext.toLowerCase();
}

function inferReferenceKind(
  name: string,
  mimeType?: string,
  fileType?: string,
): ChatMessageDisplayReference["kind"] {
  const mime = (mimeType || "").toLowerCase();
  const ext = (fileType || extensionFromName(name)).toLowerCase();
  if (mime.startsWith("image/") || /^(jpe?g|png|webp|gif|avif|heic|heif)$/i.test(ext)) {
    return "image";
  }
  if (mime.startsWith("video/") || /^(mp4|mov|m4v|webm|avi|mkv)$/i.test(ext)) {
    return "video";
  }
  if (mime.startsWith("audio/") || /^(mp3|wav|m4a|aac|flac|ogg|opus)$/i.test(ext)) {
    return "audio";
  }
  return "file";
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function pushReference(
  references: ChatMessageDisplayReference[],
  ref: Omit<ChatMessageDisplayReference, "key" | "kind"> & {
    kind?: ChatMessageDisplayReference["kind"];
  },
) {
  const name = String(ref.name || "").trim();
  if (!name) return;
  const kind = ref.kind || inferReferenceKind(name, ref.mimeType, ref.fileType);
  const openReference = generatedFileOpenReference({
    ...ref,
    open_url: ref.openUrl,
    fs_path: ref.fsPath,
  });
  const previewKey = ref.previewUrl
    ? `${name}:${ref.previewUrl.length}:${ref.previewUrl.slice(-32)}`
    : "";
  const key = ref.document_id || openReference || ref.url || previewKey || name;
  const candidate: ChatMessageDisplayReference = {
    key,
    name,
    document_id: ref.document_id,
    kind,
    fileType: ref.fileType,
    mimeType: ref.mimeType,
    url: ref.url,
    previewUrl: ref.previewUrl,
    openUrl: ref.openUrl,
    fsPath: ref.fsPath,
    file: ref.file,
    project: ref.project,
    change: ref.change,
    repository: ref.repository,
  };
  if (
    references.some((item) => item.key === key)
    || filterGeneratedFileRecordsAlreadyRepresented([candidate], references).length === 0
  ) return;
  references.push(candidate);
}

function stripReferenceTokens(text: string, references: ChatMessageDisplayReference[]) {
  let next = text;
  for (const ref of references) {
    const escaped = escapeRegExp(`#${ref.name}`);
    next = next.replace(new RegExp(`(^|\\s)${escaped}(?=\\s|$|[，。,.;!?])`, "gu"), " ");
  }
  const fileHashPattern =
    /(^|\s)#([^\s#]+?\.(?:jpg|jpeg|png|webp|gif|avif|heic|heif|mp4|mov|m4v|webm|mp3|wav|m4a|aac|flac|ogg|opus|pdf|docx|pptx|xlsx|csv|json|txt|md))(?=\s|$|[，。,.;!?])/giu;
  next = next.replace(fileHashPattern, (_match, prefix: string, name: string) => {
    pushReference(references, { name });
    return prefix || " ";
  });
  return next
    .replace(/[ \t]{2,}/g, " ")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n[ \t]+/g, "\n");
}

export function filterChatMessageReferencesAlreadyLinked(
  content: unknown,
  references: ChatMessageDisplayReference[],
): ChatMessageDisplayReference[] {
  return filterGeneratedFileRecordsAlreadyLinkedInMarkdown(content, references);
}

export function renderedChatMessageMarkdownForFileDedupe(
  msg: ChatMessage,
  content: unknown = msg.content,
  streaming = false,
): string {
  const source = typeof content === "string" ? content : "";
  if (msg.role !== "assistant") {
    return markdownContentWithRenderedAssistantFinalText(source, undefined);
  }
  const retryableAssistant = isRetryableAssistantMessage(msg, source);
  return markdownContentWithRenderedAssistantFinalText(
    displayContentForAssistantMessage(msg, source),
    retryableAssistant ? undefined : msg.assistant_blocks,
    streaming,
  );
}

export function chatMessageReferencesFromAttachments(
  attachments: unknown,
): ChatMessageDisplayReference[] {
  if (!Array.isArray(attachments)) return [];
  const references: ChatMessageDisplayReference[] = [];
  for (const value of attachments) {
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    // A published website is shown as a site card, never as a file.
    if (isSiteAttachment(value)) continue;
    // Work that came back as a pull request rides along as a reference of its
    // own kind, so every chat surface that draws the strip draws its card.
    const repository = repositoryFromAttachment(value);
    if (repository) {
      const key = `repository:${repository.repo}@${repository.branch}`;
      if (!references.some((item) => item.key === key)) {
        references.push({ key, name: repository.repo, kind: "file", repository });
      }
      continue;
    }
    if (isRepositoryAttachment(value)) continue;
    const attachment = value as Record<string, unknown>;
    const ref = normalizeFileRef(attachment);
    pushReference(references, {
      name: ref.name,
      document_id: ref.document_id,
      fileType: ref.file_type || String(attachment.type || "") || undefined,
      mimeType: ref.mime,
      // These are file addresses, not thumbnails. Keep their identity even
      // when a Document ID or an independent preview image is also present.
      url: ref.url,
      previewUrl: ref.preview_url,
      openUrl: ref.open_url,
      fsPath: ref.fs_path,
      file: typeof File !== "undefined" && attachment.file instanceof File ? attachment.file : undefined,
      project: projectRefFromAttachment(attachment),
      change: projectFileChange(attachment),
    });
  }
  return references;
}

const REFERENCE_DOCUMENT_CACHE_TTL_MS = 30 * 60 * 1000;
const referenceDocumentCache = new Map<
  string,
  { expiresAt: number; document: Document | null }
>();
const referenceDocumentInflight = new Map<string, Promise<Document | null>>();

export async function resolveChatMessageReferenceDocument(
  refItem: ChatMessageDisplayReference,
): Promise<Document | null> {
  const documentId = generatedFileDocumentId(refItem);
  if (!documentId) return null;

  const cacheKey = `id:${documentId}`;
  const now = Date.now();
  const cached = referenceDocumentCache.get(cacheKey);
  if (cached && cached.expiresAt > now) return cached.document;
  if (cached) referenceDocumentCache.delete(cacheKey);

  const inflight = referenceDocumentInflight.get(cacheKey);
  if (inflight) return inflight;

  const lookup = api.documents.getForPreview(documentId).catch(() => null);

  referenceDocumentInflight.set(cacheKey, lookup);
  try {
    const document = await lookup;
    referenceDocumentCache.set(cacheKey, {
      document,
      expiresAt: Date.now() + REFERENCE_DOCUMENT_CACHE_TTL_MS,
    });
    if (document) {
      referenceDocumentCache.set(`id:${document.id}`, {
        document,
        expiresAt: Date.now() + REFERENCE_DOCUMENT_CACHE_TTL_MS,
      });
    }
    if (referenceDocumentCache.size > 200) {
      const expiredAt = Date.now();
      for (const [key, entry] of referenceDocumentCache) {
        if (entry.expiresAt <= expiredAt || referenceDocumentCache.size > 160) {
          referenceDocumentCache.delete(key);
        }
      }
    }
    return document;
  } finally {
    referenceDocumentInflight.delete(cacheKey);
  }
}

const messageDisplayCache = new WeakMap<ChatMessage, {
  source: ChatMessage;
  locale: string;
  variants: Array<{
    content: string | undefined;
    renderedContent: unknown;
    streaming: boolean;
    display: ParsedUserMessageDisplay;
  }>;
}>();

export function parseUserMessageDisplay(
  msg: ChatMessage,
  options: ChatMessageDisplayProjectionOptions = {},
): ParsedUserMessageDisplay {
  const locale = getLocale();
  let cached = messageDisplayCache.get(msg);
  // Stream/history writers replace changed nested values. Also compare top-level
  // fields so an updated content/status on the same envelope never reuses old UI.
  if (!cached || cached.locale !== locale
    || Object.keys(msg).length !== Object.keys(cached.source).length
    || Object.entries(msg).some(([key, value]) => cached!.source[key as keyof ChatMessage] !== value)) {
    cached = { source: { ...msg }, locale, variants: [] };
    messageDisplayCache.set(msg, cached);
  }
  const streaming = Boolean(options.streaming);
  const hit = cached.variants.find((entry) => entry.content === options.content
    && entry.renderedContent === options.renderedContent && entry.streaming === streaming);
  if (hit) return hit.display;
  const display = computeUserMessageDisplay(
    options.content === undefined ? msg : { ...msg, content: options.content },
    options,
  );
  // A row can have both a visible bubble and an artifact/reference projection.
  // Keep that small working set; weak keys release history when it is discarded.
  if (cached.variants.length >= 3) cached.variants.shift();
  cached.variants.push({ content: options.content, renderedContent: options.renderedContent, streaming, display });
  return display;
}

function computeUserMessageDisplay(
  msg: ChatMessage,
  options: ChatMessageDisplayProjectionOptions = {},
): ParsedUserMessageDisplay {
  const content = typeof msg.content === "string" ? msg.content : "";
  const lines = content.split(/\r?\n/);
  const keptLines: string[] = [];
  const chips: ChatMessageDisplayChip[] = [];
  const references: ChatMessageDisplayReference[] = [];
  let attachmentLineCount = 0;
  let parsedPayload: Record<string, unknown> = safeParsePayload(msg.chatModePayload);

  for (const reference of chatMessageReferencesFromAttachments(msg.attachments)) {
    pushReference(references, reference);
  }

  const explicitMode = normalizeMode(msg.chatMode);
  if (explicitMode) {
    pushUnique(chips, {
      key: `mode-${explicitMode}`,
      kind: "mode",
      label: modeLabel(explicitMode),
      title: t("component.chat_message.mode"),
    });
  }

  for (const line of lines) {
    const trimmed = line.trim();
    const modeMatch = /^\[Mode:\s*(.+?)\]$/i.exec(trimmed);
    if (modeMatch) {
      pushUnique(chips, {
        key: `mode-${modeMatch[1]}`,
        kind: "mode",
        label: modeLabel(modeMatch[1]),
        title: t("component.chat_message.mode"),
      });
      continue;
    }

    const settingsMatch = /^\[Mode settings:\s*(\{.*\})\]$/i.exec(trimmed);
    if (settingsMatch) {
      parsedPayload = {
        ...safeParsePayload(settingsMatch[1]),
        ...parsedPayload,
      };
      continue;
    }

    const skillMatch = /^\[Skill:\s*(.+?)\]$/i.exec(trimmed);
    if (skillMatch) {
      for (const label of skillMatch[1].split(",")) {
        const clean = label.trim();
        if (clean && !isProductCapabilitySkill(clean)) {
          pushUnique(chips, {
            key: `skill-${clean}`,
            kind: "skill",
            label: clean,
            title: t("component.chat_message.skill"),
          });
        }
      }
      continue;
    }

    const attachedMatch = /^\[Attached:\s*(.+?)\]$/i.exec(trimmed);
    if (attachedMatch) {
      attachmentLineCount += attachedMatch[1].split(",").filter((item) => item.trim()).length;
      continue;
    }

    const referenceLineMatch =
      /^\[(Image|Video|Audio|File)(?: from KB)?:\s*(.+?)\s*(?:→|->)\s*(\S+).*?\]$/i.exec(
        trimmed,
      );
    if (referenceLineMatch) {
      pushReference(references, {
        name: referenceLineMatch[2],
        url: referenceLineMatch[3],
        kind: referenceLineMatch[1].toLowerCase() as ChatMessageDisplayReference["kind"],
      });
      continue;
    }

    if (/^\[Referenced people:\s*.+\]$/i.test(trimmed)) {
      continue;
    }

    keptLines.push(line);
  }

  for (const skill of msg.manualSkills || []) {
    if (
      !skill?.name ||
      isProductCapabilitySkill(skill.id) ||
      isProductCapabilitySkill(skill.slug) ||
      isProductCapabilitySkill(skill.name)
    ) {
      continue;
    }
    pushUnique(chips, {
      key: `skill-${skill.id || skill.name}`,
      kind: "skill",
      label: skill.name,
      title: t("component.chat_message.skill"),
    });
  }

  for (const chip of payloadChips(parsedPayload)) {
    pushUnique(chips, chip);
  }

  const cleanContent = stripReferenceTokens(
    keptLines.join("\n").replace(/\n{3,}/g, "\n\n"),
    references,
  )
    .replace(/\n{3,}/g, "\n\n")
    .trim();
  const renderedContent =
    options.renderedContent === undefined
      ? cleanContent
      : options.renderedContent;

  const unlinkedReferences = filterChatMessageReferencesAlreadyLinked(
    renderedChatMessageMarkdownForFileDedupe(
      msg,
      renderedContent,
      Boolean(options.streaming),
    ),
    references,
  );
  // A project card says what the reply changed in the project, so a file the
  // text also links stays on it.
  const visibleReferences = references.filter(
    (ref) => ref.project || ref.repository || unlinkedReferences.includes(ref),
  );

  if (attachmentLineCount > 0 && !(msg.attachments || []).length) {
    pushUnique(chips, {
      key: "attachments",
      kind: "attachment",
      label: t("component.chat_message.attachments_count", {
        count: attachmentLineCount,
      }),
    });
  }

  return {
    cleanContent,
    chips,
    references: msg.role === "assistant"
      ? prioritizeGeneratedResultFiles(visibleReferences).map((ref) => ({ ...ref, isOutput: true }))
      : visibleReferences,
    sites: msg.role === "assistant" ? publishedSitesFromAttachments(msg.attachments) : [],
  };
}

function referenceBadge(ref: ChatMessageDisplayReference) {
  if (ref.kind === "image") return "IMG";
  if (ref.kind === "video") return "VID";
  if (ref.kind === "audio") return "AUD";
  return (ref.fileType || extensionFromName(ref.name) || "FILE").toUpperCase().slice(0, 4);
}

function ChatMessageReferenceThumb({ refItem }: { refItem: ChatMessageDisplayReference }) {
  const documentId = generatedFileDocumentId(refItem);
  const visual = refItem.kind === "image" || refItem.kind === "video";
  // A history holds many files: each picture is fetched once its badge comes near the screen.
  const { ref: badgeRef, seen } = useSeenNearViewport<HTMLSpanElement>();
  const thumbnail = useDocumentThumbnail(documentId, refItem.mimeType === "image/svg+xml" || /\.svg$/i.test(refItem.name) ? "preview.svg" : refItem.kind === "video" ? "preview.mp4" : "preview.jpg", { enabled: visual && seen });
  const [external, setExternal] = useState<{ key: string; url: string } | null>(null);
  const direct = refItem.previewUrl || refItem.url || "";
  useEffect(() => {
    if (documentId || refItem.kind !== "image" || !direct || !seen) return;
    let active = true;
    let revoke = () => {};
    resolveDisplayMediaUrl(direct).then((resolved) => {
      revoke = resolved.revoke;
      if (active) setExternal({ key: direct, url: resolved.url });
      else revoke();
    }).catch(() => {});
    return () => { active = false; revoke(); };
  }, [documentId, refItem.kind, direct, seen]);
  const src = documentId ? thumbnail.src : external?.key === direct ? external.url : null;
  return src ? <img className="chat-message-reference-thumb-img" src={src}
    alt={t("component.chat_message.reference_thumbnail")} loading="lazy" onError={thumbnail.onError} />
    : <span ref={badgeRef} className={`chat-message-reference-thumb chat-message-reference-thumb--${refItem.kind}`}>{referenceBadge(refItem)}</span>;
}

export function ChatMessageReferenceStrip({
  references,
  sites,
  align = "left",
  onOpenReference,
  inlineFileCards = false,
  returnTo,
}: {
  references: ChatMessageDisplayReference[];
  /** Websites the reply published, shown above its files. */
  sites?: PublishedSiteAttachment[];
  align?: "left" | "right";
  onOpenReference?: (refItem: ChatMessageDisplayReference) => void;
  inlineFileCards?: boolean;
  returnTo?: string;
}) {
  if (sites?.length) {
    return <>
      <PublishedSiteCards sites={sites} />
      <ChatMessageReferenceStrip references={references} align={align}
        onOpenReference={onOpenReference} inlineFileCards={inlineFileCards} returnTo={returnTo} />
    </>;
  }
  const repositories = references.flatMap((ref) => (ref.repository ? [ref.repository] : []));
  if (repositories.length) {
    return <>
      <RepositoryCards repositories={repositories} />
      <ChatMessageReferenceStrip references={references.filter((ref) => !ref.repository)} align={align}
        onOpenReference={onOpenReference} inlineFileCards={inlineFileCards} returnTo={returnTo} />
    </>;
  }
  // The files of one code project are one card; the rest stay file cards.
  const projects = groupByProject(references);
  if (projects.length) {
    const inProject = new Set(projects.flatMap((group) => group.files));
    return <>
      <ProjectCards projects={projects} returnTo={returnTo} />
      <ChatMessageReferenceStrip references={references.filter((ref) => !inProject.has(ref))} align={align}
        onOpenReference={onOpenReference} inlineFileCards={inlineFileCards} returnTo={returnTo} />
    </>;
  }
  if (!references.length) return null;
  if (inlineFileCards && references.some((ref) => ref.isOutput)) {
    const files = references.slice(0, CHAT_MESSAGE_REFERENCE_CARD_LIMIT).flatMap((ref) => {
      const reference = generatedFileOpenReference({ ...ref, open_url: ref.openUrl, fs_path: ref.fsPath })
        || [ref.url, ref.previewUrl].find(isOpenableFileReference) || "";
      return reference ? [{ ...ref, reference }] : [];
    });
    if (partitionGeneratedResultFiles(files).primary.length) return <GeneratedResultFiles returnTo={returnTo} files={files} />;
  }
  return (
    <div
      className={`chat-message-reference-strip ${
        align === "right" ? "chat-message-reference-strip--right" : ""
      }`}
      aria-label={t("component.chat_message.references")}
    >
      {references.slice(0, CHAT_MESSAGE_REFERENCE_CARD_LIMIT).map((refItem) => {
        const directReference = generatedFileOpenReference({
          ...refItem,
          document_id: refItem.document_id,
          open_url: refItem.openUrl,
          fs_path: refItem.fsPath,
        }) || [refItem.url, refItem.previewUrl].find(isOpenableFileReference) || "";
        if (inlineFileCards && directReference) {
          return (
            <InlineFileReferenceCard
              key={refItem.key}
              reference={directReference}
              label={refItem.name}
              returnTo={returnTo}
              fileType={refItem.fileType}
              mimeType={refItem.mimeType}
              compact
              trustedReference
            />
          );
        }
        return onOpenReference ? (
          <button
            key={refItem.key}
            type="button"
            className={`chat-message-reference-card chat-message-reference-card--${refItem.kind}`}
            title={refItem.name}
            onClick={() => onOpenReference(refItem)}
          >
            <ChatMessageReferenceThumb refItem={refItem} />
            <span className="chat-message-reference-name">{refItem.name}</span>
          </button>
        ) : (
          <span
            key={refItem.key}
            className={`chat-message-reference-card chat-message-reference-card--${refItem.kind}`}
            title={refItem.name}
          >
            <ChatMessageReferenceThumb refItem={refItem} />
            <span className="chat-message-reference-name">{refItem.name}</span>
          </span>
        );
      })}
    </div>
  );
}

export function ChatMessageMetaChips({
  chips,
  align = "left",
}: {
  chips: ChatMessageDisplayChip[];
  align?: "left" | "right";
}) {
  if (!chips.length) return null;
  return (
    <div
      className={`chat-message-meta-chips ${
        align === "right" ? "chat-message-meta-chips--right" : ""
      }`}
    >
      {chips.map((chip) => (
        <span
          key={`${chip.kind}-${chip.key}`}
          className={`chat-message-meta-chip chat-message-meta-chip--${chip.kind}`}
          title={chip.title}
        >
          {chip.label}
        </span>
      ))}
    </div>
  );
}
