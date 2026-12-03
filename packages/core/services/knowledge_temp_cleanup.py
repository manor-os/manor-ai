"""Cleanup for scratch directories inside an entity's Knowledge filesystem.

Agents and tools leave intermediate files in directories named ``tmp``,
``temp`` or a sandbox-output spill name. Knowledge hides those directories
(see ``knowledge_visibility``) and never registers their files as Documents,
so nothing else removes them. This deletes the files in them once they have
not been modified for the retention period.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
import time
from typing import Iterable

from packages.core.services.knowledge_visibility import normalize_rel_path

logger = logging.getLogger(__name__)

# Directory names that mean "scratch" at any depth. A subset of
# knowledge_visibility.ANYWHERE_HIDDEN_DIR_NAMES: caches and PPTX SVG sources
# are hidden too, but they are re-read by later edits and are not scratch.
SCRATCH_DIR_NAMES: frozenset[str] = frozenset({
    "tmp",
    "temp",
    "$sandbox_output",
    "$sandbox-output",
    "$SANDBOX_OUTPUT_DIR",
    "sandbox_output",
    "sandbox-output",
})

# Trees the walk never enters. A dependency tree can hold a package that is
# itself named ``tmp`` or ``temp``; its files are not scratch.
_PRUNED_DIR_NAMES: frozenset[str] = frozenset({
    "node_modules",
    "site-packages",
    "venv",
    "__pycache__",
})

# Entity-root directories with their own lifecycle.
_PRUNED_ROOT_DIR_NAMES: frozenset[str] = frozenset({"uploads"})


@dataclass
class KnowledgeTempCleanupReport:
    entities_scanned: int = 0
    scratch_dirs_seen: int = 0
    files_seen: int = 0
    files_deleted: int = 0
    bytes_deleted: int = 0
    skipped_recent: int = 0
    skipped_referenced: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "entities_scanned": self.entities_scanned,
            "scratch_dirs_seen": self.scratch_dirs_seen,
            "files_seen": self.files_seen,
            "files_deleted": self.files_deleted,
            "bytes_deleted": self.bytes_deleted,
            "skipped_recent": self.skipped_recent,
            "skipped_referenced": self.skipped_referenced,
            "errors": self.errors,
        }


async def load_document_scratch_refs() -> set[tuple[str, str]]:
    """Load scratch-directory files that a Document row points at.

    Knowledge sync does not register these paths, but a tool can register a
    file wherever it wrote it. A file with a Document row is a user's file.
    """
    from packages.core.database import create_worker_session
    from packages.core.models.document import Document
    from sqlalchemy import or_, select

    patterns = []
    for name in sorted(SCRATCH_DIR_NAMES):
        escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        patterns.append(Document.fs_path.like(f"{escaped}/%", escape="\\"))
        patterns.append(Document.fs_path.like(f"%/{escaped}/%", escape="\\"))

    async with create_worker_session()() as db:
        rows = (await db.execute(
            select(Document.entity_id, Document.fs_path).where(
                Document.fs_path.isnot(None),
                or_(*patterns),
            )
        )).all()
    return {
        (str(entity_id), normalize_rel_path(str(fs_path)))
        for entity_id, fs_path in rows
        if entity_id and fs_path
    }


async def cleanup_expired_knowledge_temp_files() -> dict:
    """Cleanup entry point for scheduled workers."""
    from packages.core.config import get_settings

    settings = get_settings()
    if not settings.MANOR_KNOWLEDGE_TEMP_CLEANUP_ENABLED:
        return {"ok": True, "skipped": "disabled"}
    if not settings.MANOR_FS_ENABLED:
        return {"ok": True, "skipped": "fs_disabled"}

    retention_days = max(1, int(settings.MANOR_KNOWLEDGE_TEMP_RETENTION_DAYS or 7))
    referenced = await load_document_scratch_refs()
    report = cleanup_knowledge_temp_on_disk(
        settings.MANOR_FS_ROOT,
        retention_days=retention_days,
        referenced=referenced,
    )
    logger.info(
        "knowledge temp cleanup: entities=%d dirs=%d seen=%d deleted=%d bytes=%d referenced=%d errors=%d",
        report.entities_scanned,
        report.scratch_dirs_seen,
        report.files_seen,
        report.files_deleted,
        report.bytes_deleted,
        report.skipped_referenced,
        len(report.errors),
    )
    return {"ok": not report.errors, "retention_days": retention_days, **report.to_dict()}


def cleanup_knowledge_temp_on_disk(
    fs_root: str,
    *,
    retention_days: int,
    referenced: Iterable[tuple[str, str]] = (),
    now: float | None = None,
) -> KnowledgeTempCleanupReport:
    """Delete expired files from every entity's scratch directories."""
    report = KnowledgeTempCleanupReport()
    root = os.path.abspath(fs_root)
    if not os.path.isdir(root):
        return report

    cutoff_ts = (time.time() if now is None else now) - (max(1, retention_days) * 86400)
    protected = {(entity_id, normalize_rel_path(rel)) for entity_id, rel in referenced}

    for entry in os.scandir(root):
        if not entry.is_dir(follow_symlinks=False):
            continue
        entity_root = os.path.abspath(entry.path)
        report.entities_scanned += 1
        for scratch_dir in _iter_scratch_dirs(entity_root):
            report.scratch_dirs_seen += 1
            _clean_scratch_dir(
                scratch_dir,
                entity_id=entry.name,
                entity_root=entity_root,
                cutoff_ts=cutoff_ts,
                protected=protected,
                report=report,
            )
    return report


