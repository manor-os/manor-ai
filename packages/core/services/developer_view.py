"""Developer view: a per-person display preference.

It decides what a person is shown (the Workspace "Develop" section, developer
settings). It grants nothing: every route keeps its own permission check.
"""
from __future__ import annotations

from sqlalchemy import func, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models.user import User

DEVELOPER_VIEW_PREFERENCE_KEY = "developer_view"


def developer_view_enabled(preferences: dict | None) -> bool:
    return (preferences or {}).get(DEVELOPER_VIEW_PREFERENCE_KEY) is True


async def turn_on_developer_view_once(db: AsyncSession, user_id: str) -> bool:
    """Turn the view on for someone who just connected a coding tool.

    Only when they have never chosen: a person who switched it off keeps it off.
    Returns whether this call turned it on. The caller commits.
    """
    get_bind = getattr(db, "get_bind", None)
    bind = get_bind() if callable(get_bind) else None
    if bind is not None and bind.dialect.name == "postgresql":
        current = func.coalesce(User.preferences, literal({}, type_=JSONB))
        result = await db.execute(
            update(User)
            .where(
                User.id == user_id,
                User.deleted_at.is_(None),
                ~current.has_key(DEVELOPER_VIEW_PREFERENCE_KEY),
            )
            .values(
                preferences=current.op("||")(
                    literal({DEVELOPER_VIEW_PREFERENCE_KEY: True}, type_=JSONB)
                )
            )
            .execution_options(synchronize_session=False)
        )
        return bool(result.rowcount)

    user = (
        await db.execute(select(User).where(User.id == user_id, User.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if user is None or DEVELOPER_VIEW_PREFERENCE_KEY in (user.preferences or {}):
        return False
    user.preferences = {**(user.preferences or {}), DEVELOPER_VIEW_PREFERENCE_KEY: True}
    return True
