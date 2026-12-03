"""Admin endpoints — audit logs, entity settings, user preferences."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.services.audit_service import AI_ACTOR, list_audit_logs, log_action
from packages.core.services.settings_service import (
    get_entity_settings,
    get_user_preferences,
    update_entity_settings,
    update_user_preferences,
)
from apps.api.deps import get_current_user, require_permission
from packages.core.permissions import Permission

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


# ── Schemas ──

class AuditLogResponse(BaseModel):
    id: str
    entity_id: str | None = None
    user_id: str | None = None
    # Who that person is, when they are a member of this company.
    user_name: str | None = None
    user_email: str | None = None
    # "ai" when an AI tool did it (the person above is who it worked for), else "person".
    actor: str = "person"
    agent_id: str | None = None
    agent_name: str | None = None
    action: str
    resource_type: str | None = None
    resource_id: str | None = None
    details: dict = {}
    ip_address: str | None = None
    created_at: datetime


class AuditLogListResponse(BaseModel):
    items: list[AuditLogResponse]
    total: int


class AuditLogCreateRequest(BaseModel):
    action: str
    resource_type: str
    resource_id: str | None = None
    details: dict = {}


class SettingsResponse(BaseModel):
    settings: dict


class PreferencesResponse(BaseModel):
    preferences: dict


# ── Audit logs ──

@router.get("/audit-logs", response_model=AuditLogListResponse)
async def get_audit_logs(
    action: Optional[str] = Query(None, description="An action, or a prefix ending in .* (workspace_database.*)."),
    resource_type: Optional[str] = Query(None),
    user_id: Optional[str] = Query(None, description="Only what this person did."),
    since: Optional[datetime] = Query(None),
    until: Optional[datetime] = Query(None),
    by: Optional[Literal["ai", "person"]] = Query(None, description="Only what AI tools did, or only what people did."),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user: User = Depends(require_permission(Permission.ADMIN_AUDIT)),
    db: AsyncSession = Depends(get_db),
):
    """List audit logs for the current entity, newest first, with who did each."""
    items, total = await list_audit_logs(
        db, user.entity_id,
        action=action, resource_type=resource_type, user_id=user_id, since=since, until=until, by=by,
        limit=limit, offset=offset,
    )
    people = await _people(db, user.entity_id, {e.user_id for e in items if e.user_id})
    agents = await _agents(db, user.entity_id, items)
    return AuditLogListResponse(
        items=[_audit_entry(e, people, agents) for e in items],
        total=total,
    )


AUDIT_EXPORT_MAX_ROWS = 50_000


@router.get("/audit-logs/export")
async def export_audit_logs(
    action: Optional[str] = Query(None),
    resource_type: Optional[str] = Query(None),
    user_id: Optional[str] = Query(None),
    since: Optional[datetime] = Query(None),
    until: Optional[datetime] = Query(None),
    by: Optional[Literal["ai", "person"]] = Query(None),
    user: User = Depends(require_permission(Permission.ADMIN_AUDIT)),
    db: AsyncSession = Depends(get_db),
):
    """The same audit entries as a CSV file, newest first, at most 50,000 rows. The export is itself audited."""
    import csv
    import io
    import json

    from fastapi.responses import Response

    items, total = await list_audit_logs(
        db, user.entity_id,
        action=action, resource_type=resource_type, user_id=user_id, since=since, until=until, by=by,
        limit=AUDIT_EXPORT_MAX_ROWS, offset=0,
    )
    people = await _people(db, user.entity_id, {e.user_id for e in items if e.user_id})
    agents = await _agents(db, user.entity_id, items)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["time", "by", "agent", "person", "email", "action", "resource_type", "resource_id",
                     "ip_address", "details"])
    for entry in items:
        name, email = people.get(entry.user_id or "", ("", ""))
        actor, agent_id = _actor(entry)
        writer.writerow([
            entry.created_at.isoformat() if entry.created_at else "", actor,
            agents.get(agent_id or "", agent_id or ""), name, email, entry.action,
            entry.resource_type or "", entry.resource_id or "", entry.ip_address or "",
            json.dumps(entry.details or {}, ensure_ascii=False, default=str),
        ])
    await log_action(
        db, user.entity_id, action="audit.exported", resource_type="audit_log", user_id=user.id,
        details={"rows": len(items), "total": total, "filters": {
            key: value for key, value in {
                "action": action, "resource_type": resource_type, "user_id": user_id,
                "since": since.isoformat() if since else None, "until": until.isoformat() if until else None,
                "by": by,
            }.items() if value
        }},
    )
    await db.commit()
    headers = {"Content-Disposition": 'attachment; filename="audit-log.csv"', "Cache-Control": "no-store"}
    if total > len(items):
        headers["X-Manor-Truncated"] = str(total)
    # A byte-order mark so spreadsheet apps read the names as UTF-8.
    return Response(content="\ufeff" + buffer.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)


async def _people(db: AsyncSession, entity_id: str, user_ids: set[str]) -> dict[str, tuple[str, str]]:
    """Display name and email of the people named in audit entries, limited to this company's members."""
    if not user_ids:
        return {}
    from sqlalchemy import select

    from packages.core.models.user import UserMembership

    rows = (await db.execute(
        select(User.id, User.display_name, User.email)
        .join(UserMembership, UserMembership.user_id == User.id)
        .where(User.id.in_(user_ids), UserMembership.entity_id == entity_id)
    )).all()
    return {row[0]: (row[1] or row[2] or "", row[2] or "") for row in rows}


