from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from packages.core.ai.runtime.sources import (
    RUNTIME_CHAT_SOURCE,
    RUNTIME_PLAN_EXECUTOR_SOURCE,
    RUNTIME_SYSTEM_SOURCE,
)

_BILLING_CONTEXT_KEYS = {
    "user_id",
    "agent_id",
    "workspace_id",
    "conversation_id",
    "suppress",
    "byok",
    "payer_entity_id",
    "operation_id",
    "task_id",
}

_SYSTEM_TASK_USER_IDS = {"ai-agent"}


@dataclass(frozen=True)
class RuntimeBillingContextHandle:
    """Opaque handle for a Runtime-owned low-level billing context binding."""

    context: Any
    token: Any


@dataclass(frozen=True)
class RuntimeResolvedBillingScope:
    """Resolved owner scope for Runtime billing helpers."""

    entity_id: str | None
    workspace_id: str | None = None
    user_id: str | None = None
    byok: bool = False
    payer_entity_id: str | None = None
    """Who pays, when already resolved; ``entity_id`` stays the data owner."""


def _normalized_billable_user_id(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text or text in _SYSTEM_TASK_USER_IDS:
        return None
    return text


def _row_value(row: Any | None, key: str, index: int | None = None) -> Any | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    mapping = getattr(row, "_mapping", None)
    if mapping is not None and key in mapping:
        return mapping[key]
    value = getattr(row, key, None)
    if value is not None:
        return value
    if index is not None:
        try:
            return row[index]
        except Exception:
            return None
    return None


def runtime_task_billable_user_id(task_or_row: Any | None) -> str | None:
    """Return the real user whose preferences and credits own task execution."""

    for key in ("creator_id", "owner_id", "assignee_id", "user_id"):
        user_id = _normalized_billable_user_id(_row_value(task_or_row, key))
        if user_id:
            return user_id
    return None


async def runtime_resolve_task_billable_user_id(
    db: Any,
    task_or_row: Any | None,
) -> str | None:
    """Resolve a Task's billable User, including trusted legacy recovery."""

    task_id = _normalized_billable_user_id(_row_value(task_or_row, "id"))
    if not db or not task_id:
        return runtime_task_billable_user_id(task_or_row)

    from packages.core.services.task_requester_identity import (
        resolve_task_execution_user_id,
    )

    return await resolve_task_execution_user_id(db, task_or_row)


def runtime_ensure_billing_context(
    entity_id: str,
    source: str = RUNTIME_SYSTEM_SOURCE,
    **kwargs: Any,
) -> None:
    """Set the LLM billing context through the Runtime boundary."""

    from packages.core.ai.llm_client import ensure_billing_context

    billing_kwargs = {
        key: value
        for key, value in kwargs.items()
        if key in _BILLING_CONTEXT_KEYS
    }
    ensure_billing_context(entity_id, source=source, **billing_kwargs)


def runtime_usage_subsource_scope(name: str):
    """Record a sub-agent's LLM usage apart from its caller's.

    Calls in the scope are logged as ``<caller source>.<name>`` while the
    caller's billing context still decides payer, BYOK and credits.
    """

    from packages.core.ai.llm_client import llm_usage_subsource_scope

    return llm_usage_subsource_scope(name)


def runtime_llm_billing_context(
    entity_id: str,
    *,
    user_id: str | None = None,
    agent_id: str | None = None,
    workspace_id: str | None = None,
    conversation_id: str | None = None,
    source: str = RUNTIME_SYSTEM_SOURCE,
    byok: bool = False,
    payer_entity_id: str | None = None,
    task_id: str | None = None,
    operation_id: str | None = None,
):
    """Return the async LLM billing context manager through the Runtime boundary."""

    from packages.core.ai.llm_client import llm_billing_context

    return llm_billing_context(
        entity_id,
        user_id=user_id,
        agent_id=agent_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        source=source,
        byok=byok,
        payer_entity_id=payer_entity_id,
        task_id=task_id,
        operation_id=operation_id,
    )


def runtime_set_callback_settled_billing_context(
    entity_id: str,
    *,
    user_id: str | None = None,
    agent_id: str | None = None,
    workspace_id: str | None = None,
    conversation_id: str | None = None,
    source: str = RUNTIME_CHAT_SOURCE,
    payer_entity_id: str | None = None,
    operation_id: str | None = None,
    task_id: str | None = None,
) -> RuntimeBillingContextHandle:
    """Bind a billing context whose loop rounds settle through their own callbacks.

    Automatic recording stays on for every call outside a round, and a round's
    call is left to its settle callback (see ``llm_round_settled_by_callback_scope``).
    ``payer_entity_id`` pins the credit gate to the payer the loop's callbacks charge.
    """

    from packages.core.ai.llm_client import (
        LLMBillingContext,
        _billing_ctx_var,
        inherited_billing_task_id,
    )

    context = LLMBillingContext(
        entity_id=entity_id,
        user_id=user_id,
        agent_id=agent_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        source=source,
        durable_per_call=True,
        payer_entity_id=payer_entity_id,
        operation_id=operation_id,
        task_id=inherited_billing_task_id(entity_id, task_id),
    )
    return RuntimeBillingContextHandle(
        context=context,
        token=_billing_ctx_var.set(context),
    )


def runtime_set_suppressed_billing_context(
    entity_id: str,
    *,
    user_id: str | None = None,
    agent_id: str | None = None,
    workspace_id: str | None = None,
    conversation_id: str | None = None,
    source: str = RUNTIME_CHAT_SOURCE,
    durable_per_call: bool = False,
    payer_entity_id: str | None = None,
    task_id: str | None = None,
) -> RuntimeBillingContextHandle:
    """Bind a suppressing billing context for callers with custom billing.

    Pass the payer the custom billing charges so the credit preflight gates
    the same entity.
    """

    from packages.core.ai.llm_client import (
        LLMBillingContext,
        _billing_ctx_var,
        inherited_billing_task_id,
    )

    context = LLMBillingContext(
        entity_id=entity_id,
        user_id=user_id,
        agent_id=agent_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        source=source,
        suppress=True,
        durable_per_call=durable_per_call,
        payer_entity_id=payer_entity_id,
        task_id=inherited_billing_task_id(entity_id, task_id),
    )
    return RuntimeBillingContextHandle(
        context=context,
        token=_billing_ctx_var.set(context),
    )


@contextmanager
def runtime_durable_loop_billing(
    *,
    source_prefix: str,
    entity_id: str,
    user_id: str | None,
    agent_id: str | None,
    workspace_id: str | None,
    conversation_id: str | None,
    fallback_model: str | None,
    payer_entity_id: str | None = None,
    source: str | None = None,
    operation_id: str | None = None,
    task_id: str | None = None,
) -> Iterator[tuple[Callable[..., Any], Callable[..., Any]]]:
    """Per-call reserve/settle billing for one invocation of an agent loop.

    Yields the ``(reserve, settle)`` callbacks for the loop's
    ``on_llm_call_before`` / ``on_llm_usage_settled`` and binds a
    callback-settled billing context around it: each round's provider call
    reserves before it runs and is charged once by its settlement, while
    calls outside a round keep their automatic record. ``source_prefix``
    must be unique per invocation, so provider work repeated after a crash
    is charged again rather than hidden by an earlier settlement fence.
    ``payer_entity_id`` pins who pays in both the callbacks and the context.
    """
    from packages.core.ai.llm_client import inherited_billing_task_id
    from packages.core.services.usage_service import build_durable_llm_billing_callbacks

    task_id = inherited_billing_task_id(entity_id, task_id)
    reserve_llm_call, settle_llm_call = build_durable_llm_billing_callbacks(
        source_prefix=source_prefix,
        entity_id=entity_id,
        user_id=user_id,
        agent_id=agent_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        fallback_model=fallback_model,
        payer_entity_id=payer_entity_id,
        source=source,
        operation_id=operation_id,
        task_id=task_id,
    )
    context_kwargs: dict[str, Any] = {}
    if source:
        context_kwargs["source"] = source
    billing_handle = runtime_set_callback_settled_billing_context(
        entity_id,
        user_id=user_id,
        agent_id=agent_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        payer_entity_id=payer_entity_id,
        operation_id=operation_id,
        task_id=task_id,
        **context_kwargs,
    )
    try:
        yield reserve_llm_call, settle_llm_call
    finally:
        runtime_release_billing_context(billing_handle)


def runtime_release_billing_context(handle: RuntimeBillingContextHandle | None) -> None:
    """Release a billing context handle created by Runtime billing helpers."""

    if handle is None:
        return

    from packages.core.ai.llm_client import _billing_ctx_var, release_billing_in_flight

    release_billing_in_flight(handle.context)
    _billing_ctx_var.reset(handle.token)


def runtime_bound_billing_payer(entity_id: str | None, workspace_id: str | None) -> str | None:
    """The payer pinned on the bound billing context for this scope, if any."""

    from packages.core.ai.llm_client import _billing_ctx_var

    bound = _billing_ctx_var.get()
    if bound is None or bound.entity_id != entity_id or bound.workspace_id != workspace_id:
        return None
    return bound.payer_entity_id


def runtime_current_billing_context() -> Any | None:
    """Return the current low-level billing context without exposing its storage."""

    from packages.core.ai.llm_client import _billing_ctx_var

    return _billing_ctx_var.get()


def runtime_current_billing_operation_id(entity_id: str | None) -> str | None:
    """The run id the bound billing context attributes calls to, for ``entity_id``.

    Only a context for the same data owner counts, so a call on another
    entity's data is never tied to this run.
    """

    context = runtime_current_billing_context()
    if context is None or not entity_id or getattr(context, "entity_id", None) != entity_id:
        return None
    return getattr(context, "operation_id", None) or None


def runtime_current_billing_task_id(entity_id: str | None) -> str | None:
    """The Task the bound billing context attributes calls to, for ``entity_id``.

    ``entity_id`` may be the context's data owner or its pinned payer; a call
    for any other entity is never tied to this Task.
    """

    context = runtime_current_billing_context()
    if context is None or not entity_id:
        return None
    if entity_id not in (getattr(context, "entity_id", None), getattr(context, "payer_entity_id", None)):
        return None
    return getattr(context, "task_id", None) or None


async def runtime_assert_credit_available(
    entity_id: str,
    *,
    source: str = RUNTIME_SYSTEM_SOURCE,
    **kwargs: Any,
) -> None:
    """Run the platform credit preflight through the Runtime billing boundary."""

    from packages.core.ai.llm_client import assert_credit_available

    await assert_credit_available(entity_id, source=source, **kwargs)


async def runtime_ensure_workspace_billing_context(
    db: Any,
    workspace_id: str | None,
    *,
    source: str,
) -> str | None:
    """Resolve workspace ownership and bind Runtime billing context."""

    if not db or not workspace_id:
        return None

    from sqlalchemy import select

    from packages.core.models.workspace import Workspace

    entity_id = (
        await db.execute(
            select(Workspace.entity_id).where(
                Workspace.id == workspace_id,
                Workspace.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if entity_id:
        runtime_ensure_billing_context(
            entity_id,
            source=source,
            workspace_id=workspace_id,
        )
    return entity_id


def runtime_ensure_plan_billing_context(
    plan: Any,
    *,
    source: str,
    user_id: str | None = None,
    byok: bool = False,
) -> RuntimeResolvedBillingScope:
    """Resolve an execution plan owner and bind Runtime billing context."""

    scope = RuntimeResolvedBillingScope(
        entity_id=str(getattr(plan, "entity_id", "") or "") or None,
        workspace_id=str(getattr(plan, "workspace_id", "") or "") or None,
        user_id=str(user_id or getattr(plan, "user_id", "") or "") or None,
        byok=byok,
    )
    _bind_resolved_billing_scope(scope, source=source)
    return scope


def runtime_ensure_plan_executor_billing_context(plan: Any) -> RuntimeResolvedBillingScope:
    """Bind billing context for a PlanExecutor cycle."""

    return runtime_ensure_plan_billing_context(plan, source=RUNTIME_PLAN_EXECUTOR_SOURCE)


def _billing_scope_from_row(row: Any | None) -> RuntimeResolvedBillingScope:
    if row is None:
        return RuntimeResolvedBillingScope(entity_id=None, workspace_id=None)
    entity_id = _row_value(row, "entity_id", 0)
    workspace_id = _row_value(row, "workspace_id", 1)
    user_id = runtime_task_billable_user_id(row)
    if user_id is None:
        user_id = _normalized_billable_user_id(_row_value(row, "user_id", 2))
    return RuntimeResolvedBillingScope(
        entity_id=str(entity_id) if entity_id else None,
        workspace_id=str(workspace_id) if workspace_id else None,
        user_id=user_id,
    )


def _bind_resolved_billing_scope(
    scope: RuntimeResolvedBillingScope,
    *,
    source: str,
    task_id: str | None = None,
) -> None:
    if not scope.entity_id:
        return
    kwargs: dict[str, Any] = {
        "workspace_id": scope.workspace_id,
    }
    if task_id:
        kwargs["task_id"] = task_id
    if scope.user_id:
        kwargs["user_id"] = scope.user_id
    if scope.byok:
        kwargs["byok"] = True
    if scope.payer_entity_id:
        kwargs["payer_entity_id"] = scope.payer_entity_id
    runtime_ensure_billing_context(
        scope.entity_id,
        source=source,
        **kwargs,
    )


async def _resolve_scope_byok(
    db: Any,
    scope: RuntimeResolvedBillingScope,
    *,
    model_role: str | None,
) -> RuntimeResolvedBillingScope:
    if not model_role or not scope.entity_id:
        return scope
    from packages.core.services.billing_payer import TrialSponsorUnavailable, payer_entity_id

    try:
        payer = await payer_entity_id(db, scope.entity_id, scope.workspace_id)
    except TrialSponsorUnavailable:
        # No BYOK either: the credit preflight refuses the run as a trial.
        return scope
    scope = RuntimeResolvedBillingScope(
        entity_id=scope.entity_id,
        workspace_id=scope.workspace_id,
        user_id=scope.user_id,
        payer_entity_id=payer if payer != scope.entity_id else None,
    )
    try:
        from packages.core.services.model_resolver import resolve_llm_metadata_for_user

        # The payer's keys decide BYOK: in a trial the provider pays.
        metadata = await resolve_llm_metadata_for_user(
            model_role,
            user_id=scope.user_id,
            entity_id=scope.entity_id,
            workspace_id=scope.workspace_id,
            db=db,
        )
    except Exception:
        return scope
    from packages.core.ai.llm_client import metadata_has_native_byok

    # Metadata can list other providers' keys without one for this role's model.
    if not metadata_has_native_byok(metadata):
        return scope
    return RuntimeResolvedBillingScope(
        entity_id=scope.entity_id,
        workspace_id=scope.workspace_id,
        user_id=scope.user_id,
        byok=True,
        payer_entity_id=scope.payer_entity_id,
    )


async def runtime_ensure_goal_billing_context(
    db: Any,
    goal_id: str | None,
    *,
    source: str,
) -> RuntimeResolvedBillingScope:
    """Resolve a goal owner and bind Runtime billing context."""

    if not db or not goal_id:
        return RuntimeResolvedBillingScope(entity_id=None, workspace_id=None)

    from sqlalchemy import select

    from packages.core.models.goal import Goal

    result = await db.execute(
        select(Goal.entity_id, Goal.workspace_id).where(Goal.id == goal_id)
    )
    scope = _billing_scope_from_row(result.first())
    _bind_resolved_billing_scope(scope, source=source)
    return scope


async def runtime_ensure_task_billing_context(
    db: Any,
    task_id: str | None,
    *,
    source: str,
    model_role: str | None = None,
) -> RuntimeResolvedBillingScope:
    """Resolve a task owner and bind Runtime billing context."""

    if not db or not task_id:
        return RuntimeResolvedBillingScope(entity_id=None, workspace_id=None)

    from sqlalchemy import select

    from packages.core.models.task import Task

    result = await db.execute(
        select(
            Task.entity_id,
            Task.workspace_id,
            Task.creator_id,
            Task.owner_id,
            Task.assignee_id,
            Task.id,
            Task.details,
        ).where(Task.id == task_id)
    )
    row = result.first()
    scope = _billing_scope_from_row(row)
    resolved_user_id = await runtime_resolve_task_billable_user_id(db, row)
    scope = RuntimeResolvedBillingScope(
        entity_id=scope.entity_id,
        workspace_id=scope.workspace_id,
        user_id=resolved_user_id,
    )
    scope = await _resolve_scope_byok(db, scope, model_role=model_role)
    _bind_resolved_billing_scope(scope, source=source, task_id=task_id)
    return scope


def runtime_is_byok_call_active() -> bool:
    """Return whether the current low-level LLM call is using BYOK routing."""

    from packages.core.ai.llm_client import _is_byok_call

    return bool(_is_byok_call.get(False))
