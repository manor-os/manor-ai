import { useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { preserveReturnToInHistory } from "../lib/chatRouteReferences";
import { findDocumentIdByPath } from "../lib/documentByPath";
import { fileReferenceHref, generatedFileOpenReference } from "../lib/fileReferences";
import { t } from "../lib/i18n";
import {
  pathInProject,
  projectPageAmong,
  type ProjectFileChange,
  type ProjectGroup,
  type ProjectRef,
} from "../lib/projectAttachments";
import { IconEdit, IconFolder, IconPlus } from "./icons";
import SitePublishAction from "./SitePublishAction";
import Button from "./ui/Button";
import Card from "./ui/Card";
import IconTile from "./ui/IconTile";

/** What the card needs of a file: its name and where it opens. */
export type ProjectCardFile = {
  key: string;
  name: string;
  document_id?: string;
  openUrl?: string;
  fsPath?: string;
  url?: string;
  project?: ProjectRef;
  change?: ProjectFileChange;
};

const SHOWN_FILES = 6;

function openAddress(file: ProjectCardFile): string {
  if (file.document_id) return `/viewer/${encodeURIComponent(file.document_id)}`;
  const reference = generatedFileOpenReference({ ...file, open_url: file.openUrl, fs_path: file.fsPath });
  return reference ? fileReferenceHref(reference) : "";
}

/**
 * A code project a reply made or changed: its name, how many files it holds,
 * which of them this reply added or changed, Open, and Publish. Shown in
 * place of one loose file card per file.
 */
export default function ProjectCard({
  group,
  returnTo,
}: {
  group: ProjectGroup<ProjectCardFile>;
  returnTo?: string;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const currentReturnTo = returnTo || `${location.pathname}${location.search}${location.hash}`;
  const { project, files } = group;
  const [opening, setOpening] = useState(false);
  const named = files.map((file) => ({ file, path: pathInProject(project, file.fsPath, file.name) }));
  const first = named[0];
  const open = (file: ProjectCardFile) => {
    const address = openAddress(file);
    if (!address) return;
    preserveReturnToInHistory(currentReturnTo);
    navigate(address, { state: { returnTo: currentReturnTo, chatReturnTo: currentReturnTo } });
  };
  // Open is the project, not one of its files: its page in the editor, where
  // every file of the project is listed beside it. It used to open the first
  // file the reply touched, which for a reply that added screenshots was a picture.
  const openProject = async () => {
    let documentId = projectPageAmong(project, named)?.document_id;
    if (!documentId && project.entry) {
      setOpening(true);
      try {
        documentId = (await findDocumentIdByPath(`${project.rootPath}/${project.entry}`)) || undefined;
      } finally {
        setOpening(false);
      }
    }
    if (!documentId) {
      if (first) open(first.file);
      return;
    }
    preserveReturnToInHistory(currentReturnTo);
    navigate(`/editor/${encodeURIComponent(documentId)}`, {
      state: { returnTo: currentReturnTo, chatReturnTo: currentReturnTo, projectRoot: project.rootPath },
    });
  };
  const count = project.fileCount ?? files.length;
  const hidden = named.length - SHOWN_FILES;

  return (
    <Card minHeight={0} hoverable={false} borderColor="transparent" className="project-card">
      <div className="project-card__head">
        <IconTile size={34} title={t("component.project_card.label")}>
          <IconFolder size={17} />
        </IconTile>
        <div className="project-card__meta">
          <span className="project-card__name" title={project.name}>{project.name}</span>
          <span className="project-card__detail">
            {t(count === 1 ? "component.project_card.detail_one" : "component.project_card.detail", { count })}
          </span>
        </div>
      </div>
      <ul className="project-card__files">
        {named.slice(0, SHOWN_FILES).map(({ file, path }) => (
          <li key={file.key}>
            <button type="button" className="project-card__file" onClick={() => open(file)}
              disabled={!openAddress(file)} title={path}>
              {file.change === "updated" ? <IconEdit size={13} /> : <IconPlus size={13} />}
              <span className="project-card__file-name">{path}</span>
              <span className="project-card__file-change">
                {t(file.change === "updated" ? "component.project_card.changed" : "component.project_card.added")}
              </span>
            </button>
          </li>
        ))}
        {hidden > 0 && (
          <li className="project-card__more">{t("component.project_card.more_files", { count: hidden })}</li>
        )}
      </ul>
      <div className="project-card__actions">
        <Button size="sm" variant="outline" onClick={() => { void openProject(); }}
          disabled={opening || (!project.entry && (!first || !openAddress(first.file)))}>
          {t("component.project_card.open")}
        </Button>
        <SitePublishAction doc={null} path={project.rootPath} name={project.name} labelled />
      </div>
    </Card>
  );
}

/** Every project a reply made or changed, above its other files. */
export function ProjectCards({
  projects,
  returnTo,
}: {
  projects: ProjectGroup<ProjectCardFile>[];
  returnTo?: string;
}) {
  if (!projects.length) return null;
  return (
    <section className="project-cards" aria-label={t("component.project_card.label")}>
      {projects.map((group) => <ProjectCard key={group.project.projectId} group={group} returnTo={returnTo} />)}
    </section>
  );
}
