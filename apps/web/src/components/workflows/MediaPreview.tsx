import { useEffect, useState } from "react";
import { resolveDisplayMediaUrl } from "../../lib/api";
import type { MediaRef } from "../../lib/workflowMedia";
import { resultFilePreviewTarget } from "../../lib/resultFiles";
import { useDocumentThumbnail } from "../ui/useDocumentThumbnail";
import { useMediaPlaybackUrl } from "../ui/useMediaPlaybackUrl";
import { t } from "../../lib/i18n";
import { useSeenNearViewport } from "../../lib/useElementVisible";

/* Render a workflow node's output media — images inline (ComfyUI-style), video
   and audio with players, everything else as a download chip. Auth-protected
   fs URLs are loaded into object URLs via resolveDisplayMediaUrl; external /
   data URLs pass through. */

export default function MediaPreview(props: Parameters<typeof MediaPreviewContent>[0]) {
  return <MediaPreviewContent key={`${props.refItem.documentId || ""}:${props.refItem.url}`} {...props} />;
}

function MediaPreviewContent({
  refItem,
  maxHeight = 180,
  compact = false,
  onVideoReady,
  onPreviewReady,
  onPreviewError,
}: {
  refItem: MediaRef;
  maxHeight?: number;
  compact?: boolean;
  onVideoReady?: (duration: number) => void;
  onPreviewReady?: () => void;
  onPreviewError?: () => void;
}) {
  const { url, type, name } = refItem;
  const target = resultFilePreviewTarget(url, window.location.origin);
  const documentId = refItem.documentId || (target && "documentId" in target ? target.documentId : undefined);
  const [requestedUrl, setRequestedUrl] = useState<string | null>(null);
  const [retryKey, setRetryKey] = useState(0);
  const playable = type === "video" || type === "audio";
  const requested = requestedUrl === url || Boolean(onVideoReady);
  // A run's outputs can be many: each file is fetched once its place comes near
  // the screen. A caller waiting on the load (a review that needs every photo
  // ready, a player waiting on its video) gets it at once, as before.
  const { ref: placeRef, seen: seenNear } = useSeenNearViewport<HTMLElement>();
  const seen = seenNear || Boolean(onPreviewReady || onVideoReady);
  const playback = useMediaPlaybackUrl(documentId, url, playable && requested && !compact && seen, retryKey);
  const vector = /\.svg(?:[?#]|$)/i.test(name || "") || /\.svg(?:[?#]|$)/i.test(url);
  const thumbnail = useDocumentThumbnail(documentId, vector ? "preview.svg" : type === "video" ? "preview.mp4" : "preview.jpg", {
    enabled: seen && (type === "image" || type === "video" && !compact),
  });
  const [src, setSrc] = useState<string | null>(null);
  const [err, setErr] = useState(false);

  useEffect(() => {
    if (documentId && type === "image" && thumbnail.error) onPreviewError?.();
  }, [documentId, type, thumbnail.error, onPreviewError]);

  useEffect(() => {
    if (!seen || playable || compact && type !== "image" || documentId && type === "image") return;
    let alive = true;
    let revoke = () => {};
    setSrc(null);
    setErr(false);
    resolveDisplayMediaUrl(url)
      .then((r) => {
        if (alive) { setSrc(r.url); revoke = r.revoke; }
        else r.revoke();
      })
      .catch(() => {
        if (alive) { setErr(true); onPreviewError?.(); }
      });
    return () => { alive = false; revoke(); };
  }, [url, onPreviewError, playable, documentId, type, compact, seen]);

  // In compact (on-node) mode only images render; other types fall back to a chip.
  if (err || (documentId && type === "image" && thumbnail.error) || (compact && type !== "image")) return <FileChip name={name} type={type} />;

  if (playable && !playback) return <button ref={placeRef} type="button" onClick={() => { setRequestedUrl(url); setRetryKey(value => value + 1); }}
    disabled={requested && playback !== ""} aria-label={t("component.workflow_review.play", { name: name || type })}
    style={{ width: "100%", minHeight: 96, position: "relative", border: 0, borderRadius: 8, padding: 0, overflow: "hidden", background: "var(--surface-sunken)" }}>
    {thumbnail.src && <img src={thumbnail.src} alt="" onError={thumbnail.onError} style={{ width: "100%", maxHeight, objectFit: "contain" }} />}
    <span style={{ position: "absolute", inset: 0, display: "grid", placeItems: "center" }}>
      {playback === "" ? t("component.workflow_review.play_failed") : requested ? t("component.workflow_review.loading") : "▶"}
    </span>
  </button>;

  const displaySrc = playable ? playback : documentId && type === "image" ? thumbnail.src : src;

  if (!displaySrc) {
    return (
      <div
        ref={placeRef}
        style={{
          width: "100%", height: compact ? 96 : 120, borderRadius: 8,
          background: "var(--surface-sunken)",
          animation: "pulse 1.2s ease-in-out infinite",
        }}
      />
    );
  }

  const radius = 8;
  if (type === "image") {
    return (
      <img
        src={displaySrc}
        alt={name || "output"}
        style={{
          display: "block", width: "100%", maxHeight: compact ? 120 : maxHeight,
          objectFit: "contain", borderRadius: radius, background: "var(--surface-sunken)",
        }}
        onLoad={onPreviewReady}
        onError={documentId && thumbnail.onError ? thumbnail.onError : () => { setErr(true); onPreviewError?.(); }}
      />
    );
  }
  if (type === "video") {
    return (
      <video
        src={displaySrc}
        autoPlay={requestedUrl === url}
        controls
        playsInline
        preload="metadata"
        onLoadedData={(event) => onVideoReady?.(event.currentTarget.duration)}
        onError={() => { setErr(true); onPreviewError?.(); }}
        aria-label={name || "Video output"}
        style={{ width: "100%", maxHeight, borderRadius: radius, background: "#000" }}
      />
    );
  }
  if (type === "audio") {
    return <audio src={displaySrc} controls autoPlay={requestedUrl === url} preload="metadata" aria-label={name || "Audio output"} style={{ width: "100%" }} />;
  }
  return <FileChip name={name} type={type} href={displaySrc} />;
}

function FileChip({ name, type, href }: { name?: string; type: string; href?: string }) {
  const label = name || `${type} file`;
  const inner = (
    <span
      style={{
        display: "inline-flex", alignItems: "center", gap: 7, maxWidth: "100%",
        padding: "6px 10px", borderRadius: 8, background: "var(--surface-muted)",
        fontSize: 12, color: "var(--text-muted)", textDecoration: "none",
      }}
    >
      <svg width={14} height={14} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.7} strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0 }}>
        <path d="M14.25 2.25H6.75A1.5 1.5 0 005.25 3.75v16.5a1.5 1.5 0 001.5 1.5h10.5a1.5 1.5 0 001.5-1.5V7.5L14.25 2.25z" />
        <path d="M14.25 2.25V7.5h5.25" />
      </svg>
      <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{label}</span>
    </span>
  );
  return href ? (
    <a href={href} target="_blank" rel="noreferrer" style={{ textDecoration: "none" }}>{inner}</a>
  ) : inner;
}
