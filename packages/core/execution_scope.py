"""Where a piece of work runs: its Workflow run and step, its Task, its Workspace, and its mode.

The scope is a ContextVar. Writers that attribute work (usage rows, tool-call
rows, ledger events, webhooks) read ``current_scope()`` instead of each caller
passing ids. A Workflow run never crosses Celery as a scope: only its run id
does, and ``scope_for_run`` rebuilds the scope from the run row at the entry.

Threads: ``asyncio.to_thread`` copies the context, so the scope follows the
work. ``loop.run_in_executor`` and a bare ``ThreadPoolExecutor`` do not; code
that attributes work on those must run it with ``contextvars.copy_context().run``.

``bind_scope`` overwrites fields until the enclosing ``use_scope()`` or
``@scoped`` coroutine exits. Call it only inside one: outside, the change
outlives the caller.
"""
from __future__ import annotations

import contextvars
import copy
import dataclasses
import functools
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterator, Literal, Mapping, TypeVar

ExecutionMode = Literal["live", "test"]
CaptureMode = Literal["summary", "full"]

TEST_WORKSPACE_KIND = "test"
"""``Workspace.kind`` of a hidden test Workspace (C). Work in one always counts as test work."""

RUNTIME_CONTEXT_KEY = "_workflow_runtime_context"
"""The server-owned part of ``workflow_runs.trigger_data``; callers can never set it."""
CAPTURE_CONTEXT_KEY = "capture"
CAPTURE_EXPIRED = "expired"
"""What the context of a run past its ``CAPTURE_TTL`` says in place of ``full``: it records
nothing more (a resumed run would leave records no purge finds), and its trace can say why."""
TEST_ATTEMPT_CONTEXT_KEY = "test_attempt_id"

TEST_ATTEMPT_METADATA_KEY = "test_attempt_id"
TEST_RUN_METADATA_KEY = "test_run_id"
"""Keys a test conversation's ``Conversation.meta`` carries (written by C)."""

_MODES = ("live", "test")
_CAPTURES = ("summary", "full")

CAPTURE_TTL = timedelta(days=7)
"""How long a full record is kept after its run started."""


@dataclass(frozen=True)
class ExecutionScope:
    workflow_run_id: str | None = None
    step_id: str | None = None
    task_id: str | None = None
    workspace_id: str | None = None
    execution_mode: ExecutionMode = "live"
    test_run_id: str | None = None
    test_attempt_id: str | None = None
    capture: CaptureMode = "summary"
    capture_expires_at: str | None = None
    """When a full record ends (ISO 8601, with its zone); without one nothing is recorded in full."""

    def records_fully(self, now: datetime | None = None) -> bool:
        """Whether a full record may be written now. A run outlives its expiry when it is paused or long."""
        if self.capture != "full" or not self.capture_expires_at:
            return False
        try:
            return (now or datetime.now(timezone.utc)) < datetime.fromisoformat(self.capture_expires_at)
        except (TypeError, ValueError):  # not a date, or one without its zone
            return False

    def to_params(self) -> dict[str, str]:
        """JSON-safe params for work that settles later; empty ids are left out."""
        return {key: value for key, value in dataclasses.asdict(self).items() if value}


_SCOPE: contextvars.ContextVar[ExecutionScope] = contextvars.ContextVar(
    "manor_execution_scope", default=ExecutionScope(),
)


def _text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _checked(scope: ExecutionScope) -> ExecutionScope:
    if scope.execution_mode not in _MODES:
        raise ValueError(f"unknown execution_mode {scope.execution_mode!r}")
    if scope.capture not in _CAPTURES:
        raise ValueError(f"unknown capture {scope.capture!r}")
    return scope


def current_scope() -> ExecutionScope:
    return _SCOPE.get()


@contextmanager
def use_scope(base: ExecutionScope | None = None, /, **overrides: Any) -> Iterator[ExecutionScope]:
    """Run the body in ``base`` (default: the current scope) with ``overrides``; restored on exit."""
    scope = _checked(dataclasses.replace(base if base is not None else _SCOPE.get(), **overrides))
    token = _SCOPE.set(scope)
    try:
        yield scope
    finally:
        _SCOPE.reset(token)


def bind_scope(**overrides: Any) -> ExecutionScope:
    """Overwrite fields of the current scope until the enclosing ``use_scope``/``scoped`` exits."""
    scope = _checked(dataclasses.replace(_SCOPE.get(), **overrides))
    _SCOPE.set(scope)
    return scope


_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])


