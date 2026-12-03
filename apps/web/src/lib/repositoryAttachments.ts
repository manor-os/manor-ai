/**
 * Work that came back as a pull request, attached to a chat reply.
 *
 * The backend (packages/core/services/chat_artifacts.py) turns a run that
 * worked in a git repository into one attachment per branch:
 * `{ type: "repository", repo, branch, base?, commits?, added?, changed?,
 * removed?, files?, pull_request?: { number, url, state, title? }, direct?,
 * problem? }`.
 * Like a published site it is not a file: nothing to open in the viewer,
 * nothing to download. Its card links the pull request, where it is reviewed.
 */
export interface RepositoryFileChange {
  path: string;
  status: "added" | "removed" | "modified" | "renamed";
}

export interface RepositoryAttachment {
  repo: string;
  branch: string;
  base?: string;
  commits?: number;
  added?: number;
  changed?: number;
  removed?: number;
  files: RepositoryFileChange[];
  pullRequest?: { number: number; url: string; state: string; title?: string };
  /** Pushed straight to the repository's default branch: there is no pull request. */
  direct?: boolean;
  /** Why the pull request could not be opened, in words for the person. */
  problem?: string;
}

export function isRepositoryAttachment(value: unknown): boolean {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value)
    && String((value as Record<string, unknown>).type || "").trim().toLowerCase() === "repository";
}

function count(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.round(value) : undefined;
}

function httpsUrl(value: unknown): string {
  const text = typeof value === "string" ? value.trim() : "";
  try {
    return text && new URL(text).protocol === "https:" ? text : "";
  } catch {
    return "";
  }
}

function fileStatus(value: unknown): RepositoryFileChange["status"] {
  const status = String(value || "").trim().toLowerCase();
  return status === "added" || status === "removed" || status === "renamed" ? status : "modified";
}

export function repositoryFromAttachment(value: unknown): RepositoryAttachment | undefined {
  if (!isRepositoryAttachment(value)) return undefined;
  const record = value as Record<string, unknown>;
  const repo = String(record.repo || record.name || "").trim();
  const branch = String(record.branch || "").trim();
  if (!repo || !branch) return undefined;
  const request = record.pull_request && typeof record.pull_request === "object" && !Array.isArray(record.pull_request)
    ? record.pull_request as Record<string, unknown>
    : undefined;
  const url = httpsUrl(request?.url);
  const number = count(request?.number);
  const files = Array.isArray(record.files)
    ? record.files.flatMap((item) => {
        const path = item && typeof item === "object" ? String((item as Record<string, unknown>).path || "").trim() : "";
        return path ? [{ path, status: fileStatus((item as Record<string, unknown>).status) }] : [];
      })
    : [];
  const base = String(record.base || "").trim();
  const problem = String(record.problem || "").trim();
  const title = String(request?.title || "").trim();
  return {
    repo,
    branch,
    ...(base ? { base } : {}),
    ...(count(record.commits) ? { commits: count(record.commits) } : {}),
    ...(count(record.added) ? { added: count(record.added) } : {}),
    ...(count(record.changed) ? { changed: count(record.changed) } : {}),
    ...(count(record.removed) ? { removed: count(record.removed) } : {}),
    files,
    ...(url && number
      ? { pullRequest: { number, url, state: String(request?.state || "open").trim().toLowerCase() || "open", ...(title ? { title } : {}) } }
      : {}),
    ...(record.direct === true ? { direct: true } : {}),
    ...(problem ? { problem } : {}),
  };
}

/** Where a person looks at the branch when no pull request is open: its commits. */
export function repositoryBranchUrl(repository: RepositoryAttachment): string {
  const branch = repository.branch.split("/").map(encodeURIComponent).join("/");
  return `https://github.com/${repository.repo}/commits/${branch}`;
}
