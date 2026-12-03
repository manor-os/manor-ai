"""Cleanup for work files that tools leave in Knowledge.

Some media tools register every output as a Document so the next step can read
it: one loudness pass per narration take, a narration timeline, QA frames.
Most of them are never used again. This permanently deletes such a Document
and its file once it is older than the retention period, unless something
still refers to it.

A file is kept when any of these holds:

- it was made outside a Workspace run (a plain chat that asked for the file);
- its Task has not finished;
- it was delivered to a client;
- a project's state, its Task's output, or a JSON file in the same Workspace
  names it by id or path (an edit recipe names the audio a finished video is
  rebuilt from).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import asyncio
import json
import logging
import os
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models.document import Document
from packages.core.services.generated_artifact_service import DISPOSABLE_WORK_TOOLS

logger = logging.getLogger(__name__)

_MAX_REFERENCE_FILE_BYTES = 5 * 1024 * 1024
_MAX_REFERENCE_TEXT_CHARS = 200 * 1024 * 1024
_SKIPPED_DIR_NAMES = frozenset({"node_modules", "site-packages", "venv", "__pycache__"})


class ReferenceScanTooLarge(RuntimeError):
    """The files that may name a work file are too many to read; nothing is deleted."""

_MAX_SAMPLE_PATHS = 20


@dataclass
class WorkArtifactCleanupReport:
    entities_scanned: int = 0
    candidates: int = 0
    deleted: int = 0
    kept_referenced: int = 0
    kept_unfinished: int = 0
    files_cleaned: int = 0
    files_failed: int = 0
    dry_run: bool = False
    sample_paths: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "entities_scanned": self.entities_scanned,
            "candidates": self.candidates,
            "deleted": self.deleted,
            "kept_referenced": self.kept_referenced,
            "kept_unfinished": self.kept_unfinished,
            "files_cleaned": self.files_cleaned,
            "files_failed": self.files_failed,
            "dry_run": self.dry_run,
            "sample_paths": self.sample_paths,
            "errors": self.errors,
        }


def _origin(column: str):
    return Document.metadata_["origin"][column].astext


def _candidate_conditions(cutoff: datetime) -> list:
    delivered = Document.metadata_["artifact"]["delivered"].astext
    role = Document.metadata_["artifact"]["role"].astext
    return [
        Document.source == "ai_generated",
        Document.is_trashed.is_(False),
        _origin("tool_name").in_(sorted(DISPOSABLE_WORK_TOOLS)),
        or_(_origin("workspace_id").isnot(None), _origin("task_id").isnot(None)),
        func.coalesce(Document.updated_at, Document.created_at) < cutoff,
        or_(delivered.is_(None), delivered != "true"),
        # A tool output someone marked as the result is not a work file.
        or_(role.is_(None), func.lower(role) != "final"),
    ]


async def cleanup_expired_work_artifacts(
    *, now: datetime | None = None, dry_run: bool | None = None,
) -> dict:
    """Cleanup entry point for scheduled workers.

    With ``dry_run`` nothing is deleted: ``deleted`` counts what would be, and
    ``sample_paths`` names some of it.
    """
    from packages.core.config import get_settings
    from packages.core.database import create_worker_session

    settings = get_settings()
    if not settings.MANOR_WORK_ARTIFACT_CLEANUP_ENABLED:
        return {"ok": True, "skipped": "disabled"}
    if not settings.MANOR_FS_ENABLED:
        # Without the files there is no way to see what an edit recipe names.
        return {"ok": True, "skipped": "fs_disabled"}

    retention_days = max(1, int(settings.MANOR_WORK_ARTIFACT_RETENTION_DAYS or 14))
    limit = max(1, int(settings.MANOR_WORK_ARTIFACT_CLEANUP_LIMIT or 500))
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days)
    report = WorkArtifactCleanupReport(
        dry_run=bool(settings.MANOR_WORK_ARTIFACT_CLEANUP_DRY_RUN) if dry_run is None else dry_run,
    )

    async with create_worker_session()() as db:
        entity_ids = list((await db.execute(
            select(Document.entity_id).where(*_candidate_conditions(cutoff)).distinct()
        )).scalars())
    for entity_id in entity_ids:
        report.entities_scanned += 1
        try:
            async with create_worker_session()() as db:
                await _cleanup_entity(db, str(entity_id), cutoff=cutoff, limit=limit, report=report)
        except Exception as exc:  # noqa: BLE001 - one entity must not stop the rest
            logger.exception("work artifact cleanup failed for entity %s", entity_id)
            report.errors.append(f"{entity_id}: {exc}")

    logger.info(
        "work artifact cleanup: dry_run=%s entities=%d candidates=%d deleted=%d referenced=%d unfinished=%d errors=%d",
        report.dry_run,
        report.entities_scanned,
        report.candidates,
        report.deleted,
        report.kept_referenced,
        report.kept_unfinished,
        len(report.errors),
    )
    return {"ok": not report.errors, "retention_days": retention_days, **report.to_dict()}


async def _cleanup_entity(
    db: AsyncSession,
    entity_id: str,
    *,
    cutoff: datetime,
    limit: int,
    report: WorkArtifactCleanupReport,
) -> None:
    from packages.core.services.version_service import purge_documents
    from packages.core.services.workspace_artifact_purge import (
        drain_all_workspace_artifact_purge_jobs,
    )

    candidates = list((await db.execute(
        select(Document)
        .where(Document.entity_id == entity_id, *_candidate_conditions(cutoff))
        .order_by(Document.id)
        .limit(limit)
    )).scalars())
    report.candidates += len(candidates)
    if not candidates:
        return

    unfinished = await _unfinished_task_ids(db, entity_id, candidates)
    references = await _reference_text(db, entity_id, candidates)
    expired: list[str] = []
    paths: list[str] = []
    for doc in candidates:
        task_id = ((doc.metadata_ or {}).get("origin") or {}).get("task_id")
        if task_id in unfinished:
            report.kept_unfinished += 1
        elif _is_referenced(doc, references):
            report.kept_referenced += 1
        else:
            expired.append(doc.id)
            paths.append(doc.fs_path or doc.name)
    report.sample_paths.extend(paths[: max(0, _MAX_SAMPLE_PATHS - len(report.sample_paths))])
    if not expired:
        return
    if report.dry_run:
        report.deleted += len(expired)
        return

    report.deleted += await purge_documents(db, entity_id, expired)
    cleaned, failed = await drain_all_workspace_artifact_purge_jobs(db, entity_id=entity_id)
    report.files_cleaned += cleaned
    report.files_failed += failed


async def _unfinished_task_ids(db: AsyncSession, entity_id: str, candidates: list[Document]) -> set[str]:
    from packages.core.models.task import Task
    from packages.core.services.task_state_machine import TERMINAL_STATUSES

    task_ids = {
        task_id for doc in candidates
        if (task_id := ((doc.metadata_ or {}).get("origin") or {}).get("task_id"))
    }
    if not task_ids:
        return set()
    return set((await db.execute(
        select(Task.id).where(
            Task.entity_id == entity_id,
            Task.id.in_(task_ids),
            Task.status.not_in(sorted(TERMINAL_STATUSES)),
        )
    )).scalars())


async def _reference_text(db: AsyncSession, entity_id: str, candidates: list[Document]) -> str:
    """Everything in this entity that may name a work file, as one text."""
    from packages.core.models.task import Task
    from packages.core.models.workflow import WorkflowProject
    from packages.core.services.version_service import _entity_root

    parts: list[str] = []
    for state in (await db.execute(
        select(WorkflowProject.state).where(WorkflowProject.entity_id == entity_id)
    )).scalars():
        parts.append(_as_text(state))

    task_ids = {
        task_id for doc in candidates
        if (task_id := ((doc.metadata_ or {}).get("origin") or {}).get("task_id"))
    }
    if task_ids:
        for output in (await db.execute(
            select(Task.actual_output).where(Task.entity_id == entity_id, Task.id.in_(task_ids))
        )).scalars():
            parts.append(_as_text(output))

    entity_root = _entity_root(entity_id)
    if entity_root:
        parts.append(await asyncio.to_thread(
            _read_reference_files, entity_root, [doc.fs_path for doc in candidates if doc.fs_path],
        ))
    return "\n".join(part for part in parts if part)


def _scan_roots(fs_paths: list[str]) -> set[str]:
    """The production areas the candidates live in: a Workspace's artifact
    folder, or else the top-level folder (the entity root for a bare file)."""
    roots: set[str] = set()
    for fs_path in fs_paths:
        parts = fs_path.strip("/").split("/")
        if len(parts) > 3 and parts[:2] == ["Workspaces", "_by_id"]:
            roots.add("/".join(parts[:3]))
        else:
            roots.add(parts[0] if len(parts) > 1 else "")
    return {""} if "" in roots else roots


def _read_reference_files(entity_root: str, candidate_paths: list[str]) -> str:
    """The JSON files around the candidates, as one text.

    Read from disk rather than from Document rows: an edit recipe copied into
    a project folder names its audio whether or not it has a row of its own.
    A work file that is itself expiring does not keep others alive.
    """
    expiring = {os.path.normpath(path) for path in candidate_paths}
    parts: list[str] = []
    total = 0
    for root in sorted(_scan_roots(candidate_paths)):
        top = os.path.join(entity_root, root) if root else entity_root
        for dirpath, dirnames, filenames in os.walk(top, topdown=True, followlinks=False):
            dirnames[:] = [
                name for name in dirnames
                if not name.startswith(".") and name not in _SKIPPED_DIR_NAMES
                and not os.path.islink(os.path.join(dirpath, name))
            ]
            for filename in filenames:
                if not filename.lower().endswith(".json"):
                    continue
                full = os.path.join(dirpath, filename)
                if os.path.normpath(os.path.relpath(full, entity_root)) in expiring:
                    continue
                text = _read_reference_file(full)
                total += len(text)
                if total > _MAX_REFERENCE_TEXT_CHARS:
                    raise ReferenceScanTooLarge(
                        f"more than {_MAX_REFERENCE_TEXT_CHARS} characters of JSON under {root or 'the entity root'}"
                    )
                parts.append(text)
    return "\n".join(parts)


def _read_reference_file(path: str) -> str:
    try:
        if os.path.getsize(path) > _MAX_REFERENCE_FILE_BYTES:
            return ""
        with open(path, "rb") as handle:
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    try:
        return _as_text(json.loads(raw))
    except ValueError:
        return raw


def _as_text(value: Any) -> str:
    if value in (None, "", {}, []):
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _is_referenced(doc: Document, references: str) -> bool:
    if not references:
        return False
    needles = {doc.id, doc.fs_path or ""}
    return any(needle and needle in references for needle in needles)
