"""Who asked for a configuration change: a person's request, an agent, an
install, a Blueprint upgrade or the system itself.

The REST auth dependency binds the request's origin; the agent tool runner,
installs and upgrades narrow it with ``use_change_origin``. Writers never
pass it around: ``change_log.record_change`` reads ``current_change_origin()``.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
from typing import Any, Callable, Iterator, Mapping

CHANGE_SOURCES = ("ui", "mcp", "agent", "blueprint_upgrade", "api", "system", "install")
ACTOR_KINDS = ("user", "agent", "system")
CONTEXT_KEYS = (
    "task_id", "workflow_run_id", "conversation_id", "on_behalf_of_user_id",
    "upgrade_id", "install_id", "support_session", "draft_id",
)
_FIELDS = {"source", "actor_kind", "actor_id", "actor_client", "context"}


@dataclass(frozen=True)
class ChangeOrigin:
    source: str = "system"
    actor_kind: str = "system"
    actor_id: str | None = None
    actor_client: str | None = None
    context: Mapping[str, str] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {
            "source": self.source, "actor_kind": self.actor_kind, "actor_id": self.actor_id,
            "actor_client": self.actor_client, "context": dict(self.context),
        }


_SYSTEM = ChangeOrigin()
_current: ContextVar[ChangeOrigin] = ContextVar("manor_change_origin", default=_SYSTEM)


def current_change_origin() -> ChangeOrigin:
    return _current.get()


def clean_context(values: Mapping[str, Any] | None) -> dict[str, str]:
    return {
        key: str(value) for key, value in (values or {}).items()
        if key in CONTEXT_KEYS and value not in (None, "")
    }


def _overridden(origin: ChangeOrigin, overrides: Mapping[str, Any]) -> ChangeOrigin:
    unknown = set(overrides) - _FIELDS
    if unknown:
        raise TypeError(f"unknown change origin fields: {sorted(unknown)}")
    source = overrides.get("source", origin.source)
    if source not in CHANGE_SOURCES:
        raise ValueError(f"unknown change source {source!r}")
    actor_kind = overrides.get("actor_kind", origin.actor_kind)
    if actor_kind not in ACTOR_KINDS:
        raise ValueError(f"unknown actor kind {actor_kind!r}")
    return replace(
        origin, source=source, actor_kind=actor_kind,
        actor_id=overrides.get("actor_id", origin.actor_id),
        actor_client=overrides.get("actor_client", origin.actor_client),
        context={**origin.context, **clean_context(overrides.get("context"))},
    )


@contextmanager
def use_change_origin(**overrides: Any) -> Iterator[ChangeOrigin]:
    token = _current.set(_overridden(_current.get(), overrides))
    try:
        yield _current.get()
    finally:
        _current.reset(token)


@contextmanager
def install_origin() -> Iterator[ChangeOrigin]:
    """Everything written inside is one install; a nested installer joins the
    install already running."""
    from packages.core.models.base import generate_ulid

    current = _current.get()
    running = current.context.get("install_id") if current.source == "install" else None
    with use_change_origin(source="install", context={"install_id": running or generate_ulid()}) as origin:
        yield origin


def runs_as_install(writer: Callable) -> Callable:
    """Every row ``writer`` leaves is part of one install (``install_origin``)."""
    @wraps(writer)
    async def scoped(*args: Any, **kwargs: Any):
        with install_origin():
            return await writer(*args, **kwargs)

    return scoped


def runs_as_blueprint_upgrade(*, new_upgrade: bool) -> Callable[[Callable], Callable]:
    """Every row ``writer`` leaves is part of a Blueprint update or its undo,
    made by its ``by_user_id``. A new upgrade gets its id here; the writer
    reads it from the origin's context."""
    def decorate(writer: Callable) -> Callable:
        @wraps(writer)
        async def scoped(db: Any, **kwargs: Any):
            from packages.core.models.base import generate_ulid

            overrides: dict[str, Any] = {"source": "blueprint_upgrade"}
            if kwargs.get("by_user_id"):
                overrides |= {"actor_kind": "user", "actor_id": str(kwargs["by_user_id"])}
            if new_upgrade:
                overrides["context"] = {"upgrade_id": generate_ulid()}
            with use_change_origin(**overrides):
                return await writer(db, **kwargs)

        return scoped

    return decorate


@contextmanager
def request_origin_scope() -> Iterator[None]:
    """One request's origin never outlives it (test clients and ManorApi run
    the app in the caller's task)."""
    token = _current.set(_SYSTEM)
    try:
        yield
    finally:
        _current.reset(token)


def origin_from_claims(claims: Mapping[str, Any]) -> ChangeOrigin:
    act = claims.get("act") if isinstance(claims.get("act"), Mapping) else {}
    acting = str(act.get("sub") or "")
    client = str(claims.get("azp") or "") or None
    context: dict[str, Any] = {}
    if acting.startswith("mcp:") or (client or "").startswith("pat:"):
        # A personal access token only reaches the MCP endpoint.
        source = "mcp"
        client = client or acting[len("mcp:"):] or None
    elif claims.get("typ") == "impersonation":
        source = "ui"
        context["support_session"] = claims.get("impersonation_session_id")
    elif client:
        source = "api"
    else:
        source = "ui"
    return ChangeOrigin(
        source=source, actor_kind="user", actor_id=str(claims.get("sub") or "") or None,
        actor_client=client, context=clean_context(context),
    )


def bind_request_origin(claims: Mapping[str, Any]) -> None:
    _current.set(origin_from_claims(claims))


def request_origin(request: Any) -> ChangeOrigin:
    return origin_from_claims(getattr(request.state, "auth_claims", None) or {})


def is_mcp_request(request: Any) -> bool:
    return request_origin(request).source == "mcp"


@dataclass(frozen=True)
class RevertingChange:
    change_id: str
    target_kind: str
    target_id: str


_reverting: ContextVar[RevertingChange | None] = ContextVar("manor_reverting_change", default=None)


def current_reverting_change() -> RevertingChange | None:
    return _reverting.get()


@contextmanager
def reverting_change(change_id: str, *, target_kind: str, target_id: str) -> Iterator[None]:
    """Rows of ``target_kind``/``target_id`` written inside undo ``change_id``.

    It outlives the request origin scope, so the routes an undo calls in
    process inherit it; rows they write about other items (a schedule that
    follows a Flow binding) are not undos and stay unmarked.
    """
    token = _reverting.set(RevertingChange(change_id, target_kind, str(target_id)))
    try:
        yield
    finally:
        _reverting.reset(token)


def person_decision(user_id: str | None, *, conversation_id: str | None = None) -> dict[str, Any]:
    """Overrides for a change a person decided (a card they approved, words they
    said), even when an agent run carries it out."""
    current = current_change_origin()
    return {
        "source": "ui" if current.source in {"agent", "system"} else current.source,
        "actor_kind": "user", "actor_id": user_id or current.actor_id,
        "context": {"conversation_id": conversation_id},
    }
