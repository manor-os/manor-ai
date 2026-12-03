"""Workspace governance endpoints — read / write the policy + audit log.

Endpoints (all under ``/api/v1/workspaces/{workspace_id}/governance``):

  GET  /             current policy + revision number
  PUT  /             upsert policy (writes a revision row atomically)
  GET  /revisions    audit chain — newest first

The policy fields mirror ``WorkspacePolicy``; the router is just a
thin pydantic shell over the dataclass so the OpenAPI spec stays
self-documenting.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.deps import get_current_user, require_workspace_readable
from packages.core.change_log import record_change
from packages.core.database import get_db
from packages.core.governance import (
    PolicyError,
    get_policy,
    list_revisions,
    update_policy,
)
from packages.core.governance.policy import policy_from_dict, policy_to_dict
from packages.core.models.governance import GovernancePolicy
from packages.core.models.user import User
from packages.core.services.entity_service import get_workspace
from packages.core.services.workspace_access import (
    lock_workspace_access_boundary,
    user_can_manage_workspace,
)
from sqlalchemy import select

router = APIRouter(
    prefix="/api/v1/workspaces/{workspace_id}/governance",
    tags=["governance"],
)


# ── Models ────────────────────────────────────────────────────────────

class PolicyBody(BaseModel):
    """Only outer governance limits are writable through this endpoint."""

    model_config = ConfigDict(extra="forbid")
    max_risk_level: str = "high"
    budget_caps_per_kind: dict[str, int] = Field(default_factory=dict)


_EDITABLE_POLICY_KEYS = tuple(PolicyBody.model_fields)


class PolicyResponse(BaseModel):
    workspace_id: str
    revision: int
    policy: dict
    updated_by: Optional[str] = None
    updated_at: Optional[datetime] = None


class UpdatePolicyRequest(BaseModel):
    policy: PolicyBody
    change_summary: Optional[str] = None


class RevisionResponse(BaseModel):
    revision: int
    policy: dict
    change_summary: Optional[str] = None
    changed_by: Optional[str] = None
    created_at: datetime


# ── Helpers ───────────────────────────────────────────────────────────

async def _require_workspace(db: AsyncSession, workspace_id: str, user: User):
    """The Workspace, when ``user`` may read it (404 otherwise).

    Policy and its audit chain belong to the Workspace: a members-only
    Workspace shows them to its own members only.
    """
    ws = await get_workspace(db, workspace_id, user.entity_id)
    if not ws:
        raise HTTPException(404, "Workspace not found")
    await require_workspace_readable(db, user, workspace_id)
    return ws


async def _require_workspace_manage(
    db: AsyncSession,
    workspace_id: str,
    user: User,
):
    workspace = await lock_workspace_access_boundary(
        db,
        workspace_id=workspace_id,
        entity_id=user.entity_id,
    )
    if workspace is None or workspace.deleted_at is not None:
        raise HTTPException(404, "Workspace not found")
    if await user_can_manage_workspace(
        db,
        workspace_id=workspace_id,
        user_id=user.id,
        entity_role=user.role,
    ):
        return workspace
    # A caller who cannot even read the Workspace learns nothing about it.
    await require_workspace_readable(db, user, workspace_id)
    raise HTTPException(
        403,
        "Only an entity owner/admin or the workspace owner can manage governance",
    )


async def _current_row(db: AsyncSession, workspace_id: str) -> Optional[GovernancePolicy]:
    return (await db.execute(
        select(GovernancePolicy).where(
            GovernancePolicy.workspace_id == workspace_id
        )
    )).scalar_one_or_none()


# ── Endpoints ─────────────────────────────────────────────────────────

@router.get("", response_model=PolicyResponse)
async def get_workspace_policy(
    workspace_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Current policy + revision number. Returns the default permissive
    policy at revision=0 if the operator hasn't customised one yet."""
    await _require_workspace(db, workspace_id, user)
    policy = await get_policy(db, workspace_id)
    row = await _current_row(db, workspace_id)
    return PolicyResponse(
        workspace_id=workspace_id,
        revision=row.revision if row else 0,
        policy=policy_to_dict(policy),
        updated_by=row.updated_by if row else None,
        updated_at=row.updated_at if row else None,
    )


@router.put("", response_model=PolicyResponse)
async def put_workspace_policy(
    workspace_id: str,
    req: UpdatePolicyRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upsert the policy + write an audit revision atomically."""
    await _require_workspace_manage(db, workspace_id, user)
    current = await get_policy(db, workspace_id)
    # Approval configuration has its own root/local CAS contract. Updating
    # budgets must preserve it, including rules derived from Workspace sources.
    new_policy = replace(current, **req.policy.model_dump())
    # The Workspace row is locked and every local policy writer takes it first,
    # so the stored policy (not the cached one) is what this edit replaces.
    stored = (await db.execute(
        select(GovernancePolicy.policy).where(GovernancePolicy.workspace_id == workspace_id)
    )).scalar_one_or_none()
    previous = policy_to_dict(policy_from_dict(stored)) if stored else policy_to_dict(current)
    try:
        row = await update_policy(
            db,
            entity_id=user.entity_id,
            workspace_id=workspace_id,
            policy=new_policy,
            changed_by=user.id,
            change_summary=req.change_summary,
        )
    except PolicyError as exc:
        raise HTTPException(400, str(exc))
    await db.refresh(row)
    # Only this route is logged as its own kind; an applied draft or a repair
    # carries its governance change inside the Workspace change row.
    before = {key: previous.get(key) for key in _EDITABLE_POLICY_KEYS}
    after = {key: (row.policy or {}).get(key) for key in _EDITABLE_POLICY_KEYS}
    if before != after:
        await record_change(
            db, target_kind="governance_policy", target_id=workspace_id, workspace_id=workspace_id,
            entity_id=user.entity_id, revision=row.revision, operation="update",
            before=before, after=after,
            summary=req.change_summary or "Changed the Workspace's risk limits and budgets",
        )
    response = PolicyResponse(
        workspace_id=row.workspace_id,
        revision=row.revision,
        policy=row.policy,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )
    await db.commit()
    return response


@router.get("/standing-grants")
@router.delete("/standing-grants/{kind}/{value}")
@router.get("/approval-matrix")
@router.put("/approval-matrix")
async def retired_approval_configuration(
    workspace_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_workspace(db, workspace_id, user)
    raise HTTPException(410, detail={
        "code": "approval_configuration_retired",
        "message": "Refresh the client and use Execution & approvals settings.",
    })


@router.get("/revisions", response_model=list[RevisionResponse])
async def list_policy_revisions(
    workspace_id: str,
    limit: int = Query(50, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Audit log — newest revision first."""
    await _require_workspace(db, workspace_id, user)
    revs = await list_revisions(db, workspace_id, limit=limit)
    return [
        RevisionResponse(
            revision=r.revision,
            policy=r.policy,
            change_summary=r.change_summary,
            changed_by=r.changed_by,
            created_at=r.created_at,
        )
        for r in revs
    ]
