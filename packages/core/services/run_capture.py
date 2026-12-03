"""A run's full record (``capture="full"``): every tool call's arguments and result, every model round.

Written only while the current scope ``records_fully()``, off the event loop
and best effort: a record that cannot be kept is logged and never fails or
delays the call it describes. Writes have their own threads, deadline and a
cap on how many wait; past it they are dropped. Each record is sealed for ``run_capture:<run_id>``
at ``run-captures/<entity>/<run>/<tool|llm>/<step>/<id>.json``. A tool record's
id is its ``tool_call_logs.id``; a model round's id is the
``token_usage_logs.id`` its settlement (or, without one, its provider client's
automatic record) writes. A round that failed or used no tokens has a record
and no row. Model calls made outside an agent loop, and rounds cut off
mid-call, have a row and no record.

Work a run delegates into another Workspace is not kept: its usage rows name no
run either, and the run's readers may not read that Workspace.

Credentials are redacted everywhere. A result is cut at ``RESULT_LIMIT_BYTES``
of UTF-8, arguments and model rounds at the limits below; a record says when
something was cut.

A run's records go when it expires (the purge reads the run rows) or when its
row is gone (the sweep reads the folders).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from packages.core.execution_scope import ExecutionScope, current_scope
from packages.core.services import object_store

logger = logging.getLogger(__name__)

RESULT_LIMIT_BYTES = 256 * 1024
# Characters of text.
ARGS_LIMIT = 1024 * 1024
ROUND_LIMIT = 2 * 1024 * 1024
ROUND_TEXT_LIMIT = 256 * 1024
INLINE_FILE_LIMIT = 4 * 1024
_PART_LIMIT = 20_000
_DEPTH_LIMIT = 64
_CUT_MARGIN = 8 * 1024

WRITE_SECONDS = 15.0
READ_SECONDS = 10.0
PURGE_SECONDS = 20.0
DRAIN_SECONDS = 5.0
PENDING_LIMIT = 64

ORPHAN_AGE = timedelta(hours=1)
"""How long a run without a row keeps its records: its row may not be committed yet."""

_ROOT = "run-captures"
_KINDS = ("tool", "llm")
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PLAIN = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_STEP_SEGMENT_LIMIT = 200


# ── Where a record is ──


def _prefix(entity_id: str, run_id: str) -> str:
    """The run's folder, and nothing above it."""

    if not all(isinstance(part, str) and _ID.fullmatch(part) for part in (entity_id, run_id)):
        raise ValueError("a run's records need a plain entity id and run id")
    return f"{_ROOT}/{entity_id}/{run_id}/"


def _step_segment(step_id: str | None) -> str:
    """One path segment per step id; a workflow definition may put any text in one.

    A character outside ``_PLAIN`` becomes ``.`` and two hex digits per byte,
    so the two other forms (``.`` and a letter that is not hex) are never a step's.
    """
    if not step_id:
        return ".unattributed"
    raw = step_id.encode("utf-8", "surrogatepass")
    segment = "".join(chr(byte) if chr(byte) in _PLAIN else f".{byte:02x}" for byte in raw)
    if len(segment) > _STEP_SEGMENT_LIMIT:
        return f".sha256-{hashlib.sha256(raw).hexdigest()}"
    return segment


def _key(entity_id: str, run_id: str, kind: str, step_id: str | None, record_id: str) -> str:
    if not _ID.fullmatch(record_id):
        raise ValueError("a record needs a plain id")
    return f"{_prefix(entity_id, run_id)}{kind}/{_step_segment(step_id)}/{record_id}.json"


def _purpose(run_id: str) -> str:
    return f"run_capture:{run_id}"


# ── What a record holds ──


def _cut(text: str, limit: int) -> str:
    """The start of a text, ending between words: half a credential no longer looks like one."""

    head = text[:limit]
    floor = max(0, limit - _CUT_MARGIN)
    return head[:max(floor, *(head.rfind(stop, floor) for stop in " \n\t\"'"))]


