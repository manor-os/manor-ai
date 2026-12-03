"""Large inline file bytes held outside an approval's frozen call.

An approval freezes the exact call it authorizes (its continuation) on the
request row, which keeps that row small. Inline base64 values (``data_base64``
of an email attachment, any ``*base64`` argument) above
``EXTERNAL_MIN_CHARS`` are sealed into object storage instead and the frozen
call carries a marker naming the value's sha256. The approved retry replays
the markers; before the approval gate checks the call, the markers of that
approval's own request are put back, byte for byte, so the gate hashes and the
tool runs the call that was approved. A marker contains ``:``, so it is never
valid base64 and never mistaken for real data.

Without object storage (OSS and local setups) nothing is held outside the row
and the continuation size limit applies as before.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from packages.core.services import object_store

logger = logging.getLogger(__name__)

EXTERNAL_MIN_CHARS = 16_384
MARKER_PREFIX = "manor-approval-blob:sha256:"
_ROOT = "approval-blobs"
_SHA_LENGTH = 64
_IO_SECONDS = 60.0
#: A blob no open request names is kept this long, so a request still being
#: written keeps its bytes.
SWEEP_GRACE = timedelta(hours=1)
_SWEEP_SECONDS = 240.0


def _key(entity_id: str, sha256: str) -> str:
    return f"{_ROOT}/{entity_id}/{sha256}"


def _purpose(sha256: str) -> str:
    return f"approval_blob:{sha256}"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _marker_sha(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith(MARKER_PREFIX):
        sha = value[len(MARKER_PREFIX):]
        if len(sha) == _SHA_LENGTH and all(ch in "0123456789abcdef" for ch in sha):
            return sha
    return None


def _externalizable(key: Any, value: Any) -> bool:
    return str(key).endswith("base64") and isinstance(value, str) and len(value) >= EXTERNAL_MIN_CHARS


def _replace(value: Any, swap) -> Any:
    if isinstance(value, dict):
        return {key: swap(key, item) if not isinstance(item, (dict, list)) else _replace(item, swap)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_replace(item, swap) for item in value]
    return value


def has_markers(arguments: Any) -> bool:
    found = False

    def swap(_key: Any, item: Any) -> Any:
        nonlocal found
        found = found or _marker_sha(item) is not None
        return item

    _replace(arguments, swap)
    return found


async def externalize(arguments: dict[str, Any], *, entity_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``(frozen arguments, blobs)``: large inline bytes sealed away and replaced by markers.

    Returns the arguments unchanged with no blobs when nothing is large enough
    or object storage is not configured. A storage failure raises: the caller
    cannot freeze the call.
    """

    values: dict[str, str] = {}

    def collect(key: Any, item: Any) -> Any:
        if _externalizable(key, item):
            values.setdefault(_sha256(item), item)
        return item

    _replace(arguments, collect)
    store = object_store.patient_object_store() if values else None
    if store is None:
        return arguments, []
    async with asyncio.timeout(_IO_SECONDS):
        for sha, text in values.items():
            sealed = await object_store.run_io(
                "write", lambda data=text.encode("utf-8"), sha=sha: object_store.seal_object(
                    data, entity_id=entity_id, purpose=_purpose(sha),
                ),
            )
            await store.put(_key(entity_id, sha), sealed)

    def mark(key: Any, item: Any) -> Any:
        return MARKER_PREFIX + _sha256(item) if _externalizable(key, item) else item

    blobs = [{"sha256": sha, "chars": len(text)} for sha, text in values.items()]
    return _replace(arguments, mark), blobs


class ApprovalBlobUnavailable(RuntimeError):
    """A marker could not be put back: not this approval's, deleted, or storage is down."""