def _actor(e) -> tuple[str, str | None]:
    """("ai", agent id) for what an AI tool did, ("person", None) otherwise."""
    details = e.details or {}
    if details.get("by") == AI_ACTOR:
        return AI_ACTOR, str(details.get("agent_id") or "") or None
    return "person", None


async def _agents(db: AsyncSession, entity_id: str, entries) -> dict[str, str]:
    """Names of the company's Agents named in AI audit entries."""
    ids = {agent_id for agent_id in (_actor(e)[1] for e in entries) if agent_id}
    if not ids:
        return {}
    from sqlalchemy import select

    from packages.core.models.workspace import Agent

    rows = (await db.execute(
        select(Agent.id, Agent.name).where(Agent.id.in_(ids), Agent.entity_id == entity_id)
    )).all()
    return {row[0]: row[1] or "" for row in rows}


def _audit_entry(e, people: dict[str, tuple[str, str]], agents: dict[str, str] | None = None) -> "AuditLogResponse":
    name, email = people.get(e.user_id or "", (None, None))
    actor, agent_id = _actor(e)
    return AuditLogResponse(
        id=e.id, entity_id=e.entity_id, user_id=e.user_id, user_name=name or None, user_email=email or None,
        actor=actor, agent_id=agent_id, agent_name=(agents or {}).get(agent_id or "") or None,
        action=e.action, resource_type=e.resource_type,
        resource_id=e.resource_id, details=e.details or {},
        ip_address=e.ip_address, created_at=e.created_at,
    )


@router.post("/audit-logs", response_model=AuditLogResponse, status_code=201)
async def create_audit_log(
    req: AuditLogCreateRequest,
    user: User = Depends(require_permission(Permission.ADMIN_AUDIT)),
    db: AsyncSession = Depends(get_db),
):
    """Create an audit log entry (also useful for testing)."""
    entry = await log_action(
        db, user.entity_id,
        action=req.action,
        resource_type=req.resource_type,
        resource_id=req.resource_id,
        user_id=user.id,
        details=req.details,
    )
    return AuditLogResponse(
        id=entry.id, entity_id=entry.entity_id, user_id=entry.user_id,
        action=entry.action, resource_type=entry.resource_type,
        resource_id=entry.resource_id, details=entry.details or {},
        ip_address=entry.ip_address, created_at=entry.created_at,
    )


# ── Change history ──

@router.get("/changes")
async def get_change_history(
    resource_type: str = Query(...),
    resource_id: str = Query(...),
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(require_permission(Permission.ADMIN_AUDIT)),
    db: AsyncSession = Depends(get_db),
):
    """Get field-level change history for any resource."""
    from packages.core.services.change_tracker import get_change_history as _get_history
    history = await _get_history(db, user.entity_id, resource_type, resource_id, limit=limit)
    return {"items": history, "total": len(history)}


# ── Entity settings ──

@router.get("/settings")
async def get_settings(
    user: User = Depends(require_permission(Permission.ADMIN_SETTINGS)),
    db: AsyncSession = Depends(get_db),
):
    """Get entity-level settings (flat dict)."""
    settings = await get_entity_settings(db, user.entity_id)
    return {**settings, "settings": settings}


@router.put("/settings")
async def put_settings(
    body: dict,
    user: User = Depends(require_permission(Permission.ADMIN_SETTINGS)),
    db: AsyncSession = Depends(get_db),
):
    """Partial merge into entity settings (flat dict)."""
    from packages.core.governance.approval_policy_service import ProtectedApprovalSettingsError
    try:
        settings = await update_entity_settings(db, user.entity_id, body)
    except ProtectedApprovalSettingsError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {**settings, "settings": settings}


# ── User preferences ──

@router.get("/preferences")
async def get_preferences(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get current user's preferences (flat dict)."""
    preferences = await get_user_preferences(db, user.id)
    return {**preferences, "preferences": preferences}


@router.put("/preferences")
async def put_preferences(
    body: dict,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Partial merge into user preferences (flat dict)."""
    from packages.core.governance.approval_policy_service import ProtectedApprovalSettingsError
    try:
        preferences = await update_user_preferences(db, user.id, body)
    except ProtectedApprovalSettingsError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {**preferences, "preferences": preferences}