class _Snapshot:
    """A bounded copy of plain data as it is now; what its owner does to it later does not reach the record.

    Taken on the event loop, so it walks containers and shares their text
    (never encodes it). ``cut`` is set once anything was left out.
    """

    def __init__(self, limit: int, text_limit: int) -> None:
        self._left, self._text_limit, self._parts, self.cut = limit, text_limit, _PART_LIMIT, False

    @property
    def full(self) -> bool:
        return self._left <= 0 or self._parts <= 0

    def _text(self, text: str) -> str:
        if len(text) > INLINE_FILE_LIMIT and text.startswith("data:") and ";base64," in text[:200]:
            kept, note = text[:200].partition(",")[0], ","
        elif len(text) > (limit := max(0, min(self._left, self._text_limit))):
            kept, note = _cut(text, limit), "\n"
        else:
            self._left -= len(text)
            return text
        self._left -= len(kept)
        self.cut = True
        return f"{kept}{note}[cut: {len(text) - len(kept)} more characters]"

    def take(self, value: Any, depth: int = 0) -> Any:
        self._parts -= 1
        if isinstance(value, str):
            return self._text(value)
        if value is None or isinstance(value, (bool, int)):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else str(value)
        if isinstance(value, (bytes, bytearray)):
            self.cut = True
            return f"[cut: {len(value)} bytes]"
        if not isinstance(value, (Mapping, list, tuple, set, frozenset)):
            return self._text(str(value))
        if value and (depth >= _DEPTH_LIMIT or self.full):
            self.cut = True
            return f"[cut: {len(value)} more]"
        items = value.items() if isinstance(value, Mapping) else value
        kept: list[Any] = []
        for item in items:
            if self.full:
                self.cut = True
                break
            kept.append((str(item[0])[:1000], self.take(item[1], depth + 1)) if isinstance(value, Mapping)
                        else self.take(item, depth + 1))
        return dict(kept) if isinstance(value, Mapping) else kept


def _round(
    *, model: str | None, messages: list, tools: list | None, content: Any, tool_calls: Any, usage: dict[str, Any],
) -> dict[str, Any]:
    """A model round within ``ROUND_LIMIT``: the reply, the system prompt and the newest messages first."""

    shot = _Snapshot(ROUND_LIMIT, ROUND_TEXT_LIMIT)
    response = shot.take({"content": content, "tool_calls": tool_calls})
    names = shot.take([
        str((tool.get("function") or {}).get("name") or "") for tool in tools or [] if isinstance(tool, dict)
    ])
    kept: list[Any] = [None] * len(messages)
    for index in (*range(len(messages))[:1], *range(len(messages) - 1, 0, -1)):
        message = messages[index]
        if not shot.full:
            kept[index] = shot.take(message)
            continue
        shot.cut = True
        role = message.get("role") if isinstance(message, dict) else None
        kept[index] = {"role": str(role or "")[:100], "content": "[cut: the round is too large to keep whole]"}
    return {
        "model": model, "messages": kept, "tools": names, "response": response,
        "usage": {
            key: value for key, value in usage.items()
            if isinstance(value, (int, float, str)) and key != "token_usage_log_id"
        },
        "truncated": shot.cut,
    }


