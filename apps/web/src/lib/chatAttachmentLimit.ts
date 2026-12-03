// Files attached to a chat message travel inside the chat request itself. A
// proxy refuses an oversized request at once, but the browser reports that only
// after it has sent every byte, so the composer has to refuse the files first.

const BYTES_PER_MB = 1024 * 1024;

/** The server-reported limit in bytes, or null while it is unknown. */
export function chatAttachmentLimitBytes(maxMb: unknown): number | null {
  return typeof maxMb === "number" && Number.isFinite(maxMb) && maxMb > 0
    ? maxMb * BYTES_PER_MB
    : null;
}

/** Bytes a message uploads: local files only, since Knowledge references are sent by id. */
export function chatUploadBytes(
  items: readonly { file?: { size: number } | null }[],
): number {
  return items.reduce((total, item) => total + (item.file?.size ?? 0), 0);
}

/** Split picked files into those that still fit the message's upload budget and the rest. */
export function fitChatAttachments<T extends { size: number }>(
  picked: readonly T[],
  attachedBytes: number,
  maxMb: unknown,
): { accepted: T[]; rejected: T[] } {
  const limit = chatAttachmentLimitBytes(maxMb);
  if (limit === null) return { accepted: [...picked], rejected: [] };
  const accepted: T[] = [];
  const rejected: T[] = [];
  let total = attachedBytes;
  for (const file of picked) {
    if (total + file.size > limit) {
      rejected.push(file);
    } else {
      total += file.size;
      accepted.push(file);
    }
  }
  return { accepted, rejected };
}
