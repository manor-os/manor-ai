"""
Plan enforcement — metering and usage summaries.

For plan limit checks, use plan_gate.check() instead.

This module keeps:
  - get_entity_plan() — shared helper for loading an entity's plan
  - record_ai_cost()  — post-usage metering (records actual spend)
  - get_usage_summary() — billing UI data
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.plans import (
    ai_credit_limits_enabled,
    canonical_plan_id,
    get_plan,
    is_cloud,
    is_dev,
)
from packages.core.services.billing_service import AI_MARGIN, CREDITS_PER_USD

def _plan_credit_amount(plan: dict[str, Any]) -> int:
    credits = int(plan.get("credit_amount") or 0)
    if credits > 0:
        return credits
    budget_usd = plan.get("ai_budget_usd") or 0
    return int(float(budget_usd) * CREDITS_PER_USD) if budget_usd else 0


async def credit_usage_totals(db: AsyncSession, entity_id: str) -> dict[str, int | float]:
    """Return entity-level credit usage without depending on Cloud grant ledgers."""
    from packages.core.models.billing import CreditReservation, CreditUsageLog

    # Usage and the active reservations in one read.
    usage_row = (await db.execute(
        select(
            func.coalesce(func.sum(CreditUsageLog.total_credit), 0).label("credits_used"),
            func.coalesce(func.sum(CreditUsageLog.total_tokens), 0).label("tokens_used"),
            func.coalesce(func.sum(CreditUsageLog.cost_usd), 0).label("cost_usd"),
            select(func.coalesce(func.sum(CreditReservation.amount_credits), 0))
            .where(
                CreditReservation.entity_id == entity_id,
                CreditReservation.status == "active",
            )
            .scalar_subquery()
            .label("credits_reserved"),
        ).where(CreditUsageLog.entity_id == entity_id)
    )).one()
    return {
        "credits_used": int(usage_row.credits_used or 0),
        "tokens_used": int(usage_row.tokens_used or 0),
        "cost_usd": round(float(usage_row.cost_usd or 0), 6),
        "credits_reserved": int(usage_row.credits_reserved or 0),
    }


async def get_entity_plan(db: AsyncSession, entity_id: str, *, entity: Any = None) -> dict[str, Any]:
    """Load the entity's current plan; ``entity`` is its row when already read."""
    if not is_cloud():
        from packages.core.constants.plans import OSS_PLAN
        return OSS_PLAN

    from packages.core.constants.plans import ensure_plans_fresh
    from packages.core.models.user import Entity

    await ensure_plans_fresh(db)
    if entity is None:
        entity = (await db.execute(select(Entity).where(Entity.id == entity_id))).scalar_one_or_none()
    if not entity:
        return get_plan("plan_free")
    plan_id = entity.plan_id or (entity.settings or {}).get("plan", "plan_free")
    return get_plan(plan_id)




async def record_ai_cost(
    db: AsyncSession, entity_id: str,
    provider_cost_usd: float, model: str | None = None,
) -> dict[str, Any]:
    """Record AI usage cost and check budget.

    Args:
        provider_cost_usd: actual cost to the LLM provider
        model: model ID for logging

    Returns:
        {"allowed": True, "billed": float} or {"allowed": False, "message": "..."}
    """
    billed = provider_cost_usd * (1 + AI_MARGIN)

    from packages.core.models.user import Entity
    result = await db.execute(select(Entity).where(Entity.id == entity_id))
    entity = result.scalar_one_or_none()
    if not entity:
        return {"allowed": True, "billed": billed}

    settings = dict(entity.settings or {})
    current_usage = float(settings.get("ai_usage_usd", 0.0))
    new_usage = current_usage + billed

    plan_id = entity.plan_id or settings.get("plan", "plan_free")
    plan = get_plan(plan_id)
    credit_limits_enabled = ai_credit_limits_enabled()
    budget = plan.get("ai_budget_usd") if credit_limits_enabled else None

    # Check if over budget
    if budget is not None and new_usage > budget and not plan.get("ai_overage"):
        credits_limit = int(budget * CREDITS_PER_USD)
        return {
            "allowed": False,
            "message": f"You've used all {credits_limit:,} credits on the {plan.get('name', 'current')} plan. Purchase more credits or upgrade to continue.",
            "billed": billed,
        }

    # Record usage. Increment in SQL: this row was read without a lock, and
    # writing the whole settings dict back could erase a concurrent
    # webhook's Stripe subscription state.
    from packages.core.services.entity_settings import (
        increment_entity_settings_counters,
    )
    await increment_entity_settings_counters(
        db,
        entity_id,
        {"ai_usage_usd": billed, "ai_provider_cost_usd": provider_cost_usd},
        round_digits=4,
    )

    return {
        "allowed": True,
        "billed": round(billed, 4),
        "total_usage": round(new_usage, 4),
        "budget": budget,
        "overage": budget is not None and new_usage > budget,
    }


async def get_usage_summary(
    db: AsyncSession, entity_id: str, *, balance: Any = None, entity: Any = None,
) -> dict[str, Any]:
    """Get current plan usage summary for the billing UI.

    ``balance`` and ``entity`` are this entity's credit balance and row when
    the caller already read them in the same request; they are read here
    otherwise.
    """
    from packages.core.models.user import Entity
    if entity is None:
        entity = (await db.execute(select(Entity).where(Entity.id == entity_id))).scalar_one_or_none()
    plan = await get_entity_plan(db, entity_id, entity=entity)
    credit_limits_enabled = ai_credit_limits_enabled()
    settings = dict(entity.settings) if entity and entity.settings else {}

    budget_usd = plan.get("ai_budget_usd") if credit_limits_enabled else None
    plan_credits = _plan_credit_amount(plan)
    usage_usd = float(settings.get("ai_usage_usd", 0.0))

    budget_credits: int | None = None
    usage_credits = 0
    credits_reserved = 0

    # Credits: Cloud checks credit_grants first (admin grants, invite bonuses),
    # then falls back to plan/settings totals. OSS keeps only the fallback path.

    if budget_credits is None:
        usage_totals = await credit_usage_totals(db, entity_id)
        if credit_limits_enabled:
            settings_total_credits = int(settings.get("total_credits", 0) or 0)
            budget_credits = settings_total_credits or (plan_credits if plan_credits else None)
        usage_credits = int(usage_totals["credits_used"]) + int(usage_totals["credits_reserved"])
        credits_reserved = int(usage_totals["credits_reserved"])

    return {
        "plan": plan.get("name", "Free"),
        "plan_id": canonical_plan_id(entity.plan_id or settings.get("plan", "plan_free")) if entity else "plan_free",
        "billing_mode": "cloud" if is_cloud() else "dev" if is_dev() else "oss",
        "ai_credits_unlimited": not credit_limits_enabled,
        "ai_budget_usd": budget_usd,
        "ai_usage_usd": round(usage_usd, 2),
        "ai_provider_cost_usd": round(float(settings.get("ai_provider_cost_usd", 0.0)), 2),
        "ai_margin_pct": int(AI_MARGIN * 100),
        "ai_overage_allowed": plan.get("ai_overage", False),
        "credits_total": budget_credits,
        "credits_used": usage_credits,
        "credits_reserved": credits_reserved,
        "credits_remaining": (
            None if budget_credits is None else max(0, budget_credits - usage_credits)
        ),
        "workspaces_limit": plan.get("workspaces"),
        "users_limit": plan.get("users"),
        "storage_mb_limit": plan.get("storage_mb"),
        "billing_cycle_start": settings.get("billing_cycle_start"),
    }