def _redacted(value: Any) -> Any:
    from packages.core.services.sensitive_data import REDACTED, is_credential_key, redact_credential_text

    if isinstance(value, dict):
        # A header or form field as {"name": "Authorization", "value": ...} names its secret in a value.
        named = "value" in value and is_credential_key(value.get("name") or value.get("key"))
        return {
            key: REDACTED
            if (is_credential_key(key) or named and key == "value") and item is not None and not isinstance(item, bool)
            else _redacted(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redacted(item) for item in value]
    if not isinstance(value, str):
        return value
    if value.lstrip()[:1] in ("{", "["):
        # JSON inside a string (a model's tool-call arguments, a tool's result) is redacted by its keys.
        try:
            parsed = json.loads(value, parse_constant=str)  # NaN and Infinity are not JSON
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            safe = _credential_safe(parsed)
            if safe != parsed:
                return json.dumps(safe, ensure_ascii=False)
    return redact_credential_text(value)


def _credential_safe(value: Any) -> Any:
    from packages.core.services.sensitive_data import sanitize_approval_credentials

    return _redacted(sanitize_approval_credentials(value))


def _tool_record(name: str, args: Any, args_cut: bool, result: Any, result_cut: bool) -> dict[str, Any]:
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    data = _credential_safe(text).encode("utf-8", "replace")
    return {
        "kind": "tool", "tool_name": name, "args": _credential_safe(args), "args_truncated": args_cut,
        "result": data[:RESULT_LIMIT_BYTES].decode("utf-8", "ignore"),
        "result_truncated": result_cut or len(data) > RESULT_LIMIT_BYTES,
    }


def _llm_record(call: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "llm", **_credential_safe(call)}


# ── Keeping one ──


def _full_scope(entity_id: str | None, workspace_id: str | None) -> ExecutionScope | None:
    """The current scope when it is a run that captures everything and the call is that run's own."""

    scope = current_scope()
    if not scope.records_fully() or not scope.workflow_run_id or not entity_id:
        return None
    if scope.workspace_id and workspace_id and scope.workspace_id != workspace_id:
        return None
    return scope


def _sealed(entity_id: str, run_id: str, build: Callable[[], dict[str, Any]]) -> bytes:
    data = json.dumps(build(), ensure_ascii=False).encode("utf-8", "replace")
    return object_store.seal_object(data, entity_id=entity_id, purpose=_purpose(run_id))


async def _keep(
    entity_id: str, scope: ExecutionScope, kind: str, record_id: str, build: Callable[[], dict[str, Any]],
) -> None:
    run_id = scope.workflow_run_id or ""
    try:
        key = _key(entity_id, run_id, kind, scope.step_id, record_id)
        async with asyncio.timeout(WRITE_SECONDS):
            store = object_store.object_store()
            if store is None:
                return
            # Redacting a long conversation and asking the key provider both take a while.
            sealed = await object_store.run_io("write", _sealed, entity_id, run_id, build)
            if scope.records_fully():  # what lands after the purge would be nobody's
                await store.put(key, sealed)
    except TimeoutError:
        logger.warning("%s capture timed out run=%s id=%s", kind, run_id, record_id)
    except Exception:  # noqa: BLE001 - a capture never fails the call it records
        logger.warning("%s capture failed run=%s id=%s", kind, run_id, record_id, exc_info=True)


# Apart from ``fire_and_forget``: a worker finishes its billing writes first, however storage is doing.
_PENDING: set[asyncio.Task[None]] = set()
_dropping = False


def _schedule(factory: Callable[[], Awaitable[None]]) -> None:
    """Run the write in the background, unless too many wait already."""

    global _dropping
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _PENDING.difference_update([task for task in _PENDING if task.get_loop().is_closed()])
    if len(_PENDING) >= PENDING_LIMIT:
        if not _dropping:
            logger.warning("run records are dropped: %d writes wait for object storage", len(_PENDING))
        _dropping = True
        return
    _dropping = False
    task = loop.create_task(factory())
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)


async def drain_run_captures(*, timeout_seconds: float | None = None) -> None:
    """Finish this loop's pending records, within a short deadline of their own; the rest are dropped."""

    loop = asyncio.get_running_loop()
    pending = {task for task in _PENDING if task.get_loop() is loop}
    if not pending:
        return
    _done, late = await asyncio.wait(pending, timeout=DRAIN_SECONDS if timeout_seconds is None else timeout_seconds)
    if late:
        logger.warning("%d run record(s) not kept: object storage is too slow", len(late))
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)


def _tool_write(
    entity_id: str, record_id: str, *, name: str, args: Any, result: Any, workspace_id: str | None,
) -> Callable[[], Awaitable[None]] | None:
    """The write that keeps this call, with everything it needs taken now; None when there is nothing to keep."""

    scope = _full_scope(entity_id, workspace_id)
    if scope is None:
        return None
    try:
        sent = _Snapshot(ARGS_LIMIT, ARGS_LIMIT)
        kept_args = sent.take(args or {})
        received = _Snapshot(RESULT_LIMIT_BYTES, RESULT_LIMIT_BYTES)
        kept_result = received.take("" if result is None else result)
    except Exception:  # noqa: BLE001 - a capture never fails the call it records
        logger.warning("tool capture failed run=%s id=%s", scope.workflow_run_id, record_id, exc_info=True)
        return None
    return lambda: _keep(
        entity_id, scope, "tool", record_id,
        lambda: _tool_record(name, kept_args, sent.cut, kept_result, received.cut),
    )


async def write_tool_capture(
    entity_id: str, record_id: str, *, name: str, args: Any, result: Any, workspace_id: str | None = None,
) -> None:
    """Keep one tool call's full record when the current run captures everything."""

    write = _tool_write(entity_id, record_id, name=name, args=args, result=result, workspace_id=workspace_id)
    if write is not None:
        await write()


def schedule_tool_capture(
    entity_id: str, record_id: str, *, name: str, args: Any, result: Any, workspace_id: str | None = None,
) -> None:
    """``write_tool_capture`` in the background."""

    write = _tool_write(entity_id, record_id, name=name, args=args, result=result, workspace_id=workspace_id)
    if write is not None:
        _schedule(write)