def scoped(fn: _F) -> _F:
    """Run a coroutine function in its own scope frame, so ``bind_scope`` inside it never leaks."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        with use_scope():
            return await fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def scope_from_params(data: Mapping[str, Any] | None) -> ExecutionScope:
    """The scope ``to_params`` archived; unknown modes fall back to live and summary."""
    data = data or {}
    mode = _text(data.get("execution_mode"))
    capture = _text(data.get("capture"))
    return ExecutionScope(
        workflow_run_id=_text(data.get("workflow_run_id")),
        step_id=_text(data.get("step_id")),
        task_id=_text(data.get("task_id")),
        workspace_id=_text(data.get("workspace_id")),
        execution_mode=mode if mode in _MODES else "live",  # type: ignore[arg-type]
        test_run_id=_text(data.get("test_run_id")),
        test_attempt_id=_text(data.get("test_attempt_id")),
        capture=capture if capture in _CAPTURES else "summary",  # type: ignore[arg-type]
        capture_expires_at=_text(data.get("capture_expires_at")),
    )


def run_runtime_context(run: Any) -> dict[str, Any]:
    trigger = getattr(run, "trigger_data", None)
    context = trigger.get(RUNTIME_CONTEXT_KEY) if isinstance(trigger, dict) else None
    return context if isinstance(context, dict) else {}


def keeps_full_record(run: Any, now: datetime | None = None) -> bool:
    """Whether the run records everything now.

    The expiry column decides with the context: a purge clears both, but a
    writer that read ``trigger_data`` before it can put ``full`` back.
    """
    if run_runtime_context(run).get(CAPTURE_CONTEXT_KEY) != "full":
        return False
    expires_at = getattr(run, "capture_expires_at", None)
    if not isinstance(expires_at, datetime):
        return False
    if expires_at.tzinfo is None:  # the column keeps its zone; a stand-in may not
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) < expires_at


def scope_for_run(run: Any, *, now: datetime | None = None) -> ExecutionScope:
    """The scope a ``workflow_runs`` row runs in: its columns and its server-owned context only."""
    context = run_runtime_context(run)
    mode = _text(getattr(run, "execution_mode", None))
    full = keeps_full_record(run, now)
    return ExecutionScope(
        workflow_run_id=_text(getattr(run, "id", None)),
        task_id=_text(context.get("task_id")),
        workspace_id=_text(getattr(run, "workspace_id", None)),
        execution_mode="test" if mode == "test" else "live",
        test_run_id=_text(getattr(run, "test_run_id", None)),
        test_attempt_id=_text(context.get(TEST_ATTEMPT_CONTEXT_KEY)),
        capture="full" if full else "summary",
        capture_expires_at=run.capture_expires_at.isoformat() if full else None,
    )


def run_mode_columns(
    source: Any = None,
    *,
    execution_mode: str = "live",
    test_run_id: str | None = None,
    capture: str = "summary",
    now: datetime | None = None,
) -> dict[str, Any]:
    """The mode columns of a new run row: those of ``source`` (the run it retries or belongs to), or as given.

    Every row that captures everything gets its own expiry, so the purge finds each one's records.
    A source whose own record has expired passes none on.
    """
    if source is not None:
        scope = scope_for_run(source, now=now)
        execution_mode, test_run_id, capture = scope.execution_mode, scope.test_run_id, scope.capture
    if execution_mode not in _MODES:
        raise ValueError(f"unknown execution_mode {execution_mode!r}")
    if capture not in _CAPTURES:
        raise ValueError(f"unknown capture {capture!r}")
    expires = (now or datetime.now(timezone.utc)) + CAPTURE_TTL if capture == "full" else None
    return {"execution_mode": execution_mode, "test_run_id": test_run_id, "capture_expires_at": expires}


def run_context_for_capture(context: Mapping[str, Any] | None, capture: str) -> dict[str, Any]:
    """A new run's server-owned context: ``capture`` alone decides what the run records.

    It is set together with the row's expiry; a context that asked for a full
    record by itself would leave records no purge ever finds.
    """
    trusted = {key: copy.deepcopy(value) for key, value in (context or {}).items() if key != CAPTURE_CONTEXT_KEY}
    return {**trusted, CAPTURE_CONTEXT_KEY: "full"} if capture == "full" else trusted


def carry_run_mode(run: Any, source: Any) -> None:
    """Give an uncommitted new run the mode of ``source``, the run whose work it starts over."""
    for column, value in run_mode_columns(source).items():
        setattr(run, column, value)
    context = run_context_for_capture(run_runtime_context(run), scope_for_run(source).capture)
    attempt = scope_for_run(source).test_attempt_id
    if attempt:
        context[TEST_ATTEMPT_CONTEXT_KEY] = attempt
    if context:
        run.trigger_data = {**(run.trigger_data or {}), RUNTIME_CONTEXT_KEY: context}


def is_test_scope(scope: ExecutionScope, workspace: Any = None) -> bool:
    """Test work: a test scope, a test run, or anything in a test Workspace. Every writer that skips test work asks this."""
    if scope.execution_mode == "test" or scope.test_run_id:
        return True
    return workspace is not None and getattr(workspace, "kind", None) == TEST_WORKSPACE_KIND


async def is_test_run(db: Any, run: Any) -> bool:
    """A run that is test work: by its own mode, or because its Workspace is a test Workspace."""
    if is_test_scope(scope_for_run(run)):
        return True
    workspace_id = _text(getattr(run, "workspace_id", None))
    if not workspace_id:
        return False
    from sqlalchemy import select

    from packages.core.models.workspace import Workspace

    kind = await db.scalar(select(Workspace.kind).where(Workspace.id == workspace_id))
    return kind == TEST_WORKSPACE_KIND


def chat_turn_scope_overrides(meta: Mapping[str, Any] | None, *, workspace_id: str | None) -> dict[str, Any]:
    """The scope a Workspace chat turn runs in: test only when its conversation is a test conversation."""
    meta = meta if isinstance(meta, Mapping) else {}
    attempt = _text(meta.get(TEST_ATTEMPT_METADATA_KEY))
    if attempt is None:
        return {}
    return {
        "execution_mode": "test",
        "test_attempt_id": attempt,
        "test_run_id": _text(meta.get(TEST_RUN_METADATA_KEY)),
        "workspace_id": workspace_id,
    }
