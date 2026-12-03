"""Wake a Workspace's review when the watch finds something it could act on.

Deterministic and model-free: an empty pass costs no model call. What only a
person can do stays with attention delivery; a finding a review will consider
is left to that review to tell, so people do not hear it twice. An item counts
as considered only once its review is queued, so a failed dispatch leaves it
for a later sweep.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.attention import AttentionKind, AttentionState
from packages.core.database import async_session
from packages.core.models.attention import AttentionItem
from packages.core.models.workspace import Workspace
from packages.core.services.feature_flags import is_enabled
from packages.core.services.workspace_autonomy import (
    WorkspaceAutonomyState,
    workspace_autonomy_state,
    workspace_proactivity,
)

logger = logging.getLogger(__name__)

FLAG = "workspace_attention_wake"
WAKE_KINDS = (
    AttentionKind.GOAL_OFF_PACE.value,
    AttentionKind.AUTOMATION_PAUSED.value,
    AttentionKind.WORK_OVERDUE.value,
    AttentionKind.WORK_BLOCKED.value,
    AttentionKind.FINDING.value,
)
#: (shortest gap between wakes, wakes per day) by Workspace proactivity. ``off``
#: and ``low`` leave a Workspace to its cadence.
WAKE_LIMITS = {
    "default": (timedelta(hours=1), 6),
    "high": (timedelta(minutes=15), 24),
}
_DETAIL_TITLES = 5


def _due():
    return (
        AttentionItem.state == AttentionState.OPEN.value,
        AttentionItem.kind.in_(WAKE_KINDS),
        or_(
            AttentionItem.considered_stage.is_(None),
            AttentionItem.considered_stage < AttentionItem.stage,
        ),
    )


async def _wakes_today(db: AsyncSession, workspace: Workspace, now: datetime) -> set[datetime]:
    """Every item a wake claims shares its ``considered_at``, so distinct times are wakes."""
    return set((await db.execute(
        select(AttentionItem.considered_at).where(
            AttentionItem.workspace_id == workspace.id,
            AttentionItem.considered_at > now - timedelta(days=1),
        )
    )).scalars().all())


async def _over_limit(db: AsyncSession, workspace: Workspace, now: datetime) -> bool:
    limits = WAKE_LIMITS.get(workspace_proactivity(workspace))
    if limits is None:
        return True
    min_interval, max_per_day = limits
    wakes = await _wakes_today(db, workspace, now)
    if len(wakes) >= max_per_day:
        return True
    return bool(wakes) and now - max(wakes) < min_interval


async def review_will_consider(db: AsyncSession, workspace: Workspace | None, now: datetime) -> bool:
    """Whether a woken review will look at this Workspace's new situations today.

    A wake held back only by the gap between wakes still comes within the
    hour; one the day's allowance has run out for does not.
    """
    if (
        workspace is None
        or workspace_autonomy_state(workspace) is not WorkspaceAutonomyState.RUNNING
        or workspace.budget_alert_state == "critical_100"
        or not await is_enabled(db, FLAG, entity_id=workspace.entity_id, fallback=False)
    ):
        return False
    limits = WAKE_LIMITS.get(workspace_proactivity(workspace))
    return limits is not None and len(await _wakes_today(db, workspace, now)) < limits[1]


async def _review_is_running(db: AsyncSession, workspace_id: str) -> bool:
    """A woken review would be turned away, so the situation waits for the next sweep."""
    from packages.core.constants.review import ReviewRunStatus
    from packages.core.models.review_run import ReviewRun

    return (await db.execute(
        select(ReviewRun.id).where(
            ReviewRun.workspace_id == workspace_id,
            ReviewRun.status == ReviewRunStatus.RUNNING,
        ).limit(1)
    )).first() is not None


async def release_wake(workspace_id: str) -> int:
    """A woken review never looked: its situations go back for a later sweep.

    ``considered_at`` stays, so a failing review still counts against the limits.
    """
    async with async_session() as db:
        items = (await db.execute(
            select(AttentionItem).where(
                AttentionItem.workspace_id == workspace_id,
                AttentionItem.state == AttentionState.OPEN.value,
                AttentionItem.kind.in_(WAKE_KINDS),
                AttentionItem.considered_stage.is_not(None),
            )
        )).scalars().all()
        for item in items:
            item.considered_stage = None
        await db.commit()
    return len(items)


async def _wake_one(workspace_id: str, *, now: datetime) -> bool:
    from packages.core.strategist import ReviewTrigger, ReviewTriggerKind
    from packages.core.tasks.ai_tasks import run_strategist_review

    async with async_session() as db:
        workspace = (await db.execute(
            select(Workspace).where(Workspace.id == workspace_id).with_for_update(skip_locked=True)
        )).scalar_one_or_none()
        if (
            workspace is None
            or workspace_autonomy_state(workspace) is not WorkspaceAutonomyState.RUNNING
            or workspace.budget_alert_state == "critical_100"
            or not await is_enabled(db, FLAG, entity_id=workspace.entity_id, fallback=False)
            or await _over_limit(db, workspace, now)
            or await _review_is_running(db, workspace.id)
        ):
            return False
        items = (await db.execute(
            select(AttentionItem).where(AttentionItem.workspace_id == workspace.id, *_due())
        )).scalars().all()
        if not items:
            return False
        for item in items:
            item.considered_stage = item.stage
            item.considered_at = now
        await db.flush()
        titles = "; ".join(item.title for item in items[:_DETAIL_TITLES])
        try:
            # Queued before the commit: a lost commit repeats a review, which
            # admission deduplicates; the reverse order could lose the situation.
            run_strategist_review.apply_async(
                args=[workspace.id],
                kwargs={
                    **ReviewTrigger(kind=ReviewTriggerKind.WATCH, detail=titles).celery_kwargs(),
                    "user_id": (workspace.settings or {}).get("created_by_user_id"),
                },
                countdown=5,
            )
        except Exception:
            await db.rollback()
            raise
        await db.commit()
        return True


async def wake_reviews(*, now: datetime | None = None) -> dict[str, int]:
    """Wake one review per Workspace with a situation it has not considered."""
    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        workspace_ids = (await db.execute(
            select(AttentionItem.workspace_id)
            .join(Workspace, Workspace.id == AttentionItem.workspace_id)
            .where(
                *_due(),
                Workspace.status == "active",
                Workspace.heartbeat_enabled.is_(True),
                Workspace.deleted_at.is_(None),
            )
            .distinct()
        )).scalars().all()
    woken = 0
    for workspace_id in workspace_ids:
        try:
            woken += int(await _wake_one(workspace_id, now=now))
        except Exception:
            logger.exception("attention wake failed for workspace %s", workspace_id)
    return {"woken": woken}
