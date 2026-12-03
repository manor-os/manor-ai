"""Who created, or now owns, an installed Workspace.

Precedence: ``settings.created_by_user_id``; then the earliest owner seat;
then the earliest seat. Seats from external collaboration grants never count.
A candidate counts only while its user exists.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import DateTime, String, case, cast, column, func, literal, null, select, union_all
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models.user import User
from packages.core.models.workspace import WorkspaceStaff


async def workspace_creator_users(db: AsyncSession, workspaces: list[Any]) -> dict[str, User]:
    """Each Workspace's creator, in one statement.

    Every candidate is ranked: the recorded creator first, then owner seats,
    then other seats, each kind earliest first. Postgres keeps each
    Workspace's best-ranked candidate whose user exists.
    """
    workspace_ids = [ws.id for ws in workspaces if getattr(ws, "id", None)]
    if not workspace_ids:
        return {}

    configured_ids: dict[str, str] = {}
    for ws in workspaces:
        if not getattr(ws, "id", None):
            continue
        settings = ws.settings if isinstance(getattr(ws, "settings", None), dict) else {}
        user_id = settings.get("created_by_user_id")
        if isinstance(user_id, str) and user_id:
            configured_ids[ws.id] = user_id

    # The recorded creators travel as two arrays, so the statement's shape,
    # and its compiled form, stays the same whatever the list holds.
    recorded = func.unnest(
        literal(list(configured_ids), ARRAY(String)),
        literal(list(configured_ids.values()), ARRAY(String)),
    ).table_valued(column("workspace_id", String), column("user_id", String)).render_derived(name="recorded")
    candidates = union_all(
        select(
            recorded.c.workspace_id,
            recorded.c.user_id,
            literal(0).label("rank"),
            cast(null(), DateTime(timezone=True)).label("seated_at"),
            cast(null(), String).label("seat_id"),
        ),
        # A seat stands for its user, or else whoever added it. Seats derived
        # from an external collaboration grant never stand in for the
        # customer's own creator/owner.
        select(
            WorkspaceStaff.workspace_id.label("workspace_id"),
            func.coalesce(
                func.nullif(WorkspaceStaff.user_id, ""), func.nullif(WorkspaceStaff.added_by, ""),
            ).label("user_id"),
            case((WorkspaceStaff.role == "owner", 1), else_=2).label("rank"),
            func.coalesce(WorkspaceStaff.added_at, WorkspaceStaff.created_at).label("seated_at"),
            WorkspaceStaff.id.label("seat_id"),
        ).where(
            WorkspaceStaff.workspace_id.in_(workspace_ids),
            WorkspaceStaff.collaboration_id.is_(None),
        ),
    ).subquery("candidates")
    rows = await db.execute(
        select(candidates.c.workspace_id, User)
        .join(User, User.id == candidates.c.user_id)
        .where(User.deleted_at.is_(None))
        .distinct(candidates.c.workspace_id)
        .order_by(
            candidates.c.workspace_id,
            candidates.c.rank,
            candidates.c.seated_at.asc().nulls_last(),
            candidates.c.seat_id,
        )
    )
    return {workspace_id: user for workspace_id, user in rows.all()}
