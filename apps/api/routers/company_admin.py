"""Company admin: the baseline rules every Workspace stays within, and how the company's Workspaces are running.

For the company's admins (Settings › Company). Rules are read and changed with
``admin.settings``; the run overview reads with ``admin.audit``. A change of
rules is written to the audit log.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.deps import require_permission
from packages.core.database import get_db
from packages.core.models.user import Entity, User
from packages.core.permissions import Permission
from packages.core.services import company_rules
from packages.core.services.audit_service import log_action

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

OVERVIEW_MAX_WORKSPACES = 200


class CompanyRulesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # null for every model the platform offers.
    allowed_models: Optional[list[str]] = None
    # 0 standard, 1 own database, 2 own service; null for no limit.
    max_workspace_level: Optional[int] = None


async def _workspace_levels(db: AsyncSession, entity_id: str) -> dict[str, int]:
    """Each live Workspace's level: 2 with a service release, 1 with its own database, else 0."""
    from packages.core.models.workspace import Workspace
    from packages.core.models.workspace_runtime import WorkspaceRuntime

    rows = (await db.execute(
        select(Workspace.id, WorkspaceRuntime.service_version, WorkspaceRuntime.id)
        .outerjoin(WorkspaceRuntime, (WorkspaceRuntime.workspace_id == Workspace.id)
                   & WorkspaceRuntime.rehearsal_of.is_(None))
        .where(Workspace.entity_id == entity_id, Workspace.deleted_at.is_(None))
    )).all()
    return {ws: 2 if version else 1 if runtime else 0 for ws, version, runtime in rows}


async def _rules_answer(db: AsyncSession, entity_id: str) -> dict[str, Any]:
    settings = (await db.execute(select(Entity.settings).where(Entity.id == entity_id))).scalar_one_or_none()
    rules = company_rules.rules_from_settings(settings)
    highest = rules.get("max_workspace_level")
    levels = await _workspace_levels(db, entity_id) if highest is not None else {}
    return {
        "rules": {"allowed_models": rules.get("allowed_models"), "max_workspace_level": highest},
        "levels": {str(level): name for level, name in company_rules.LEVELS.items()},
        # The company's own chosen models that the allowed list leaves out: their calls would stop.
        "models_outside": company_rules.models_in_use_outside(settings, rules),
        # Workspaces already above the highest level: they keep what they have but cannot go further.
        "workspaces_above_level": sorted(ws for ws, level in levels.items() if highest is not None and level > highest),
    }


@router.get("/company-rules")
async def get_company_rules(
    user: User = Depends(require_permission(Permission.ADMIN_SETTINGS)),
    db: AsyncSession = Depends(get_db),
):
    """The company's baseline rules: allowed models and the highest Workspace level."""
    return await _rules_answer(db, user.entity_id)


@router.put("/company-rules")
async def put_company_rules(
    body: CompanyRulesBody,
    user: User = Depends(require_permission(Permission.ADMIN_SETTINGS)),
    db: AsyncSession = Depends(get_db),
):
    """Replace the company's baseline rules. A null rule removes it."""
    before = await company_rules.rules_for(db, user.entity_id)
    try:
        after = await company_rules.save_rules(db, user.entity_id, body.model_dump())
    except company_rules.CompanyRuleError as exc:
        raise HTTPException(422, {"code": exc.code, "message": exc.message}) from None
    if after != before:
        await log_action(db, user.entity_id, action="company_rules.changed", resource_type="entity",
                         resource_id=user.entity_id, user_id=user.id, details={"before": before, "after": after})
    await db.commit()
    return await _rules_answer(db, user.entity_id)


@router.get("/run-overview")
async def get_run_overview(
    days: int = Query(30, ge=1, le=90),
    user: User = Depends(require_permission(Permission.ADMIN_AUDIT)),
    db: AsyncSession = Depends(get_db),
):
    """How every Workspace in the company is running over the last ``days``.

    Per Workspace: its live runs and failure rate, credits, the three numbers
    of how steady its Flows are, how many limits set on those numbers are not
    kept, and its level. Workspaces with no runs in the window are listed with
    zeros, busiest first. At most 200 Workspaces.
    """
    from packages.core.models.workspace import Workspace
    from packages.core.models.workspace_stat import WorkspaceStat
    from packages.core.services import flow_quality
    from packages.core.services.run_health import workspace_run_health
    from packages.core.stats.service import value_limit_state

    until = datetime.now(timezone.utc)
    since = until - timedelta(days=days)
    workspaces = (await db.execute(
        select(Workspace.id, Workspace.name).where(Workspace.entity_id == user.entity_id,
                                                   Workspace.deleted_at.is_(None))
        .order_by(Workspace.created_at.desc()).limit(OVERVIEW_MAX_WORKSPACES + 1)
    )).all()
    complete = len(workspaces) <= OVERVIEW_MAX_WORKSPACES
    workspaces = workspaces[:OVERVIEW_MAX_WORKSPACES]
    ids = [ws for ws, _ in workspaces]
    health = await workspace_run_health(db, ids, since, until)
    levels = await _workspace_levels(db, user.entity_id)
    broken: dict[str, int] = {}
    for stat in (await db.execute(select(WorkspaceStat).where(
        WorkspaceStat.entity_id == user.entity_id, WorkspaceStat.workspace_id.in_(ids),
        WorkspaceStat.status == "active", WorkspaceStat.value_limit.is_not(None),
    ))).scalars():
        if value_limit_state(stat) == "broken":
            broken[stat.workspace_id] = broken.get(stat.workspace_id, 0) + 1
    rows = []
    for workspace_id, name in workspaces:
        run = health.get(workspace_id) or {}
        numbers = {}
        if run.get("runs"):
            per_flow, _ = await flow_quality.flow_numbers(
                db, entity_id=user.entity_id, workspace_id=workspace_id, since=since, until=until,
            )
            totals = flow_quality.total(per_flow).as_dict()
            numbers = {key: totals[key] for key in ("unattended_rate", "revision_rate", "cost_median", "cost_p90")}
        rows.append({
            "workspace_id": workspace_id, "name": name, "level": levels.get(workspace_id, 0),
            "runs": run.get("runs", 0), "completed": run.get("completed", 0), "failed": run.get("failed", 0),
            "failure_rate": run.get("failure_rate"), "platform_failed": run.get("platform_failed", 0),
            "credits": run.get("credits", 0), "credits_complete": run.get("credits_complete", True),
            "unattended_rate": numbers.get("unattended_rate"), "revision_rate": numbers.get("revision_rate"),
            "cost_median": numbers.get("cost_median"), "cost_p90": numbers.get("cost_p90"),
            "limits_broken": broken.get(workspace_id, 0),
        })
    rows.sort(key=lambda row: (-row["runs"], row["name"] or ""))
    totals = {key: sum(row[key] for row in rows) for key in ("runs", "completed", "failed", "credits", "limits_broken")}
    judged = totals["completed"] + totals["failed"]
    totals["failure_rate"] = totals["failed"] / judged if judged else None
    return {"days": days, "complete": complete, "workspaces": rows, "total": totals}