async def rehydrate(arguments: dict[str, Any], *, entity_id: str, allowed: set[str]) -> dict[str, Any]:
    """The arguments with each marker of ``allowed`` replaced by its exact original value."""

    wanted: set[str] = set()

    def collect(_key: Any, item: Any) -> Any:
        sha = _marker_sha(item)
        if sha is not None:
            wanted.add(sha)
        return item

    _replace(arguments, collect)
    if not wanted:
        return arguments
    if not wanted <= allowed:
        raise ApprovalBlobUnavailable("The call names file data this approval does not hold.")
    store = object_store.patient_object_store()
    if store is None:
        raise ApprovalBlobUnavailable("Object storage is not configured.")
    values: dict[str, str] = {}
    async with asyncio.timeout(_IO_SECONDS):
        for sha in wanted:
            blob = await store.get(_key(entity_id, sha))
            if blob is None:
                raise ApprovalBlobUnavailable("The approved file data is no longer stored.")
            try:
                data = await object_store.run_io(
                    "read", lambda blob=blob, sha=sha: object_store.open_object(
                        blob, entity_id=entity_id, purpose=_purpose(sha),
                    ),
                )
            except ValueError as exc:  # changed, or sealed for another entity: never opens
                raise ApprovalBlobUnavailable("The stored file data cannot be opened.") from exc
            text = data.decode("utf-8")
            if _sha256(text) != sha:
                raise ApprovalBlobUnavailable("The stored file data changed.")
            values[sha] = text

    def put_back(_key: Any, item: Any) -> Any:
        sha = _marker_sha(item)
        return values[sha] if sha is not None else item

    return _replace(arguments, put_back)


async def rehydrate_for_token(
    db, arguments: dict[str, Any], *, entity_id: str, tool_name: str,
) -> dict[str, Any]:
    """Put back the markers of the approval ``arguments`` carry a token for.

    Only that request's own blobs, for its own tool and entity, are put back;
    the approval gate then checks the token and the restored call as usual.
    """

    if not has_markers(arguments):
        return arguments
    from packages.core.models.hitl_request import HitlRequest

    token = str(arguments.get("approval_token") or "").strip()
    request = await db.get(HitlRequest, token) if token else None
    context = request.context if request is not None and isinstance(request.context, dict) else {}
    continuation = context.get("continuation")
    if (
        request is None or request.entity_id != entity_id or context.get("tool") != tool_name
        or not isinstance(continuation, dict)
    ):
        raise ApprovalBlobUnavailable("The call names file data without its approval.")
    allowed = {
        str(blob.get("sha256")) for blob in continuation.get("blobs") or [] if isinstance(blob, dict)
    }
    return await rehydrate(arguments, entity_id=entity_id, allowed=allowed)


async def sweep_unreferenced(db) -> int:
    """Delete held bytes no pending or granted approval names; returns how many went."""

    import time

    from sqlalchemy import select

    from packages.core.constants.approvals import ApprovalStatus
    from packages.core.models.hitl_request import HitlRequest

    store = object_store.patient_object_store()
    if store is None:
        return 0
    deadline = time.monotonic() + _SWEEP_SECONDS
    cutoff = datetime.now(timezone.utc) - SWEEP_GRACE
    deleted = 0
    for entity_folder in await store.list_folders(f"{_ROOT}/"):
        entity_id = entity_folder.strip("/").split("/")[-1]
        keys = await store.list(f"{_ROOT}/{entity_id}/")
        shas = [key.rsplit("/", 1)[-1] for key in keys]
        shas = [sha for sha in shas if _marker_sha(MARKER_PREFIX + sha)]
        if not shas:
            continue
        rows = (await db.execute(
            select(HitlRequest.context["continuation"]["blobs"]).where(
                HitlRequest.entity_id == entity_id,
                HitlRequest.status.in_((ApprovalStatus.PENDING.value, ApprovalStatus.GRANTED.value)),
                HitlRequest.context["continuation"].has_key("blobs"),
            )
        )).scalars().all()
        referenced = {
            str(blob.get("sha256")) for blobs in rows if isinstance(blobs, list)
            for blob in blobs if isinstance(blob, dict)
        }
        for sha in shas:
            if time.monotonic() >= deadline:
                return deleted
            if sha in referenced:
                continue
            key = _key(entity_id, sha)
            try:
                written = await store.last_written(key)
                if written is not None and written > cutoff:
                    continue
                await store.delete(key)
                deleted += 1
            except Exception:  # noqa: BLE001 - tried again next hour
                logger.warning("approval blob sweep failed key=%s", key, exc_info=True)
    return deleted


__all__ = [
    "ApprovalBlobUnavailable",
    "EXTERNAL_MIN_CHARS",
    "MARKER_PREFIX",
    "externalize",
    "has_markers",
    "rehydrate",
    "rehydrate_for_token",
    "sweep_unreferenced",
]
