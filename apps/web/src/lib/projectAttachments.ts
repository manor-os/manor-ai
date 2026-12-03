/**
 * Files of a code project attached to a chat reply.
 *
 * A producer that keeps its files in one project names it on every file
 * attachment (packages/core/services/chat_artifacts.py):
 * `project: { project_id, name, root_path, file_count?, entry? }` and
 * `change: "added" | "updated"`. Each stays an ordinary file attachment, so a
 * client that knows nothing of projects still opens it; here the files of one
 * project are shown as one card.
 */
export interface ProjectRef {
  projectId: string;
  name: string;
  rootPath: string;
  fileCount?: number;
  /** The project's own page, relative to its folder. */
  entry?: string;
}

export type ProjectFileChange = "added" | "updated";

export function projectRefFromAttachment(value: unknown): ProjectRef | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const raw = (value as Record<string, unknown>).project;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const record = raw as Record<string, unknown>;
  const projectId = String(record.project_id || record.projectId || "").trim();
  const rootPath = String(record.root_path || record.rootPath || "").trim().replace(/^\/+|\/+$/g, "");
  if (!projectId || !rootPath) return undefined;
  const count = record.file_count ?? record.fileCount;
  const entry = String(record.entry || "").trim();
  return {
    projectId,
    name: String(record.name || "").trim() || rootPath.split("/").pop() || rootPath,
    rootPath,
    ...(typeof count === "number" && Number.isFinite(count) && count >= 0 ? { fileCount: count } : {}),
    ...(entry ? { entry } : {}),
  };
}

export function projectFileChange(value: unknown): ProjectFileChange | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const change = String((value as Record<string, unknown>).change || "").trim().toLowerCase();
  return change === "added" || change === "updated" ? change : undefined;
}

export interface ProjectGroup<T> {
  project: ProjectRef;
  files: T[];
}

/** Files grouped by project, in first-seen order; files of no project are left out. */
export function groupByProject<T extends { project?: ProjectRef }>(files: T[]): ProjectGroup<T>[] {
  const groups = new Map<string, ProjectGroup<T>>();
  for (const file of files) {
    if (!file.project) continue;
    const group = groups.get(file.project.projectId);
    if (group) {
      group.files.push(file);
      // The latest call knows the project best (its name, how many files it holds now).
      group.project = file.project;
    } else {
      groups.set(file.project.projectId, { project: file.project, files: [file] });
    }
  }
  return [...groups.values()];
}

/**
 * The page a project opens with, among the files a reply touched: the
 * project's own page, else the page nearest its top folder. Undefined when
 * the reply touched no page; the project's own page is then looked up.
 */
export function projectPageAmong<T>(project: ProjectRef, files: { file: T; path: string }[]): T | undefined {
  const pages = files.filter((item) => /\.html?$/i.test(item.path));
  const own = pages.find((item) => item.path === project.entry);
  if (own) return own.file;
  const depth = (path: string) => path.split("/").length;
  return pages.reduce<{ file: T; path: string } | undefined>(
    (nearest, item) => (!nearest || depth(item.path) < depth(nearest.path) ? item : nearest), undefined,
  )?.file;
}

/** A file's path inside its project, or its name when the address is unknown. */
export function pathInProject(project: ProjectRef, fsPath: string | undefined, name: string): string {
  const path = String(fsPath || "").replace(/^\/+/, "");
  const prefix = `${project.rootPath}/`;
  return path.startsWith(prefix) ? path.slice(prefix.length) : name;
}
