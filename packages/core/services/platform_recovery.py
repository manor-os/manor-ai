"""Recover what a platform fault stopped, without asking anyone.

A failed automation run is retried from its failed step when nothing can be
repeated by doing so, and a blocked Task is retried on the Task: a platform
fault, or a technical stop the agent itself reported (``blocked_on=system``),
which is reported to the operator once its retries are spent. Both use the
same retry paths and safety checks as a person's retry. A newer occurrence ends
an automation's retries: that run does the work now. Someone is told only when
an automation has stayed down long enough that its result is late, and then
only once, with nothing asked of them.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.cache import cache
from packages.core.constants.execution import ScheduledRunStatus
from packages.core.constants.task import TaskLogType, TaskStatus
from packages.core.database import async_session
from packages.core.i18n import t
from packages.core.models.scheduler import ScheduledJob, ScheduledJobRun
from packages.core.models.task import Task, TaskLog
from packages.core.models.workflow import WorkflowRun
from packages.core.models.workspace import Workspace
from packages.core.services.automation_failure_owner import (
    FailureOwner,
    failed_workflow_step,
    scheduled_run_failure_owner,
    workflow_run_failure_owner,
)
from packages.core.services.task_platform_block import (
    BLOCKED_BY_PLATFORM,
    BLOCKED_BY_SYSTEM,
    SYSTEM_BLOCK_EXHAUSTED_CODE,
)

logger = logging.getLogger(__name__)

AUTOMATION_RETRY_DELAYS = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4))
TASK_RETRY_DELAYS = (timedelta(minutes=15), timedelta(hours=1))
LATE_NOTICE_AFTER = timedelta(hours=24)
PLATFORM_RETRY_KEY = "platform_retry"
LATE_TOLD_KEY = "platform_late_told_at"
#: A blocked Task's exhausted technical stop was reported to the operator.
SYSTEM_BLOCK_REPORTED_KEY = "system_block_reported_at"
#: Blocks retried without asking anyone: a platform fault, or a technical
#: stop the agent reported.
_RETRIED_BLOCKS = frozenset({BLOCKED_BY_PLATFORM, BLOCKED_BY_SYSTEM})
_LATE_STREAK_RUNS = 200
_OPEN_WORKFLOW_STATUSES = ("pending", "running", "paused")
_RECOVERY_CURSOR_TTL = 24 * 60 * 60


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _set_retry_state(run: ScheduledJobRun, **state) -> None:
    result = dict(run.result or {})
    result[PLATFORM_RETRY_KEY] = {**(result.get(PLATFORM_RETRY_KEY) or {}), **state}
    run.result = result


async def _settle_recovered(db: AsyncSession, job: ScheduledJob, run: ScheduledJobRun, attempt_id: str) -> None:
    """The retried attempt finished the work, so the occurrence did not fail."""
    from packages.core.services.scheduled_run_lifecycle import (
        ScheduledRunOutcome,
        apply_scheduled_run_outcome,
    )
    from packages.core.services.scheduler_service import reconcile_scheduled_job_run_projection

    _set_retry_state(run, done=True)
    apply_scheduled_run_outcome(
        run,
        ScheduledRunOutcome.from_execution(
            status=ScheduledRunStatus.COMPLETED,
            result={"workflow_run_id": attempt_id, "status": "completed", PLATFORM_RETRY_KEY: run.result[PLATFORM_RETRY_KEY]},
        ),
    )
    await reconcile_scheduled_job_run_projection(db, job, finalized_run_id=run.id)


async def _retry_automation_run(
    db: AsyncSession,
    job: ScheduledJob,
    run: ScheduledJobRun,
    now: datetime,
) -> Optional[str]:
    """Start the next attempt if one is due. Returns the attempt to queue."""
    from packages.core.services.workflow_service import (
        latest_workflow_run_family_attempt,
        retry_workflow_run,
    )
    from packages.core.services.workflow_step_resilience import step_failure_replay_safe

    result = run.result if isinstance(run.result, dict) else {}
    workflow_run_id = result.get("workflow_run_id")
    state = result.get(PLATFORM_RETRY_KEY) or {}
    if not workflow_run_id or state.get("done"):
        return None
    first = await db.get(WorkflowRun, workflow_run_id)
    if first is None:
        _set_retry_state(run, done=True)
        return None
    latest = await latest_workflow_run_family_attempt(db, first)
    if latest.status in _OPEN_WORKFLOW_STATUSES:
        return None
    if latest.status == "completed":
        await _settle_recovered(db, job, run, latest.id)
        return None
    attempts = int(state.get("attempts") or 0)
    if (
        latest.status != "failed"
        or workflow_run_failure_owner(latest) is not FailureOwner.PLATFORM
    ):
        _set_retry_state(run, done=True)
        return None
    if attempts >= len(AUTOMATION_RETRY_DELAYS) or not latest.started_by:
        _set_retry_state(run, done=True, unrecovered="retries_used" if latest.started_by else "no_starter")
        return None
    finished_at = latest.completed_at or run.completed_at or now
    if now - _aware(finished_at) < AUTOMATION_RETRY_DELAYS[attempts]:
        return None
    step, step_result = failed_workflow_step(latest)
    if step is None or step_result is None or not step_failure_replay_safe(step, step_result):
        _set_retry_state(run, done=True, unrecovered="may_have_acted")
        return None
    try:
        async with db.begin_nested():
            attempt = await retry_workflow_run(
                db,
                run_id=latest.id,
                entity_id=latest.entity_id,
                started_by=latest.started_by,
                from_step_id=str(step["id"]),
                expected_latest_run_id=latest.id,
            )
    except ValueError as exc:
        logger.info("Platform recovery: run %s is not retryable: %s", latest.id, exc)
        _set_retry_state(run, done=True, unrecovered="not_retryable")
        return None
    _set_retry_state(run, attempts=attempts + 1)
    return attempt.id


async def _tell_if_late(
    db: AsyncSession,
    job: ScheduledJob,
    runs: list[ScheduledJobRun],
    now: datetime,
) -> bool:
    """Say once that a result is late. The first run of the outage holds the receipt."""
    from packages.core.ai.response_language import resolve_response_locale

    if not runs:
        return False
    latest = runs[0]
    first = None
    offset = 0
    while runs:
        for run in runs:
            if run.status != ScheduledRunStatus.ERROR.value or scheduled_run_failure_owner(run) is not FailureOwner.PLATFORM:
                break
            told_at = run.result.get(LATE_TOLD_KEY) if isinstance(run.result, dict) else None
            if told_at:
                if run is not latest:
                    latest.result = {**(latest.result or {}), LATE_TOLD_KEY: told_at}
                return False
            first = run
        else:
            if len(runs) == _LATE_STREAK_RUNS:
                offset += len(runs)
                runs = await _scheduled_run_page(db, job.job_id, offset=offset)
                continue
        break
    if first is None:
        return False
    started_at = first.started_at or first.created_at
    if started_at is None or now - _aware(started_at) < LATE_NOTICE_AFTER:
        return False

    locale = await resolve_response_locale(job.user_id, db=db) if job.user_id else None
    body = t("automation.late.body", locale=locale, name=job.name or job.job_id)
    if job.workspace_id:
        from packages.core.workspace_chat import service as chat_service

        message = await chat_service.post_message(
            db, entity_id=job.entity_id, workspace_id=job.workspace_id, body=body,
            message_kind="agent_update", author_kind="agent",
            meta={"scheduled_job_id": job.job_id}, publish_event=False,
        )
        chat_service.queue_workspace_chat_message_event_after_commit(
            db, entity_id=job.entity_id, workspace_id=job.workspace_id, message=message,
        )
    elif job.user_id:
        from packages.core.services.notification_service import create_notification

        await create_notification(
            db, entity_id=job.entity_id, user_id=job.user_id, type="workflow",
            title=body, body=body, link=f"/jobs?job={job.job_id}",
            idempotency_key=f"scheduled-job:late:{first.id}"[:255],
        )
    else:
        return False
    told_at = now.isoformat()
    first.result = {**(first.result or {}), LATE_TOLD_KEY: told_at}
    if first is not latest:
        latest.result = {**(latest.result or {}), LATE_TOLD_KEY: told_at}
    return True


async def _scheduled_run_page(db: AsyncSession, job_id: str, *, offset: int = 0) -> list[ScheduledJobRun]:
    return list((await db.execute(
        select(ScheduledJobRun)
        .where(ScheduledJobRun.job_id == job_id)
        .order_by(
            ScheduledJobRun.started_at.is_(None),
            ScheduledJobRun.started_at.desc(),
            ScheduledJobRun.created_at.desc(),
            ScheduledJobRun.id.desc(),
        )
        .offset(offset)
        .limit(_LATE_STREAK_RUNS)
    )).scalars().all())


async def _recover_automation(job_id: str, *, now: datetime) -> dict[str, int]:
    from packages.core.ai.workflow_runner import WorkflowRunner
    from packages.core.services.scheduler_service import keeps_running_through_failures

    attempt_id = None
    told = False
    async with async_session() as db:
        job = (await db.execute(
            select(ScheduledJob).where(ScheduledJob.job_id == job_id).with_for_update(skip_locked=True)
        )).scalar_one_or_none()
        # Initiatives and runtime schedules are not a customer's automations.
        if job is None or not job.enabled or keeps_running_through_failures(job):
            return {}
        runs = await _scheduled_run_page(db, job.job_id)
        if (
            not runs
            or runs[0].status != ScheduledRunStatus.ERROR.value
            or scheduled_run_failure_owner(runs[0]) is not FailureOwner.PLATFORM
        ):
            return {}
        newest = runs[0]
        was_done = bool((newest.result or {}).get(PLATFORM_RETRY_KEY, {}).get("done"))
        attempt_id = await _retry_automation_run(db, job, newest, now)
        if newest.status == ScheduledRunStatus.ERROR.value:
            told = await _tell_if_late(db, job, runs, now)
        unrecovered = None if was_done else (newest.result or {}).get(PLATFORM_RETRY_KEY, {}).get("unrecovered")
        report = {"job_id": job.job_id, "run_id": newest.id, "entity_id": job.entity_id, "workspace_id": job.workspace_id}
        await db.commit()
    if attempt_id:
        # A lost broker message is republished by the unclaimed-run recovery.
        WorkflowRunner.enqueue(attempt_id)
    if unrecovered:
        from packages.core.services.platform_faults import report_platform_fault

        await report_platform_fault(
            target=f"schedule:{report['job_id']}", code=f"automation_not_recovered:{unrecovered}",
            summary="An automation could not be recovered automatically; the owner was not asked to fix it.",
            context=report,
        )
    return {"retried": int(bool(attempt_id)), "told": int(told)}


async def _recovery_page(db, statement, column, row_key, *, cursor_key: str, limit: int):
    """Resume the bounded scan after the last page, wrapping at the end."""
    if limit <= 0:
        return []
    cursor = await cache.get(cursor_key)
    page = statement.order_by(column).limit(limit)
    rows = (await db.scalars(page.where(column > cursor))).all() if cursor else []
    if not rows:
        rows = (await db.scalars(page)).all()
    await cache.set(cursor_key, row_key(rows[-1]) if len(rows) == limit else None, ttl=_RECOVERY_CURSOR_TTL)
    return rows


async def _report_exhausted_system_block(db, task_id: str, details: dict, *, now: datetime) -> None:
    """Tell the operator, once, about a technical stop its retries did not get past."""
    from packages.core.services.task_platform_block import report_task_platform_block

    task = (await db.execute(
        select(Task).where(Task.id == task_id).with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if task is None or task.status != TaskStatus.BLOCKED:
        await db.rollback()
        return
    task_details = dict(task.details or {})
    if task_details.get(SYSTEM_BLOCK_REPORTED_KEY):
        await db.rollback()
        return
    task_details[SYSTEM_BLOCK_REPORTED_KEY] = now.isoformat()
    task.details = task_details
    await db.commit()
    submission = details.get("submission") if isinstance(details.get("submission"), dict) else {}
    await report_task_platform_block(
        task_id=task.id, entity_id=task.entity_id, workspace_id=task.workspace_id,
        code=SYSTEM_BLOCK_EXHAUSTED_CODE,
        cause=str(details.get("platform_reason") or submission.get("blocked_reason") or "technical stop"),
        details={},
    )


async def _retry_platform_blocked_tasks(*, now: datetime, limit: int = 100) -> int:
    from packages.core.services.task_retry_service import AUTOMATIC_RETRY_COUNT_KEY
    from packages.core.strategist.service import (
        _dispatch_automatic_task_retries,
        _retry_blocked_original_tasks,
    )

    retried = 0
    async with async_session() as db:
        candidates = select(Task).join(Workspace, Workspace.id == Task.workspace_id).where(
            Task.status == TaskStatus.BLOCKED,
            Workspace.status == "active",
            Workspace.deleted_at.is_(None),
        )
        tasks = {task.id: task for task in await _recovery_page(
            db, candidates, Task.id, lambda task: task.id,
            cursor_key="platform-recovery:task-cursor", limit=limit,
        )}
        if not tasks:
            return 0
        latest: dict[str, TaskLog] = {}
        for log in (await db.execute(
            select(TaskLog)
            .where(
                TaskLog.task_id.in_(list(tasks)),
                TaskLog.log_type == TaskLogType.AI_EXECUTION_FAILED.value,
            )
            .order_by(TaskLog.created_at.desc())
        )).scalars().all():
            latest.setdefault(log.task_id, log)

        due: dict[str, list[str]] = {}
        exhausted: dict[str, dict] = {}
        for task_id, log in latest.items():
            meta = log.meta if isinstance(log.meta, dict) else {}
            outcome = meta.get("coordinator_outcome") if isinstance(meta.get("coordinator_outcome"), dict) else {}
            details = outcome.get("details") if isinstance(outcome.get("details"), dict) else {}
            blocked_by = details.get("blocked_by")
            if blocked_by not in _RETRIED_BLOCKS:
                continue
            task = tasks[task_id]
            task_details = task.details if isinstance(task.details, dict) else {}
            attempts = int(task_details.get(AUTOMATIC_RETRY_COUNT_KEY) or 0)
            if attempts >= len(TASK_RETRY_DELAYS):
                # A platform fault was reported when it blocked; a technical
                # stop the agent reported is reported once its retries are spent.
                if blocked_by == BLOCKED_BY_SYSTEM and not task_details.get(SYSTEM_BLOCK_REPORTED_KEY):
                    exhausted[task_id] = details
                continue
            if now - _aware(log.created_at) < TASK_RETRY_DELAYS[attempts]:
                continue
            due.setdefault(task.workspace_id, []).append(task.id)

        for task_id, details in exhausted.items():
            await _report_exhausted_system_block(db, task_id, details, now=now)

        for workspace_id, task_ids in due.items():
            workspace = (await db.execute(
                select(Workspace).where(Workspace.id == workspace_id)
            )).scalar_one()
            retries = await _retry_blocked_original_tasks(db, workspace, task_ids)
            await db.commit()
            await _dispatch_automatic_task_retries(db, retries)
            retried += len(retries)
    return retried


async def run_platform_recovery(*, now: datetime | None = None, limit: int = 200) -> dict[str, int]:
    """One recovery pass. One failing automation never stops the others."""
    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        candidates = select(ScheduledJob.job_id).where(
            ScheduledJob.enabled.is_(True), ScheduledJob.last_status == ScheduledRunStatus.ERROR.value,
        )
        job_ids = await _recovery_page(
            db, candidates, ScheduledJob.job_id, str,
            cursor_key="platform-recovery:automation-cursor", limit=limit,
        )
    counts = {"retried": 0, "told": 0, "tasks_retried": 0}
    for job_id in job_ids:
        try:
            for key, value in (await _recover_automation(job_id, now=now)).items():
                counts[key] += value
        except Exception:
            logger.exception("Platform recovery failed for scheduled job %s", job_id)
    try:
        counts["tasks_retried"] = await _retry_platform_blocked_tasks(now=now)
    except Exception:
        logger.exception("Platform recovery failed for blocked Tasks")
    return counts


__all__ = [
    "AUTOMATION_RETRY_DELAYS",
    "LATE_NOTICE_AFTER",
    "TASK_RETRY_DELAYS",
    "run_platform_recovery",
]
