import { useEffect, useState } from "react";
import { api, resolveDisplayMediaUrl } from "../../lib/api";

/** Resolve playable bytes only after a person asks to play, never for a poster. */
export function useMediaPlaybackUrl(documentId: string | null | undefined, url: string | null | undefined, enabled: boolean, retryKey = 0) {
  const [source, setSource] = useState<{ key: string; url: string } | null>(null);
  const key = `${documentId || ""}:${url || ""}:${retryKey}`;
  useEffect(() => {
    setSource(null);
    if (!enabled || (!documentId && !url)) return;
    let active = true;
    let revoke = () => {};
    const load = documentId
      ? api.documents.streamUrl(documentId).then((stream) => ({ url: stream, revoke: () => {} }))
      : resolveDisplayMediaUrl(url!);
    void load.then((resolved) => {
      revoke = resolved.revoke;
      if (active) setSource({ key, url: resolved.url });
      else revoke();
    }).catch(() => { if (active) setSource({ key, url: "" }); });
    return () => { active = false; revoke(); };
  }, [documentId, url, enabled, key, retryKey]);
  return enabled && source?.key === key ? source.url : null;
}
