"""What a Workspace keeps an eye on, how often, and how much it says about it.

One answer to "what are you watching", built only from what already runs it:
automations (Workflow-based source watches included), the review cadence, Goal
measurement and the situations the watch always covers.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.goals import GoalStatus
from packages.core.models.goal import Goal
from packages.core.models.scheduler import ScheduledJob
from packages.core.models.workspace import Workspace
from packages.core.services.scheduler_service import is_agent_initiative_driver, keeps_running_through_failures
from packages.core.services.workspace_autonomy import workspace_proactivity

#: What the watch checks every few minutes for every Workspace; not configurable.
ALWAYS_WATCHED = (
    "approvals and questions waiting on someone",
    "proposals waiting for a decision",
    "connected accounts that stopped working",
    "unfinished setup",
    "automations stopped by something only their owner can fix",
    "budget used",
    "goals off pace",
    "blocked or overdue work",
)


def schedule_text(job: ScheduledJob) -> str:
    if job.every_seconds:
        seconds = float(job.every_seconds)
        return f"every {seconds / 3600:g} hours" if seconds >= 3600 else f"every {seconds / 60:g} minutes"
    return f"cron {job.cron_expr}" if job.cron_expr else "one time"


def rhythm_text(job: ScheduledJob, *, locale: str | None = None) -> str:
    """When a job runs, in the owner's words: never a cron expression."""
    from packages.core.i18n import t

    if job.every_seconds:
        seconds = float(job.every_seconds)
        if seconds >= 3600:
            hours = seconds / 3600
            return t("rhythm.hourly", locale=locale) if hours == 1 else t("rhythm.every_hours", locale=locale, n=f"{hours:g}")
        return t("rhythm.every_minutes", locale=locale, n=f"{seconds / 60:g}")
    fields = (job.cron_expr or "").split()
    if len(fields) == 5 and fields[0].isdigit() and fields[2:] == ["*", "*", "*"]:
        if fields[1] == "*":
            return t("rhythm.hourly", locale=locale)
        if fields[1].isdigit():
            return t("rhythm.daily", locale=locale, time=f"{int(fields[1]):02d}:{int(fields[0]):02d}")
    return t("rhythm.custom", locale=locale) if job.cron_expr else t("rhythm.once", locale=locale)


async def workspace_tracking(db: AsyncSession, workspace: Workspace) -> dict[str, Any]:
    jobs = (await db.execute(
        select(ScheduledJob).where(ScheduledJob.workspace_id == workspace.id).order_by(ScheduledJob.created_at)
    )).scalars().all()
    goals = (await db.execute(
        select(Goal).where(Goal.workspace_id == workspace.id, Goal.status == GoalStatus.ACTIVE.value)
    )).scalars().all()
    return {
        "reviews": {
            "enabled": bool(workspace.heartbeat_enabled),
            "cadence": workspace.heartbeat_cadence or "daily",
            "proactivity": workspace_proactivity(workspace),
        },
        "always_watched": list(ALWAYS_WATCHED),
        "automations": [
            {
                "job_id": job.job_id,
                "id": job.id,
                "revision": job.revision,
                "name": job.name,
                "kind": job.execution_type or "agent",
                "schedule": schedule_text(job),
                "timezone": job.timezone,
                "enabled": bool(job.enabled),
                "last_run_at": job.last_run_at.isoformat() if job.last_run_at else None,
                "last_status": job.last_status,
                "next_run_at": job.next_run_at.isoformat() if job.next_run_at else None,
                "instructions": " ".join(str(job.payload_message or "").split())[:300] or None,
            }
            # The Workspace's own review schedules are "reviews" above.
            for job in jobs
            if not keeps_running_through_failures(job) and not is_agent_initiative_driver(job)
        ],
        "goals": [
            {
                "title": goal.title,
                "pace": goal.pace_status,
                "measured": goal.measurement_cadence,
                "period": goal.period,
            }
            for goal in goals
        ],
    }


__all__ = ["ALWAYS_WATCHED", "schedule_text", "workspace_tracking"]
