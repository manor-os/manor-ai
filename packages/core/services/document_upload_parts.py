"""Staged parts of a chunked Knowledge upload.

A proxy in front of Manor can cap one request body far below the largest file
Knowledge accepts (Cloudflare refuses a body over 100 MiB). A client therefore
sends a large file as numbered parts, one request each, and then asks the
upload route to store them as one document. Until then the parts wait on the
entity filesystem, which every API replica mounts, so consecutive requests may
land on different replicas.

Parts are named by a digest of the uploader and the upload key; nothing a
client sends becomes a path component.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import BinaryIO

from packages.core.config import get_settings
from packages.core.services.entity_fs import (
    EntityFilesystemError,
    EntityFileWriteLockMode,
    copy_entity_file_atomic,
    open_entity_file_snapshot,
    resolve_path,
    unlink_entity_file_entry,
    write_entity_file_atomic,
)

PARTS_DIR = os.path.join(".ai", "document-upload-parts")
_PART_NAME_RE = re.compile(r"^(?P<digest>[0-9a-f]{64})\.(?P<number>\d{5})\.part$")
_STAGED_NAME_RE = re.compile(r"^[0-9a-f]{64}\.(?:\d{5}\.part|completion)$")


def upload_part_bytes() -> int:
    """Size of every part but the last."""
    return max(1, int(get_settings().MANOR_UPLOAD_PART_MB)) * 1024 * 1024


def staged_parts_ttl_seconds() -> int:
    raw = os.getenv("DOCUMENT_UPLOAD_PARTS_TTL_SECONDS", "86400")
    try:
        value = int(raw)
    except ValueError:
        value = 86400
    return max(3600, min(value, 7 * 86400))


def _upload_digest(owner_id: str, upload_key: str) -> str:
    return hashlib.sha256(
        f"document-upload-parts-v1\0{owner_id}\0{upload_key}".encode("utf-8"),
    ).hexdigest()


def _part_rel_path(digest: str, part_number: int) -> str:
    return os.path.join(PARTS_DIR, digest[:2], f"{digest}.{part_number:05d}.part")


def _completion_rel_path(digest: str) -> str:
    return os.path.join(PARTS_DIR, digest[:2], f"{digest}.completion")


def staged_parts(entity_id: str, owner_id: str, upload_key: str) -> dict[int, int]:
    """Sizes of the parts already staged for this upload, by part number."""
    digest = _upload_digest(owner_id, upload_key)
    shard = resolve_path(entity_id, os.path.join(PARTS_DIR, digest[:2]))
    if shard is None:
        return {}
    parts: dict[int, int] = {}
    try:
        scanner = os.scandir(shard)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    with scanner:
        for entry in scanner:
            match = _PART_NAME_RE.fullmatch(entry.name)
            if match is None or match["digest"] != digest:
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                parts[int(match["number"])] = entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return parts


def store_part(
    entity_id: str,
    owner_id: str,
    upload_key: str,
    part_number: int,
    source_path: str,
    *,
    size: int,
    lock_mode: EntityFileWriteLockMode = EntityFileWriteLockMode.ACQUIRE,
) -> None:
    """Stage one part; a part sent again replaces the earlier copy."""
    copy_entity_file_atomic(
        entity_id,
        _part_rel_path(_upload_digest(owner_id, upload_key), part_number),
        source_path,
        expected_size=size,
        lock_mode=lock_mode,
    )


def staged_bytes(entity_id: str) -> int:
    """Count all uploaders' staged bytes in an entity's shared storage budget.

    Call under the entity mutation lock when admitting a replacement part.
    """
    root = resolve_path(entity_id, PARTS_DIR)
    if root is None or not os.path.isdir(root):
        return 0
    total = 0
    with os.scandir(root) as shards:
        for shard in shards:
            if not shard.is_dir(follow_symlinks=False):
                continue
            with os.scandir(shard.path) as parts:
                for part in parts:
                    if _PART_NAME_RE.fullmatch(part.name) and part.is_file(follow_symlinks=False):
                        total += part.stat(follow_symlinks=False).st_size
    return total


def remove_parts(entity_id: str, owner_id: str, upload_key: str) -> int:
    """Drop everything staged for this upload; returns the number of parts removed."""
    digest = _upload_digest(owner_id, upload_key)
    completion = _completion_rel_path(digest)
    resolved = resolve_path(entity_id, completion)
    if resolved is not None and os.path.lexists(resolved):
        unlink_entity_file_entry(entity_id, completion, allow_symlink=True)
    removed = 0
    for part_number in staged_parts(entity_id, owner_id, upload_key):
        if unlink_entity_file_entry(entity_id, _part_rel_path(digest, part_number), allow_symlink=True):
            removed += 1
    return removed


def record_completion(
    entity_id: str,
    owner_id: str,
    upload_key: str,
    state: dict[str, object],
    *,
    lock_mode: EntityFileWriteLockMode = EntityFileWriteLockMode.ACQUIRE,
) -> None:
    """Keep how completing this upload stands: being stored, or why it failed.

    Storing a large file can outlast the time a proxy waits for the answer, so
    the client may never see it and asks for the outcome instead.
    """
    write_entity_file_atomic(
        entity_id,
        _completion_rel_path(_upload_digest(owner_id, upload_key)),
        json.dumps(state, ensure_ascii=False, default=str).encode("utf-8"),
        lock_mode=lock_mode,
    )


def recorded_completion(entity_id: str, owner_id: str, upload_key: str) -> dict[str, object] | None:
    """What the latest completion attempt recorded, until the upload is stored or dropped."""
    rel_path = _completion_rel_path(_upload_digest(owner_id, upload_key))
    resolved = resolve_path(entity_id, rel_path)
    if resolved is None or not os.path.lexists(resolved):
        return None
    try:
        with open_entity_file_snapshot(entity_id, rel_path) as snapshot:
            with os.fdopen(os.dup(snapshot.file_descriptor), "rb") as record:
                state = json.load(record)
    except EntityFilesystemError:
        if not os.path.lexists(resolved):
            return None  # Stored or dropped while it was read.
        raise
    return state if isinstance(state, dict) else None


class StagedPartsReader:
    """Read the staged parts of one upload as a single binary stream.

    Each part is opened through a pinned parent directory, and a part that
    changed while it was read fails the read instead of yielding mixed bytes.
    """

    def __init__(self, entity_id: str, owner_id: str, upload_key: str, part_count: int):
        self._entity_id = entity_id
        self._digest = _upload_digest(owner_id, upload_key)
        self._pending = list(range(1, part_count + 1))
        self._open = ExitStack()
        self._current: BinaryIO | None = None

    def _advance(self) -> bool:
        self._open.close()
        self._current = None
        if not self._pending:
            return False
        snapshot = self._open.enter_context(
            open_entity_file_snapshot(self._entity_id, _part_rel_path(self._digest, self._pending.pop(0))),
        )
        self._current = self._open.enter_context(
            os.fdopen(os.dup(snapshot.file_descriptor), "rb"),
        )
        return True

    def read(self, size: int = -1) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining != 0:
            if self._current is None and not self._advance():
                break
            chunk = self._current.read(remaining) if remaining > 0 else self._current.read()
            if not chunk:
                self._current = None
                continue
            chunks.append(chunk)
            if remaining > 0:
                remaining -= len(chunk)
        return b"".join(chunks)

    def close(self) -> None:
        self._pending = []
        self._current = None
        try:
            self._open.close()
        except EntityFilesystemError:
            # Closing early re-checks the open part; the caller is already
            # abandoning the stream, so that verdict no longer matters.
            pass


def _iter_stale_parts(*, now: float) -> Iterator[tuple[float, str, str]]:
    root = os.path.realpath(get_settings().MANOR_FS_ROOT)
    cutoff = now - staged_parts_ttl_seconds()

    def _entries(path: str) -> Iterator[os.DirEntry[str]]:
        try:
            scanner = os.scandir(path)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return
        with scanner:
            yield from scanner

    for entity_entry in _entries(root):
        if not entity_entry.is_dir(follow_symlinks=False):
            continue
        for shard_entry in _entries(os.path.join(entity_entry.path, PARTS_DIR)):
            if not shard_entry.is_dir(follow_symlinks=False):
                continue
            for part_entry in _entries(shard_entry.path):
                if _STAGED_NAME_RE.fullmatch(part_entry.name) is None:
                    continue
                try:
                    modified = part_entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if modified <= cutoff:
                    yield modified, entity_entry.name, os.path.relpath(part_entry.path, entity_entry.path)


def cleanup_expired_parts(*, now: float | None = None, limit: int = 200) -> dict[str, int]:
    """Remove parts of uploads that were never completed, oldest first."""
    report = {"examined": 0, "removed": 0, "failed": 0}
    if not get_settings().MANOR_FS_ENABLED or limit <= 0:
        return report
    cleanup_now = time.time() if now is None else float(now)
    for _modified, entity_id, rel_path in heapq.nsmallest(limit, _iter_stale_parts(now=cleanup_now)):
        report["examined"] += 1
        try:
            if unlink_entity_file_entry(entity_id, rel_path, allow_symlink=True):
                report["removed"] += 1
        except (EntityFilesystemError, OSError):
            report["failed"] += 1
    return report
