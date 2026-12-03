import { api } from "./api";

/**
 * The Document kept at an exact path, or null. Documents are found by name
 * and matched on the whole path: a name alone may be several files.
 */
export async function findDocumentIdByPath(fsPath: string): Promise<string | null> {
  const path = fsPath.replace(/^\/+/, "");
  const name = path.slice(path.lastIndexOf("/") + 1);
  if (!name) return null;
  try {
    const response: unknown = await api.documents.list({ search: name, include_generated_assets: true, limit: 20 });
    const listed = Array.isArray(response) ? response : (response as { items?: unknown })?.items;
    const documents = Array.isArray(listed) ? listed as { id?: string; fs_path?: string | null }[] : [];
    return documents.find((doc) => String(doc.fs_path || "").replace(/^\/+/, "") === path)?.id || null;
  } catch {
    return null;
  }
}
