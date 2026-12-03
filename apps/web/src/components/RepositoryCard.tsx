import { GitBranch, GitPullRequest } from "lucide-react";
import { t } from "../lib/i18n";
import { repositoryBranchUrl, type RepositoryAttachment } from "../lib/repositoryAttachments";
import { IconEdit, IconExternalLink, IconPlus, IconTrash } from "./icons";
import Card from "./ui/Card";
import IconTile from "./ui/IconTile";

function countLine(key: string, count: number | undefined) {
  if (!count) return null;
  return t(count === 1 ? `component.repository_card.${key}_one` : `component.repository_card.${key}`, { count });
}

/**
 * Work an agent did in a git repository: the repository and the branch it
 * pushed, what changed, and the pull request when the work is in one. A push
 * to a branch that already existed (the default one included) has none and
 * says so. Nothing here opens in Manor: the links lead to the repository.
 */
export default function RepositoryCard({ repository }: { repository: RepositoryAttachment }) {
  const request = repository.pullRequest;
  const lines = [
    { key: "changed", icon: <IconEdit size={13} />, text: countLine("changed", repository.changed) },
    { key: "added", icon: <IconPlus size={13} />, text: countLine("added", repository.added) },
    { key: "removed", icon: <IconTrash size={13} />, text: countLine("removed", repository.removed) },
  ].filter((line) => line.text);
  const requestState = request
    ? t(`component.repository_card.state_${request.state === "merged" || request.state === "closed" ? request.state : "open"}`)
    : "";

  return (
    <Card minHeight={0} hoverable={false} borderColor="transparent" className="project-card repository-card">
      <div className="project-card__head">
        <IconTile size={34} title={t("component.repository_card.label")}>
          <GitBranch size={17} aria-hidden="true" />
        </IconTile>
        <div className="project-card__meta">
          <span className="project-card__name" title={repository.repo}>{repository.repo}</span>
          <span className="project-card__detail">
            {t("component.repository_card.detail", { branch: repository.branch })}
          </span>
        </div>
      </div>
      <ul className="project-card__files repository-card__lines">
        {lines.map((line) => (
          <li key={line.key} className="repository-card__line">{line.icon}<span>{line.text}</span></li>
        ))}
        {request && (
          <li className="repository-card__line">
            <GitPullRequest size={13} aria-hidden="true" />
            <span>{t("component.repository_card.pull_request", { number: request.number })} · {requestState}</span>
          </li>
        )}
        {!request && !repository.problem && (
          <li className="repository-card__line">
            <GitBranch size={13} aria-hidden="true" />
            <span>{t(repository.direct ? "component.repository_card.pushed_direct" : "component.repository_card.pushed_branch")}</span>
          </li>
        )}
        {repository.problem && <li className="repository-card__problem">{repository.problem}</li>}
      </ul>
      <div className="project-card__actions">
        {request ? (
          <>
            <a className="published-site-card__open" href={`${request.url}/files`} target="_blank" rel="noopener noreferrer">
              {t("component.repository_card.view_changes")}
            </a>
            <a className="published-site-card__open repository-card__primary" href={request.url} target="_blank"
              rel="noopener noreferrer" aria-label={t("component.repository_card.open_pull_request_label", { number: request.number, repo: repository.repo })}>
              {t("component.repository_card.open_pull_request")}
              <IconExternalLink size={12} />
            </a>
          </>
        ) : (
          <a className="published-site-card__open" href={repositoryBranchUrl(repository)} target="_blank" rel="noopener noreferrer">
            {t("component.repository_card.view_commits")}
            <IconExternalLink size={12} />
          </a>
        )}
      </div>
    </Card>
  );
}

/** Every repository a reply worked in, above its files. */
export function RepositoryCards({ repositories }: { repositories: RepositoryAttachment[] }) {
  if (!repositories.length) return null;
  return (
    <section className="project-cards" aria-label={t("component.repository_card.label")}>
      {repositories.map((repository) => (
        <RepositoryCard key={`${repository.repo}@${repository.branch}`} repository={repository} />
      ))}
    </section>
  );
}
