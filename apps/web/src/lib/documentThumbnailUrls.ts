import { api } from "./api";
import { decodeAuthTokenClaims, getAuthToken } from "./authToken";

/** Include role and collaborator scope; a display grant must not cross sessions. */
export function thumbnailAuthScope(): string {
  const claims = decodeAuthTokenClaims(getAuthToken());
  return JSON.stringify(claims ? [claims.sub, claims.entity_id, claims.role, claims.token_version, claims.typ, claims.cs, claims.amr] : null);
}

type Pending = { id: string; scope: string; resolve: (url: string | null) => void; reject: (error: unknown) => void };
let pending: Pending[] = [];
let timer: ReturnType<typeof setTimeout> | undefined;

/** Cards mounting together share one authorization read, up to 100 IDs. */
export function requestThumbnailUrl(id: string): Promise<string | null> {
  return new Promise((resolve, reject) => {
    pending.push({ id, scope: thumbnailAuthScope(), resolve, reject });
    timer ??= setTimeout(flush, 20);
  });
}

async function flush() {
  const entries = pending;
  pending = [];
  timer = undefined;
  const scope = thumbnailAuthScope();
  const changed = new DOMException("Session changed", "AbortError");
  const current = entries.filter((entry) => {
    if (entry.scope === scope) return true;
    entry.reject(changed);
    return false;
  });
  const ids = [...new Set(current.map((entry) => entry.id))];
  for (let offset = 0; offset < ids.length; offset += 100) {
    const batch = ids.slice(offset, offset + 100);
    const callers = current.filter((entry) => batch.includes(entry.id));
    try {
      if (thumbnailAuthScope() !== scope) throw changed;
      const response = await api.documents.mediaUrls(batch);
      if (thumbnailAuthScope() !== scope) throw changed;
      const urls = new Map(response.items.map((item) => [item.document_id, item.url]));
      callers.forEach((entry) => entry.resolve(urls.get(entry.id) ?? null));
    } catch (error) {
      callers.forEach((entry) => entry.reject(error));
    }
  }
}
