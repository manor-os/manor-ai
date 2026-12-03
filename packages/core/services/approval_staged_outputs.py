"""Files a tool makes while the approval to keep them is pending.

A call that creates Workspace files and needs approval runs first, so the
approval card shows what it made instead of names of files that do not exist
yet. Until the call is approved, every Document the run creates is held back:
it is trashed under a marker naming the approval (``trashed_by =
"approval:<id>"``), so no listing, search, App or Trash shows it, and a later
write to its path does not revive it. Approving reveals the Documents;
rejecting or abandoning the approval deletes them together with every file the
run created.

The run is scoped by :func:`staged_outputs_scope`. Inside it,
``create_document`` holds each new row (:func:`hold_new_document`) and the
entity filesystem reports each file it creates (:func:`record_staged_write`).
"""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import select

logger = logging.getLogger(__name__)

PENDING_APPROVAL_MARKER_PREFIX = "approval:"


@dataclass
class StagedOutputScope:
    approval_id: str
    entity_id: str
    document_ids: list[str] = field(default_factory=list)
    # Entity-relative paths of files the run created (not files it replaced).
    created_paths: list[str] = field(default_factory=list)


_SCOPE: ContextVar[StagedOutputScope | None] = ContextVar("approval_staged_outputs", default=None)


def pending_approval_marker(approval_id: str) -> str:
    return f"{PENDING_APPROVAL_MARKER_PREFIX}{approval_id}"


def pending_approval_id(document: Any) -> str | None:
    """The approval a held Document waits for; ``None`` for any other row."""
    marker = str(getattr(document, "trashed_by", "") or "")
    if not getattr(document, "is_trashed", False) or not marker.startswith(PENDING_APPROVAL_MARKER_PREFIX):
        return None
    return marker[len(PENDING_APPROVAL_MARKER_PREFIX):] or None


def not_pending_approval_clause(document_model: Any):
    """SQL: the row is not held for an approval (Trash lists and empties only these)."""
    from sqlalchemy import or_

    return or_(
        document_model.trashed_by.is_(None),
        ~document_model.trashed_by.startswith(PENDING_APPROVAL_MARKER_PREFIX),
    )


def current_staged_outputs_scope() -> StagedOutputScope | None:
    return _SCOPE.get()


# The approved retry of a staged call is checked against the call that was
# approved. Its own held files already sit at their final paths; to every
# create-or-modify and file-naming check they must look as they did when the
# call was approved — missing — or the retry would name other files.
_RETRY_HELD_PATHS: ContextVar[frozenset[str]] = ContextVar("approval_staged_retry_paths", default=frozenset())


@contextmanager
def held_outputs_count_as_missing(entity_root: str, rel_paths: list[str] | tuple[str, ...]) -> Iterator[None]:
    held = frozenset(os.path.realpath(os.path.join(entity_root, str(path).lstrip("/"))) for path in rel_paths if path)
    token = _RETRY_HELD_PATHS.set(held)
    try:
        yield
    finally:
        _RETRY_HELD_PATHS.reset(token)


def path_exists_unless_held(path: str, *, follow_symlinks: bool = True) -> bool:
    """``os.path.exists`` (``lexists`` without following), except a retry's own held outputs."""
    exists = os.path.exists(path) if follow_symlinks else os.path.lexists(path)
    held = _RETRY_HELD_PATHS.get()
    return exists and not (held and os.path.realpath(path) in held)


@contextmanager
def staged_outputs_scope(*, approval_id: str, entity_id: str) -> Iterator[StagedOutputScope]:
    if _SCOPE.get() is not None:
        raise RuntimeError("A staged run cannot start inside another staged run")
    scope = StagedOutputScope(approval_id=str(approval_id), entity_id=str(entity_id))
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def hold_new_document(document: Any) -> bool:
    """Hold a Document created inside a staged run until its approval decides."""
    scope = _SCOPE.get()
    if scope is None or str(getattr(document, "entity_id", "") or "") != scope.entity_id:
        return False
    document.is_trashed = True
    document.trashed_at = datetime.now(timezone.utc)
    document.trashed_by = pending_approval_marker(scope.approval_id)
    scope.document_ids.append(str(document.id))
    return True


def record_staged_write(entity_id: str, rel_path: str) -> None:
    """The entity filesystem created ``rel_path`` (it did not exist before)."""
    scope = _SCOPE.get()
    if scope is None or str(entity_id) != scope.entity_id:
        return
    path = str(rel_path or "").replace("\\", "/").lstrip("/")
    if path and path not in scope.created_paths:
        scope.created_paths.append(path)


async def held_documents(db, *, entity_id: str, approval_id: str) -> list[Any]:
    from packages.core.models.document import Document

    return list((await db.execute(
        select(Document).where(
            Document.entity_id == entity_id,
            Document.is_trashed.is_(True),
            Document.trashed_by == pending_approval_marker(approval_id),
        ).order_by(Document.created_at, Document.id)
    )).scalars().all())


