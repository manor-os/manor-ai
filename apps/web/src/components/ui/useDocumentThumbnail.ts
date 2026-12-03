import { useQuery } from "@tanstack/react-query";
import { api, thumbnailRetryable } from "../../lib/api";
import { requestThumbnailUrl, thumbnailAuthScope } from "../../lib/documentThumbnailUrls";
import { useSignedMediaUrl } from "./useSignedMediaUrl";

export type DocumentThumbnailKind = "image" | "video" | "presentation" | "page";

/** Which preview a file name can have, or null when it has none worth loading. */
export function documentThumbnailKind(name: string): DocumentThumbnailKind | null {
  const extension = name.match(/\.([^.]+)$/)?.[1]?.toLowerCase() || "";
  if (/^(png|jpe?g|gif|webp|bmp|avif|heic|heif|tiff?|svg)$/.test(extension)) return "image";
  if (/^(mp4|mov|webm|m4v|mkv|avi|ogv)$/.test(extension)) return "video";
  if (/^pptx?$/.test(extension)) return "presentation";
  if (/^(pdf|docx?|xlsx?)$/.test(extension)) return "page";
  return null;
}

/**
 * A document's signed thumbnail, with an authorized API fallback when unavailable.
 * ``enabled: false`` waits, so a long list loads only the rows that are on screen.
 */
export function useDocumentThumbnail(documentId: string | null | undefined, name: string, { enabled = true, thumbnailUrl, version }: { enabled?: boolean; thumbnailUrl?: string | null; version?: string | null } = {}) {
  const kind = documentThumbnailKind(name);
  const scope = thumbnailAuthScope();
  const vector = /\.svg$/i.test(name);
  const canSign = !vector && (kind === "image" || kind === "video");
  const grant = useQuery({
    queryKey: ["document-thumbnail-url", scope, documentId, version],
    queryFn: () => requestThumbnailUrl(documentId!),
    enabled: Boolean(enabled && documentId && canSign && !thumbnailUrl),
    staleTime: 60_000,
    retry: false,
  });
  const signed = useSignedMediaUrl(thumbnailUrl || grant.data, thumbnailUrl ? undefined : () => { void grant.refetch(); }, `${scope}:${documentId}:${version || ""}`);
  // A failed batch (expired session, overload) must not fan out into N reads.
  const waiting = !thumbnailUrl && canSign && grant.data === undefined;
  const thumbnail = useQuery({
    queryKey: ["document-thumbnail", scope, documentId, kind, vector, version],
    queryFn: () => {
      const options = { cache: true, version, force: Boolean(version) };
      // SVG has no raster variant; keep its authorized vector preview.
      if (vector) return api.documents.preview(documentId!, options);
      // A failed poster must not download a whole video/image to recreate it.
      if (kind === "image" || kind === "video") return api.documents.thumbnail(documentId!, options);
      if (kind === "presentation") return api.documents.presentationThumbnail(documentId!, options);
      return api.documents.thumbnail(documentId!, options);
    },
    enabled: Boolean(enabled && kind && documentId && !waiting && !signed.src && !signed.waiting),
    staleTime: Infinity,
    // A just-made file's preview is rendered on the first ask and can take a
    // while (a deck goes through LibreOffice); ask again a couple of times
    // instead of keeping the plain icon until the page reloads. Each request
    // already rides out a short busy answer, and a refusal answers the same.
    retry: (failures, error) => failures < 2 && thumbnailRetryable(error),
    retryDelay: (attempt) => Math.min(30_000, 8_000 * 2 ** attempt),
  });
  return { kind, src: signed.src || thumbnail.data, onError: signed.src ? signed.onError : undefined,
    loading: Boolean(enabled && documentId && ((waiting && !grant.isError) || signed.waiting || thumbnail.isFetching)),
    error: grant.isError || thumbnail.isError };
}