def _iter_scratch_dirs(entity_root: str) -> Iterable[str]:
    """Yield the outermost scratch directories under one entity root."""
    # The entity's own provisioned scratch directory sits under a dot
    # directory, which the walk below does not enter.
    provisioned = os.path.join(entity_root, ".ai", "temp")
    if os.path.isdir(provisioned) and not os.path.islink(provisioned):
        yield provisioned

    for dirpath, dirnames, _filenames in os.walk(entity_root, topdown=True, followlinks=False):
        at_root = os.path.abspath(dirpath) == entity_root
        keep: list[str] = []
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            if name in SCRATCH_DIR_NAMES:
                yield full
                continue
            if name.startswith(".") or name in _PRUNED_DIR_NAMES:
                continue
            if at_root and name in _PRUNED_ROOT_DIR_NAMES:
                continue
            keep.append(name)
        dirnames[:] = keep


def _clean_scratch_dir(
    scratch_dir: str,
    *,
    entity_id: str,
    entity_root: str,
    cutoff_ts: float,
    protected: set[tuple[str, str]],
    report: KnowledgeTempCleanupReport,
) -> None:
    for dirpath, dirnames, filenames in os.walk(scratch_dir, topdown=True, followlinks=False):
        dirnames[:] = [
            name for name in dirnames
            if not os.path.islink(os.path.join(dirpath, name))
        ]
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            rel_path = normalize_rel_path(os.path.relpath(full_path, entity_root))
            report.files_seen += 1

            if (entity_id, rel_path) in protected:
                report.skipped_referenced += 1
                continue

            try:
                stat = os.stat(full_path, follow_symlinks=False)
            except OSError as exc:
                report.errors.append(f"stat failed: {rel_path}: {exc}")
                continue

            if stat.st_mtime >= cutoff_ts:
                report.skipped_recent += 1
                continue

            try:
                os.remove(full_path)
            except OSError as exc:
                report.errors.append(f"delete failed: {rel_path}: {exc}")
                continue

            report.files_deleted += 1
            report.bytes_deleted += int(stat.st_size or 0)

    _remove_empty_dirs(scratch_dir)


def _remove_empty_dirs(root: str) -> None:
    """Remove empty nested folders but keep the scratch directory itself."""
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False, followlinks=False):
        if os.path.abspath(dirpath) == os.path.abspath(root):
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