async def reviewable_pending_document(db, *, document_id: str, entity_id: str, user_id: str | None) -> Any | None:
    """A held Document, for a person who may decide its open approval (they review it there)."""
    from packages.core.constants.approvals import ApprovalStatus
    from packages.core.models.document import Document
    from packages.core.models.hitl_request import HitlRequest
    from packages.core.services.runtime_authorization import authorize_hitl_resolution

    if not user_id:
        return None
    document = (await db.execute(
        select(Document).where(Document.id == document_id, Document.entity_id == entity_id)
    )).scalar_one_or_none()
    approval_id = pending_approval_id(document) if document is not None else None
    if approval_id is None:
        return None
    request = await db.get(HitlRequest, approval_id)
    if (
        request is None or request.entity_id != entity_id
        or request.status != ApprovalStatus.PENDING.value
    ):
        return None
    authority = await authorize_hitl_resolution(db, request=request, by_user_id=user_id)
    return document if authority.allowed else None


async def reveal_staged_documents(db, *, entity_id: str, approval_id: str) -> list[Any]:
    """The approval was granted and consumed: the held Documents become ordinary files."""
    from packages.core.services.event_emitter import emit_in_session
    from packages.core.services.tool_cache_version import bump_tool_cache_version

    documents = await held_documents(db, entity_id=entity_id, approval_id=approval_id)
    for document in documents:
        document.is_trashed = False
        document.trashed_at = None
        document.trashed_by = None
    await db.flush()
    for document in documents:
        # create_document skipped this while the row was held.
        await emit_in_session(
            db, entity_id, "document.uploaded", source="document_service",
            payload={"document_id": document.id, "name": document.name},
            deliver_after_commit=True,
        )
    if documents:
        await bump_tool_cache_version(entity_id, "documents")
    return documents


async def discard_staged_outputs(
    db, *, entity_id: str, approval_id: str, created_paths: list[str] | tuple[str, ...] = (),
) -> int:
    """Delete what an unapproved run made: its held Documents and every file it created."""
    from packages.core.services.document_service import delete_document

    documents = await held_documents(db, entity_id=entity_id, approval_id=approval_id)
    paths = list(dict.fromkeys(
        [str(path) for path in created_paths if path]
        + [str(document.fs_path) for document in documents if document.fs_path]
    ))
    for document in documents:
        await delete_document(db, document.id, entity_id, include_trashed=True)
    await db.flush()
    _unlink_created_files(entity_id, paths)
    return len(documents)


STAGED_OUTPUTS_CONTEXT_KEY = "staged_outputs"


def staged_outputs_of(request: Any) -> dict | None:
    staged = (getattr(request, "context", None) or {}).get(STAGED_OUTPUTS_CONTEXT_KEY)
    return staged if isinstance(staged, dict) else None


def _mark_staged(request: Any, status: str) -> None:
    context = dict(request.context or {})
    context[STAGED_OUTPUTS_CONTEXT_KEY] = {**(staged_outputs_of(request) or {}), "status": status}
    request.context = context


async def settle_staged_outputs(db, request: Any) -> str | None:
    """Keep or delete a decided approval's held files; ``None`` while it is undecided.

    The approved retry reveals the files itself. This settles every other end:
    a refusal, an expiry, a cancelled turn — and an approval spent by a retry
    that stopped before it revealed them.
    """
    from packages.core.constants.approvals import ApprovalStatus

    staged = staged_outputs_of(request)
    if staged is None or staged.get("status") not in {"staged", "running"}:
        return None
    if request.status in {ApprovalStatus.PENDING.value, ApprovalStatus.GRANTED.value}:
        return None
    if request.status == ApprovalStatus.CONSUMED.value and staged.get("status") == "staged":
        await reveal_staged_documents(db, entity_id=request.entity_id, approval_id=request.id)
        _mark_staged(request, "kept")
        return "kept"
    await discard_staged_outputs(
        db, entity_id=request.entity_id, approval_id=request.id,
        created_paths=list(staged.get("created_paths") or []),
    )
    _mark_staged(request, "discarded")
    return "discarded"


async def settle_abandoned_staged_outputs(db, *, limit: int = 100) -> int:
    """Sweep: settle held files whose approval was decided without settling them."""
    from sqlalchemy import func

    from packages.core.models.document import Document
    from packages.core.models.hitl_request import HitlRequest

    markers = list((await db.execute(
        select(Document.entity_id, Document.trashed_by)
        .where(Document.is_trashed.is_(True), Document.trashed_by.startswith(PENDING_APPROVAL_MARKER_PREFIX))
        .group_by(Document.entity_id, Document.trashed_by)
        .order_by(func.min(Document.trashed_at))
        .limit(limit)
    )).all())
    settled = 0
    for entity_id, marker in markers:
        approval_id = str(marker)[len(PENDING_APPROVAL_MARKER_PREFIX):]
        request = await db.get(HitlRequest, approval_id, with_for_update=True)
        if request is None or request.entity_id != entity_id:
            # The approval is gone: nothing can ever keep these files.
            await discard_staged_outputs(db, entity_id=entity_id, approval_id=approval_id)
            settled += 1
            continue
        if await settle_staged_outputs(db, request) is not None:
            settled += 1
    return settled


def _unlink_created_files(entity_id: str, paths: list[str]) -> None:
    from packages.core.services.entity_fs import EntityFilesystemError, unlink_entity_file_entry

    for path in paths:
        try:
            unlink_entity_file_entry(entity_id, path)
        except (EntityFilesystemError, OSError):
            logger.warning("Could not remove unapproved output %s for entity %s", path, entity_id, exc_info=True)
