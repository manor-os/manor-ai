"""Audit log service — create and query audit entries."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models.audit import AuditLog
from packages.core.models.base import generate_ulid


async def log_action(
    db: AsyncSession,
    entity_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str] = None,
    user_id: Optional[str] = None,
    details: Optional[dict] = None,
    ip_address: Optional[str] = None,
) -> AuditLog:
    """Insert a new audit log entry."""
    entry = AuditLog(
        id=generate_ulid(),
        entity_id=entity_id,
        user_id=user_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=details or {},
        ip_address=ip_address,
    )
    db.add(entry)
    await db.flush()
    return entry


AI_ACTOR = "ai"


def ai_actor_details(context: Any) -> dict[str, Any]:
    """Who acted when an AI tool did it: the Agent and the conversation, task or run it was working in.

    Merged into an audit entry's ``details`` under ``by: "ai"``; the entry's
    ``user_id`` stays the person the AI was working for, when there is one.
    """
    fields = {
        "agent_id": getattr(context, "agent_id", None),
        "conversation_id": getattr(context, "conversation_id", None),
        "task_id": getattr(context, "task_id", None),
        "workflow_run_id": getattr(context, "workflow_run_id", None),
        "tool_call_id": getattr(context, "runtime_tool_call_id", None),
    }
    return {"by": AI_ACTOR, **{key: value for key, value in fields.items() if value}}


async def log_ai_action(
    db: AsyncSession,
    entity_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    *,
    context: Any,
    details: Optional[dict] = None,
) -> AuditLog:
    """Audit something an AI tool did, on behalf of the person in ``context`` (if any)."""
    return await log_action(
        db, entity_id, action, resource_type, resource_id,
        user_id=getattr(context, "user_id", None) or None,
        details={**(details or {}), **ai_actor_details(context)},
    )


async def list_audit_logs(
    db: AsyncSession,
    entity_id: str,
    action: Optional[str] = None,
    resource_type: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    user_id: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    by: Optional[str] = None,
) -> tuple[list[AuditLog], int]:
    """Return paginated audit logs for an entity, plus total count.

    ``action`` ending in ``.*`` matches every action under that prefix
    (``workspace_database.*``); ``since`` is inclusive and ``until`` exclusive.
    ``by`` is ``"ai"`` for what AI tools did, ``"person"`` for everything else.
    """
    filters = [AuditLog.entity_id == entity_id]
    if action:
        filters.append(AuditLog.action.startswith(action[:-1]) if action.endswith(".*") else AuditLog.action == action)
    if resource_type:
        filters.append(AuditLog.resource_type == resource_type)
    if user_id:
        filters.append(AuditLog.user_id == user_id)
    if by == AI_ACTOR:
        filters.append(AuditLog.details["by"].astext == AI_ACTOR)
    elif by == "person":
        filters.append(func.coalesce(AuditLog.details["by"].astext, "") != AI_ACTOR)
    if since is not None:
        filters.append(AuditLog.created_at >= since)
    if until is not None:
        filters.append(AuditLog.created_at < until)
    base = select(AuditLog).where(*filters)
    count_q = select(func.count()).select_from(AuditLog).where(*filters)

    total = (await db.execute(count_q)).scalar() or 0
    rows = (
        await db.execute(
            base.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()

    return list(rows), total
