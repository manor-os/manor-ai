"""Whether a company's plan includes a named feature (``features.<name>`` on the plan).

A plan row that says nothing about a feature (a catalog seeded before it)
follows the plan's built-in default in ``constants.plans``; what staff set on
the row, true or false, wins. Self-hosted (OSS) deployments have no plans:
every feature is included.
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

# A Workspace's own database and its own service (levels 1 and 2).
WORKSPACE_RUNTIME = "workspace_runtime"
WORKSPACE_RUNTIME_REQUIRED = (
    "plan_required",
    "A Workspace's own database and its own service come with the Pro plan and above. "
    "Upgrade your plan to use them.",
)


async def plan_includes(db: AsyncSession, entity_id: str, feature: str) -> bool:
    from packages.core.constants.plans import is_cloud

    if not is_cloud():
        return True
    from packages.core.constants.plans import _FALLBACK_PLANS, canonical_plan_id, ensure_plans_fresh, get_plan
    from packages.core.models.user import Entity

    entity = await db.get(Entity, entity_id)
    if entity is None:
        return False
    plan_id = canonical_plan_id(entity.plan_id or (entity.settings or {}).get("plan")) or "plan_free"
    await ensure_plans_fresh(db)
    features = get_plan(plan_id).get("features") or {}
    if feature in features:
        return bool(features[feature])
    return bool((_FALLBACK_PLANS.get(plan_id, {}).get("features") or {}).get(feature))
