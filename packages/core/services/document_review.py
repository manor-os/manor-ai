"""A person's verdict on a file, kept on the file so every listing can show it.

``Document.metadata.artifact`` carries ``review`` (the latest verdict and up to
five earlier ones), ``supersedes`` (files this one replaced) and
``superseded_by`` / ``superseded_by_name`` (the file that replaced it). A
verdict holds for the content it was given on: ``content_sha256`` is compared
with the file's current hash when the badge is rendered. That check only runs
when both hashes are known; ``content_sha256`` is often unset.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Iterable

from sqlalchemy import or_, select

from packages.core.models.document import Document
from packages.core.models.runtime_learning import RuntimeEvidence
from packages.core.services.document_metadata import merge_document_metadata, metadata_artifact
from packages.core.services.tool_cache_version import bump_tool_cache_version

logger = logging.getLogger(__name__)
REVIEW_STATUSES = ("accepted", "rejected")
# Only a person's decision: an agent's own completion check is not a verdict.
# ``api`` is a verdict given through the documents route, outside a chat turn.
REVIEW_SOURCES = ("approval", "workflow_review", "chat", "api")
EVIDENCE_TYPE = "document_review"
_HISTORY = 5
_BADGE_PATHS = 200
_VERDICT_ROWS = 50


class DocumentReviewRefused(ValueError):
    """The verdict cannot be recorded; the message says why."""


def document_ids_in(value: Any) -> list[str]:
    """Every ``document_id`` in a nested review payload, in order, once."""
    found: list[str] = []
    if isinstance(value, dict):
        if isinstance(value.get("document_id"), str) and value["document_id"].strip():
            found.append(value["document_id"].strip())
        for item in value.values():
            found.extend(document_ids_in(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(document_ids_in(item))
    return list(dict.fromkeys(found))


def review_badge(metadata: dict | None, current_sha256: str | None = None) -> str | None:
    """One line for tool results, or None when the file has no verdict or replacement."""
    artifact = metadata_artifact(metadata)
    review = artifact.get("review") if isinstance(artifact.get("review"), dict) else None
    replaced_by = artifact.get("superseded_by")
    if not review and not replaced_by:
        return None
    parts: list[str] = []
    if review:
        given_on = review.get("content_sha256")
        # A verdict whose content_sha256 is unknown (either side) is never marked stale.
        stale = bool(current_sha256 and given_on and given_on != current_sha256)
        parts.append(str(review.get("status")) + (" (for an earlier version)" if stale else ""))
        parts.append(str(review.get("decided_at") or "")[:10])
        parts.append(str(review.get("reason") or ""))
    if replaced_by:
        name = artifact.get("superseded_by_name")
        parts.append(f"superseded by {name} ({replaced_by})" if name else f"superseded by {replaced_by}")
    return " · ".join(part for part in parts if part)


async def _may_review(db, document: Document, user_id: str) -> bool:
    from packages.core.models.user import User
    from packages.core.services.document_access import document_workspace_ids, user_can_edit_document
    from packages.core.services.workspace_access import user_can_write_workspace_id

    user = await db.get(User, user_id)
    if user is None:
        return False
    if await user_can_edit_document(db, document, user=user):
        return True
    for workspace_id in await document_workspace_ids(db, document):
        if await user_can_write_workspace_id(
            db, workspace_id=workspace_id, entity_id=document.entity_id, user_id=user.id,
            # An external collaborator's role belongs to their own entity.
            role=user.role if user.entity_id == document.entity_id else None,
        ):
            return True
    return False


async def record_document_review(
    db, *, entity_id: str, document_ids: Iterable[str], status: str, actor_id: str,
    source_kind: str, source_id: str | None = None, reason: str = "",
    supersedes: Iterable[str] = (), check_access: bool | str = True, skip_missing: bool = False,
    decided_at: str | None = None,
) -> list[dict]:
    """Write one verdict on each file and link the files it replaced. Flushes, never commits.

    ``check_access=True`` refuses when the decider cannot edit a file.
    ``check_access="filter"`` drops those files instead: an approval card or a
    workflow review authorizes the decision, but its file ids come from
    agent-written review material, so they may name files the decider cannot
    edit. ``check_access=False`` skips the check. ``skip_missing`` drops files
    that were trashed or never existed instead of refusing. ``decided_at`` keeps
    the time of a decision made earlier; it defaults to now.
    """
    status, reason = str(status or "").strip(), " ".join(str(reason or "").split())
    if status not in REVIEW_STATUSES:
        raise DocumentReviewRefused("status must be accepted or rejected.")
    if status == "rejected" and not reason:
        raise DocumentReviewRefused("Say why the file was rejected.")
    if source_kind not in REVIEW_SOURCES:
        raise DocumentReviewRefused(f"Unknown review source {source_kind!r}.")
    if isinstance(document_ids, str):
        document_ids = [document_ids]
    if isinstance(supersedes, str):
        supersedes = [supersedes]
    ids = list(dict.fromkeys(i for i in document_ids if i))
    replaced = [i for i in dict.fromkeys(supersedes) if i and i not in ids]
    if replaced and len(ids) != 1:
        raise DocumentReviewRefused("Name exactly one new file when it replaces others.")
    if replaced and status != "accepted":
        raise DocumentReviewRefused("Only a file you accept can replace other files.")
    rows = {doc.id: doc for doc in (await db.scalars(select(Document).where(
        Document.id.in_(ids + replaced), Document.entity_id == entity_id,
        Document.is_trashed == False,  # noqa: E712
    ).order_by(Document.id).with_for_update().execution_options(populate_existing=True))).all()}
    missing = [i for i in ids + replaced if i not in rows]
    if missing and not skip_missing:
        raise DocumentReviewRefused(f"File not found: {', '.join(missing)}.")
    ids, replaced = [i for i in ids if i in rows], [i for i in replaced if i in rows]
    if check_access == "filter":
        allowed = {doc_id for doc_id in ids + replaced if await _may_review(db, rows[doc_id], actor_id)}
        ids, replaced = [i for i in ids if i in allowed], [i for i in replaced if i in allowed]
    if not ids:
        return []
    if check_access and check_access != "filter":
        for doc in rows.values():
            if not await _may_review(db, doc, actor_id):
                raise DocumentReviewRefused(f"You cannot review {doc.name}.")
    from packages.core.services.document_access import document_workspace_ids

    if replaced:
        new_doc = rows[ids[0]]
        new_owner = new_doc.owner_id or new_doc.created_by
        scope = await document_workspace_ids(db, new_doc)
        for doc_id in replaced:
            other = await document_workspace_ids(db, rows[doc_id])
            if not scope and not other:
                # Two legacy rows with no owner are not the same person's files.
                old_owner = rows[doc_id].owner_id or rows[doc_id].created_by
                if not new_owner or not old_owner or old_owner != new_owner:
                    raise DocumentReviewRefused(f"{rows[doc_id].name} belongs to someone else.")
            elif not scope & other:
                raise DocumentReviewRefused(f"{rows[doc_id].name} belongs to a different Workspace.")
    now = decided_at or datetime.now(UTC).isoformat()
    source = {"kind": source_kind, **({"id": source_id} if source_id else {})}
    for doc_id in ids:
        doc = rows[doc_id]
        artifact = metadata_artifact(doc.metadata_)
        previous = artifact.get("review") if isinstance(artifact.get("review"), dict) else None
        history = []
        if previous:
            earlier = {key: previous.get(key) for key in ("status", "reason", "decided_by", "decided_at", "source")}
            history = [earlier, *(previous.get("history") or [])][:_HISTORY]
        update: dict[str, Any] = {"review": {
            "status": status, "reason": reason, "decided_by": actor_id, "decided_at": now,
            "source": source, "content_sha256": doc.content_sha256, "history": history,
        }}
        if replaced:
            update["supersedes"] = sorted({*(artifact.get("supersedes") or []), *replaced})
        doc.metadata_ = merge_document_metadata(doc.metadata_, artifact=update)
    # A file replaced again leaves the list of the file that replaced it before.
    earlier = {doc_id: before for doc_id in replaced
               if (before := metadata_artifact(rows[doc_id].metadata_).get("superseded_by"))
               and before != ids[0]}
    if earlier:
        replacers = {doc.id: doc for doc in (await db.scalars(select(Document).where(
            Document.id.in_(sorted(set(earlier.values()))), Document.entity_id == entity_id,
        ).order_by(Document.id).with_for_update())).all()}
        for doc_id, before in earlier.items():
            if before in replacers:
                artifact = metadata_artifact(replacers[before].metadata_)
                remaining = [i for i in artifact.get("supersedes") or [] if i != doc_id]
                meta = dict(replacers[before].metadata_ or {})
                meta["artifact"] = {key: value for key, value in artifact.items() if key != "supersedes"}
                if remaining:
                    meta["artifact"]["supersedes"] = remaining
                replacers[before].metadata_ = meta
    for doc_id in replaced:
        rows[doc_id].metadata_ = merge_document_metadata(rows[doc_id].metadata_, artifact={
            "superseded_by": ids[0], "superseded_by_name": rows[ids[0]].name,
        })
    # The Workspace prompt lists its recent verdicts from these rows; personal files have none.
    workspaces = sorted(await document_workspace_ids(db, rows[ids[0]]))
    db.add(RuntimeEvidence(
        entity_id=entity_id, workspace_id=workspaces[0] if workspaces else None,
        user_id=actor_id, evidence_type=EVIDENCE_TYPE, source=source_kind,
        status="succeeded", summary=f"{status} {len(ids)} file(s)",
        details={"document_ids": ids, "supersedes": replaced, "status": status, "reason": reason, "source": source},
    ))
    await db.flush()
    # Cached search/list/artifact results carry the badge.
    await bump_tool_cache_version(entity_id, "documents")
    return [{"document_id": i, "review": review_badge(rows[i].metadata_, rows[i].content_sha256)} for i in ids]


async def recent_workspace_verdicts(db, *, entity_id: str, workspace_id: str, limit: int = 8) -> list[str]:
    """The newest reviewed files of one Workspace, one line each with the file's current badge."""
    details = (await db.scalars(select(RuntimeEvidence.details).where(
        RuntimeEvidence.entity_id == entity_id, RuntimeEvidence.workspace_id == workspace_id,
        RuntimeEvidence.evidence_type == EVIDENCE_TYPE,
    ).order_by(RuntimeEvidence.created_at.desc(), RuntimeEvidence.id.desc()).limit(_VERDICT_ROWS))).all()
    ids: list[str] = []
    for detail in details:
        for doc_id in (detail or {}).get("document_ids") or []:
            if isinstance(doc_id, str) and doc_id not in ids and len(ids) < limit:
                ids.append(doc_id)
    if not ids:
        return []
    docs = {doc.id: doc for doc in (await db.scalars(select(Document).where(
        Document.id.in_(ids), Document.entity_id == entity_id,
    ))).all()}
    lines = []
    for doc_id in ids:
        doc = docs.get(doc_id)
        badge = review_badge(doc.metadata_, doc.content_sha256) if doc else None
        if badge:
            lines.append(f"{doc.name} ({doc.id}): {badge}" + (" · in the trash" if doc.is_trashed else ""))
    return lines


async def review_badges_by_path(entity_id: str, paths: Iterable[Any]) -> dict[str, str]:
    """Badges for the listed files that have one, in one query."""
    from packages.core.database import async_session

    wanted = [p for p in dict.fromkeys(p for p in paths if isinstance(p, str) and p)][:_BADGE_PATHS]
    if not wanted:
        return {}
    artifact = Document.metadata_["artifact"]
    async with async_session() as db:
        rows = (await db.execute(select(Document.fs_path, Document.metadata_, Document.content_sha256).where(
            Document.entity_id == entity_id, Document.fs_path.in_(wanted),
            Document.is_trashed == False,  # noqa: E712
            or_(artifact.has_key("review"), artifact.has_key("superseded_by")),
        ))).all()
    return {path: badge for path, meta, sha in rows if (badge := review_badge(meta, sha))}
