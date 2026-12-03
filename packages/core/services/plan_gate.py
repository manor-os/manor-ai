"""
PlanGate — centralized plan permission enforcement.

Usage (FastAPI dependency):
    from apps.api.deps import require_plan

    @router.post("/workspaces")
    async def create_workspace(
        _gate=Depends(require_plan("workspaces")),
        ...
    ):

Usage (direct call — services, Celery tasks):
    from packages.core.services.plan_gate import check

    result = await check(db, entity_id, "ai_budget_usd")
    if not result.allowed:
        logger.warning("Budget exhausted: %s", result.message)

OSS mode: check() always returns allowed=True. Single bypass point.

Hot-path caching: positive (allowed=True) gate results are cached
in-process for ``_GATE_CACHE_TTL`` seconds keyed on (entity_id,
resource). Negative results are NEVER cached — auto-recharge / manual
top-ups should unblock the next call immediately. This is invisible to
callers: ``check()`` returns the same shape, just sometimes faster.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.plans import ai_credit_limits_enabled, is_cloud

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

Counter = Callable[[AsyncSession, str], Awaitable[int | float]]

_counters: dict[str, Counter] = {}


@dataclass
class GateResult:
    allowed: bool
    message: str = ""
    limit: int | float | None = None
    current: int | float | None = None
    plan: str = ""
    overage: bool = False
    resets_at: str | None = None
    kind: str = ""
    """``"trial_credit"`` when a sponsoring trial provider is the one refused."""


class WorkspacePlanLimitError(ValueError):
    """Raised when a transactional Workspace materialization exceeds plan."""

    def __init__(self, result: GateResult) -> None:
        super().__init__(result.message)
        self.detail = {
            "message": result.message,
            "limit": result.limit,
            "current": result.current,
            "plan": result.plan,
            "kind": "workspaces",
        }


# ---------------------------------------------------------------------------
# Counter registry — add new resource types here
# ---------------------------------------------------------------------------

def counter(resource: str):
    """Decorator to register a resource counter."""
    def wrap(fn: Counter) -> Counter:
        _counters[resource] = fn
        return fn
    return wrap


@counter("workspaces")
async def _count_workspaces(db: AsyncSession, entity_id: str) -> int:
    from packages.core.models.workspace import Workspace
    from packages.core.services.workspace_rehearsal_copy import not_a_rehearsal_copy

    q = select(func.count()).select_from(Workspace).where(
        Workspace.entity_id == entity_id,
        Workspace.status != "archived",
        # A trial copy is the platform's, removed within minutes: it never uses up a person's plan.
        not_a_rehearsal_copy(),
    )
    # Exclude legacy soft-deleted rows (deleted_at set but row still exists)
    if hasattr(Workspace, "deleted_at"):
        q = q.where(Workspace.deleted_at.is_(None))
    r = await db.execute(q)
    return r.scalar_one()


@counter("users")
async def _count_users(db: AsyncSession, entity_id: str) -> int:
    from packages.core.models.user import User, UserMembership
    r = await db.execute(
        select(func.count()).select_from(UserMembership)
        .join(User, User.id == UserMembership.user_id)
        .where(
            UserMembership.entity_id == entity_id,
            UserMembership.status == "active",
            UserMembership.deleted_at.is_(None),
            User.status == "active",
            User.deleted_at.is_(None),
        )
    )
    return r.scalar_one()


@counter("storage_mb")
async def _count_storage(db: AsyncSession, entity_id: str) -> float:
    from packages.core.models.chat_room import ChatRoom, ChatRoomFile, ChatRoomMessage
    from packages.core.models.user import User
    from packages.core.services.document_service import storage_usage

    size_bytes, _file_count = await storage_usage(db, entity_id)
    # Inline group copies live outside Documents but consume the same Entity
    # storage. Generated group Documents are already included above.
    personal_owner_ids = select(User.id).where(User.entity_id == entity_id)
    group_bytes = (await db.execute(
        select(func.coalesce(func.sum(ChatRoomFile.size), 0))
        .join(ChatRoomMessage, ChatRoomMessage.id == ChatRoomFile.message_id)
        .join(ChatRoom, ChatRoom.id == ChatRoomMessage.room_id)
        .where(
            ChatRoom.kind == "group",
            ChatRoomFile.document_id.is_(None),
            or_(ChatRoom.owner_entity_id == entity_id,
                ChatRoom.owner_user_id.in_(personal_owner_ids)),
        )
    )).scalar_one()
    return (size_bytes + int(group_bytes or 0)) / (1024 * 1024)


@counter("ai_budget_usd")
async def _count_ai_usage(db: AsyncSession, entity_id: str) -> float:
    """Return AI budget usage as a USD figure.

    If the entity has credit_grants, compare grants vs consumption and
    convert back to USD. Otherwise fall back to entity.settings for
    legacy deployments.
    """

    # Fallback: legacy entity.settings (no ledger activity at all)
    from packages.core.models.user import Entity
    r = await db.execute(select(Entity).where(Entity.id == entity_id))
    entity = r.scalar_one_or_none()
    if not entity:
        return 0.0
    return float((entity.settings or {}).get("ai_usage_usd", 0.0))


# ---------------------------------------------------------------------------
# Core gate
# ---------------------------------------------------------------------------

_LABELS = {
    "workspaces": "workspaces",
    "users": "team members",
    "storage_mb": "MB of knowledge base storage",
    "ai_budget_usd": "in AI budget",
}


# ── Hot-path cache for positive gate results ────────────────────────
#
# ``_preflight_credit_check`` runs on every LLM call. Positive gate
# caching is useful for slow-moving resources such as workspace counts.
# Do not cache ``ai_budget_usd`` positives: long or concurrent agent loops
# need fresh credit balances so exhausted accounts cannot keep spending
# during the cache TTL.
#
# Negatives are NEVER cached: a top-up or auto-recharge should unblock
# the very next call.

_GATE_CACHE_TTL = float(os.getenv("PLAN_GATE_CACHE_TTL_SECONDS", "10"))
_gate_cache: dict[tuple[str, str], tuple[GateResult, float]] = {}


def _cache_key(entity_id: str, resource: str) -> tuple[str, str]:
    return (entity_id, resource)


def invalidate_gate_cache(entity_id: Optional[str] = None) -> None:
    """Drop cached gate results.

    Pass ``entity_id`` to invalidate one tenant (e.g. after admin grants
    credits or changes plan). Call with no args to flush everything —
    rarely needed; mostly useful in tests."""
    if entity_id is None:
        _gate_cache.clear()
        return
    for key in list(_gate_cache.keys()):
        if key[0] == entity_id:
            _gate_cache.pop(key, None)


async def check(
    db: AsyncSession,
    entity_id: str,
    resource: str,
    *,
    use_cache: bool = True,
    workspace_id: str | None = None,
    amount: float = 0,
) -> GateResult:
    """Check if entity can use/create a resource under their plan.

    Works anywhere: FastAPI deps, service layer, Celery tasks.
    OSS mode always returns allowed=True.

    ``amount`` is what the caller is about to add (for ``storage_mb``, the MB
    a planned output will take): the entity is refused when ``current +
    amount`` would exceed the limit. Without it, reaching the limit refuses.

    For ``ai_budget_usd`` with a ``workspace_id`` the Workspace's payer is
    checked: the provider during a client delivery trial. A refusal of the
    provider comes back with ``kind="trial_credit"``.
    """
    if not is_cloud():
        return GateResult(allowed=True)
    if resource == "ai_budget_usd" and not ai_credit_limits_enabled():
        return GateResult(allowed=True)
    if resource == "ai_budget_usd" and workspace_id:
        from packages.core.services.billing_payer import TrialSponsorUnavailable, payer_entity_id
        from packages.core.services.credit_reservations import TRIAL_CREDIT_MESSAGE

        try:
            payer = await payer_entity_id(db, entity_id, workspace_id)
        except TrialSponsorUnavailable:
            return GateResult(allowed=False, message=TRIAL_CREDIT_MESSAGE, kind="trial_credit")
        if payer != entity_id:
            result = await check(db, payer, resource, use_cache=use_cache)
            if not result.allowed:
                result = replace(result, message=TRIAL_CREDIT_MESSAGE, kind="trial_credit")
            return result

    # A positive result for one amount says nothing about a larger one.
    cacheable = use_cache and resource != "ai_budget_usd" and not amount

    # Cache lookup — positive results only, TTL gated.
    key = _cache_key(entity_id, resource)
    cached = _gate_cache.get(key) if cacheable else None
    if cached is not None:
        result, expires_at = cached
        if time.monotonic() < expires_at:
            return result
        # Expired — drop and fall through to the live check.
        _gate_cache.pop(key, None)

    from packages.core.services.plan_enforcement import get_entity_plan

    plan = await get_entity_plan(db, entity_id)
    plan_name = plan.get("name", "Free")
    limit = plan.get(resource)

    # For AI budget: if entity has credit_grants, use grant total as limit
    if resource == "ai_budget_usd":
        pass

    # None = unlimited (Enterprise, or resource not capped)
    if limit is None:
        result = GateResult(allowed=True)
        if cacheable:
            _gate_cache[key] = (result, time.monotonic() + _GATE_CACHE_TTL)
        return result

    count_fn = _counters.get(resource)
    if not count_fn:
        raise ValueError(f"No counter registered for resource: {resource}")

    current = await count_fn(db, entity_id)

    if (current + amount > limit) if amount else current >= limit:
        label = _LABELS.get(resource, resource)
        if resource == "ai_budget_usd":
            from packages.core.services.billing_service import CREDITS_PER_USD
            credits_limit = int(limit * CREDITS_PER_USD)
            credits_used = int(current * CREDITS_PER_USD)
            return GateResult(
                allowed=False,
                message=(
                    f"You've used all {credits_limit:,} credits on the {plan_name} plan. "
                    f"Purchase more credits or upgrade your plan to continue."
                ),
                limit=credits_limit, current=credits_used, plan=plan_name,
            )
        return GateResult(
            allowed=False,
            message=f"You've reached the {plan_name} plan limit of {limit} {label}. Upgrade for more.",
            limit=limit, current=current, plan=plan_name,
        )

    result = GateResult(allowed=True, limit=limit, current=current, plan=plan_name)
    if cacheable:
        _gate_cache[key] = (result, time.monotonic() + _GATE_CACHE_TTL)
    return result


async def enforce_workspace_capacity(
    db: AsyncSession,
    entity_id: str,
) -> None:
    """Serialize Workspace count checks with creation/restoration.

    The entity row is the tenant-scoped mutex. The count must be live while
    that lock is held; a cached positive result is not safe for a quota write.
    OSS/local mode remains unlimited.
    """
    if not is_cloud():
        return

    from packages.core.models.user import Entity

    locked_entity_id = (await db.execute(
        select(Entity.id).where(Entity.id == entity_id).with_for_update()
    )).scalar_one_or_none()
    if locked_entity_id is None:
        raise ValueError("Entity not found")

    result = await check(
        db,
        entity_id,
        "workspaces",
        use_cache=False,
    )
    if not result.allowed:
        raise WorkspacePlanLimitError(result)