def capture_llm_round(
    usage: dict[str, Any], *, entity_id: str | None, model: str | None, messages: list, tools: list | None,
    content: Any, tool_calls: Any, workspace_id: str | None = None,
) -> None:
    """Give a full run's model round the id its token row will use, and keep the round's record.

    A round whose row is already on its way (the provider client's automatic
    record) keeps that row's id.
    """

    scope = _full_scope(entity_id, workspace_id)
    if scope is None or not entity_id:
        return
    try:
        from packages.core.models.base import generate_ulid

        record_id = str(usage.get("token_usage_log_id") or generate_ulid())
        call = _round(
            model=model, messages=messages or [], tools=tools, content=content, tool_calls=tool_calls, usage=usage,
        )
        usage["token_usage_log_id"] = record_id
        _schedule(lambda: _keep(entity_id, scope, "llm", record_id, lambda: _llm_record(call)))
    except Exception:  # noqa: BLE001 - a capture never fails the round it records
        logger.warning("llm capture failed run=%s", scope.workflow_run_id, exc_info=True)


# ── Reading and deleting them ──


async def _records(store: object_store.ObjectStore, entity_id: str, run_id: str) -> dict[str, tuple[str, str]]:
    """``{record id: (kind, object key)}``."""

    prefix = _prefix(entity_id, run_id)
    found: dict[str, tuple[str, str]] = {}
    for key in await store.list(prefix):
        kind, _, rest = key[len(prefix):].partition("/")
        name = rest.partition("/")[2]
        if kind in _KINDS and name.endswith(".json") and _ID.fullmatch(name[:-5]):
            found[name[:-5]] = (kind, key)
    return found


async def list_run_captures(entity_id: str, run_id: str) -> dict[str, str]:
    """``{record id: "tool" | "llm"}`` for every record the run kept. A storage outage raises."""

    store = object_store.object_store()
    if store is None:
        return {}
    async with asyncio.timeout(READ_SECONDS):
        return {record_id: found[0] for record_id, found in (await _records(store, entity_id, run_id)).items()}


async def load_run_capture(entity_id: str, run_id: str, record_id: str) -> dict[str, Any] | None:
    """One record of this run, opened.

    None: this run holds no such record (never kept, or purged).
    ValueError: the record is there and cannot be opened (changed, or another run's).
    Anything else (``CredentialError`` from the key provider, the store's own
    errors) is an outage that says nothing about the record; try again later.
    """
    store = object_store.object_store()
    if store is None:
        return None
    async with asyncio.timeout(READ_SECONDS):
        found = (await _records(store, entity_id, run_id)).get(record_id)
        blob = await store.get(found[1]) if found else None
        if blob is None:
            return None
        return json.loads(await object_store.run_io("read", _opened, blob, entity_id, run_id))


def _opened(blob: bytes, entity_id: str, run_id: str) -> bytes:
    return object_store.open_object(blob, entity_id=entity_id, purpose=_purpose(run_id))


async def purge_run_captures(entity_id: str, run_id: str) -> None:
    """Delete every record the run kept. Raises when that did not happen, so the run stays due."""

    prefix = _prefix(entity_id, run_id)
    store = object_store.object_store()
    if store is None:
        raise RuntimeError("object storage is not configured; nothing was deleted")
    async with asyncio.timeout(PURGE_SECONDS):
        await store.delete_prefix(prefix)


async def captured_runs() -> list[tuple[str, str]]:
    """``(entity id, run id)`` of every run with records in storage, whatever the database says."""

    store = object_store.object_store()
    if store is None:
        return []
    found: list[tuple[str, str]] = []
    async with asyncio.timeout(PURGE_SECONDS):
        for entity_folder in await store.list_folders(f"{_ROOT}/"):
            for run_folder in await store.list_folders(entity_folder):
                entity_id, run_id = run_folder.strip("/").split("/")[-2:]
                if _ID.fullmatch(entity_id) and _ID.fullmatch(run_id):
                    found.append((entity_id, run_id))
    return found


async def purge_orphaned_captures(entity_id: str, run_id: str) -> bool:
    """Delete the records of a run that keeps none, once nothing has been added for ``ORPHAN_AGE``."""

    prefix = _prefix(entity_id, run_id)
    store = object_store.object_store()
    if store is None:
        return False
    async with asyncio.timeout(READ_SECONDS):
        last = await store.last_written(prefix)
    if last is None or datetime.now(timezone.utc) - last < ORPHAN_AGE:
        return False
    await purge_run_captures(entity_id, run_id)
    return True


__all__ = [
    "RESULT_LIMIT_BYTES", "capture_llm_round", "captured_runs", "drain_run_captures", "list_run_captures",
    "load_run_capture", "purge_orphaned_captures", "purge_run_captures", "schedule_tool_capture",
    "write_tool_capture",
]
