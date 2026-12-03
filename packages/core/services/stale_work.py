"""Close Workspace work that nothing will ever move again, and expire old asks.

A Task the platform runs (no person assigned) that is not finished needs
something that will move it: a live run or child run, a pending card, an
undelivered dispatch, or a predecessor that is still open. Work left behind
by retired paths had none -- plan_dag Tasks parked on a supervisor verdict
without a card, Tasks blocked once their automatic retries were spent,
dependents of those -- and sat open for months, invisible to the attention
list. One rule settles the class, whatever left it there: a Task without a
live reason and without activity (a log line, an edit, a status change) for
``STALE_AFTER`` is cancelled with a comment. Its pending or blocked
dependents that were just as quiet are cancelled with it. Nothing re-runs,
so nothing is spent, and closing does not wake the Strategist.

A question a person was asked (``HumanCommitment``) expires when what asked
it has ended, or ``STALE_AFTER`` past its expected-by date (its ask date when
it has none). Its proposal item and chat card follow through
``resolve_commitment``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.approvals import ApprovalStatus
from packages.core.constants.task import CancelSource, TaskLogType, TaskStatus, TaskType
from packages.core.constants.task_actors import TaskActor
from packages.core.database import async_session
from packages.core.models.hitl_request import HitlRequest
from packages.core.models.runtime_run import RuntimeOutboxEvent
from packages.core.models.task import Task, TaskLog
from packages.core.models.task_agent_child import TaskAgentChildRun
from packages.core.models.task_coordinator import TaskCoordinatorPhase, TaskCoordinatorRun
from packages.core.models.workspace import Workspace

logger = logging.getLogger(__name__)

STALE_AFTER = timedelta(days=30)
STALE_CLOSED_KEY = "stale_closed"

#: Open statuses a run, a card or a predecessor is supposed to move.
#: ``on_hold`` is a person's choice and ``scheduled`` has its own clock.
_SWEPT_STATUSES = (
    TaskStatus.IN_PROGRESS.value,
    TaskStatus.WAITING_ON_CUSTOMER.value,
    TaskStatus.BLOCKED.value,
    TaskStatus.PENDING.value,
)
_DEPENDENT_STATUSES = (TaskStatus.PENDING.value, TaskStatus.BLOCKED.value)
_TERMINAL_RUN_PHASES = tuple(TaskCoordinatorPhase.terminal())
_ENDED_PROPOSAL_ITEMS = ("rejected", "expired", "succeeded", "failed", "cancelled")
_ENDED_STEPS = ("done", "failed", "skipped", "cancelled")


def _platform_run(task=Task):
    """Work the platform runs: nobody is assigned, and the system made it or an agent owns it.

    A person's own to-do (made by a person, no agent, no owner service) is
    theirs to keep open, as is anything assigned to someone.
    """
    return (
        task.assignee_id.is_(None),
        task.task_type != TaskType.INTERACTIVE.value,
        or_(
            task.creator_id.is_(None),
            task.agent_id.is_not(None),
            task.owner_service_key.is_not(None),
            task.owner_subscription_id.is_not(None),
        ),
    )


def _no_live_reason(task=Task):
    """Nothing is running for it, nobody was asked, and no start is on its way."""
    return (
        ~exists().where(
            TaskCoordinatorRun.task_id == task.id,
            TaskCoordinatorRun.phase.not_in(_TERMINAL_RUN_PHASES),
        ),
        ~exists().where(
            TaskAgentChildRun.task_id == task.id,
            TaskAgentChildRun.phase.not_in(_TERMINAL_RUN_PHASES),
        ),
        ~exists().where(
            HitlRequest.origin_task_id == task.id,
            HitlRequest.status == ApprovalStatus.PENDING.value,
        ),
        ~exists().where(
            RuntimeOutboxEvent.aggregate_id == task.id,
            RuntimeOutboxEvent.delivered_at.is_(None),
        ),
    )


def _quiet_since(cutoff: datetime, task=Task):
    """No edit, status change or log line since ``cutoff``."""
    return (
        task.updated_at < cutoff,
        func.coalesce(task.status_changed_at, task.created_at) < cutoff,
        ~exists().where(TaskLog.task_id == task.id, TaskLog.created_at >= cutoff),
    )


async def _quiet_dependents(db: AsyncSession, task: Task, cutoff: datetime) -> list[Task]:
    """Open dependents of ``task`` nothing else moves and nobody touched since ``cutoff``."""
    from packages.core.services.task_dependencies import dependency_ids_from_details

    rows = (await db.execute(
        select(Task).where(
            Task.entity_id == task.entity_id,
            Task.workspace_id == task.workspace_id,
            Task.status.in_(_DEPENDENT_STATUSES),
            Task.details["depends_on_task_ids"].astext.is_not(None),
            *_platform_run(),
            *_no_live_reason(),
            *_quiet_since(cutoff),
        )
    )).scalars().all()
    return [row for row in rows if task.id in dependency_ids_from_details(row.details)]


async def _close(db: AsyncSession, task: Task, *, now: datetime, message_key: str, closed_with: str | None) -> None:
    from packages.core.i18n import t
    from packages.core.services.task_response_language import resolve_task_response_locale
    from packages.core.services.task_service import add_task_log, update_task

    details = dict(task.details or {})
    details[STALE_CLOSED_KEY] = {
        "at": now.isoformat(),
        "previous_status": str(task.status),
        "after_days": STALE_AFTER.days,
        **({"closed_with": closed_with} if closed_with else {}),
    }
    locale = await resolve_task_response_locale(db, task)
    await update_task(
        db, task.id, task.entity_id,
        status=TaskStatus.CANCELLED.value,
        cancel_source=CancelSource.SYSTEM.value,
        wake_strategist=False,
        details=details,
    )
    await add_task_log(
        db, task.id, TaskLogType.COMMENT,
        t(message_key, locale, days=STALE_AFTER.days),
        actor=TaskActor.SYSTEM, created_by="system",
        metadata={STALE_CLOSED_KEY: True, **({"closed_with": closed_with} if closed_with else {})},
    )


async def _close_with_dependents(db: AsyncSession, root: Task, *, now: datetime, cutoff: datetime) -> int:
    """Cancel ``root`` and, depth first, every quiet dependent left waiting on it."""
    from packages.core.services.task_runtime_approvals import lock_task_runtime_approval_boundary

    closed = 0
    stack: list[tuple[Task, str | None, bool]] = [(root, None, False)]
    seen: set[str] = set()
    while stack:
        task, predecessor_id, closing = stack.pop()
        if closing:
            await _close(
                db, task, now=now,
                message_key="task.stale.closed_with_predecessor" if predecessor_id else "task.stale.closed",
                closed_with=predecessor_id,
            )
            closed += 1
            continue
        if task.id in seen:
            continue
        seen.add(task.id)
        # The shared approval boundary precedes the Task row lock, including
        # when no request existed in the dependent discovery snapshot.
        await lock_task_runtime_approval_boundary(db, task_id=task.id)
        task = (await db.execute(
            select(Task).where(
                Task.id == task.id, Task.entity_id == root.entity_id, Task.workspace_id == root.workspace_id,
                Task.status.in_(_SWEPT_STATUSES if predecessor_id is None else _DEPENDENT_STATUSES),
                *_platform_run(), *_no_live_reason(), *_quiet_since(cutoff),
            ).with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if task is None:
            continue
        dependents = await _quiet_dependents(db, task, cutoff)
        # Close children first: cancelling a predecessor changes their status
        # and quiet clock. Every child instead gets its own fresh eligibility
        # check under its approval and row locks, before those internal edits.
        stack.append((task, predecessor_id, True))
        stack.extend((dependent, task.id, False) for dependent in dependents)
    return closed


async def close_stale_tasks(*, now: datetime | None = None, limit: int = 100) -> int:
    """Cancel up to ``limit`` stale Tasks (plus their dependents), one transaction each."""
    from packages.core.services.task_dependencies import dependency_ids_from_details, dependency_status
    from packages.core.services.task_runtime_approvals import lock_task_runtime_approval_boundary

    now = now or datetime.now(timezone.utc)
    cutoff = now - STALE_AFTER
    async with async_session() as db:
        candidate_ids = list((await db.execute(
            select(Task.id)
            .join(Workspace, Workspace.id == Task.workspace_id)
            .where(
                Workspace.deleted_at.is_(None),
                Task.status.in_(_SWEPT_STATUSES),
                # Pending without predecessors waits for a person to start it.
                or_(
                    Task.status != TaskStatus.PENDING.value,
                    Task.details["depends_on_task_ids"].astext.is_not(None),
                ),
                *_platform_run(),
                *_no_live_reason(),
                *_quiet_since(cutoff),
            )
            .order_by(Task.updated_at, Task.id)
        )).scalars().all())

    # ``limit`` bounds what one pass closes, not what it looks at: dependents
    # an open predecessor still holds are skipped, and must not use up a pass.
    closed = 0
    for task_id in candidate_ids:
        if closed >= limit:
            break
        try:
            async with async_session() as db:
                await lock_task_runtime_approval_boundary(db, task_id=task_id)
                task = (await db.execute(
                    select(Task).where(Task.id == task_id)
                    .with_for_update().execution_options(populate_existing=True)
                )).scalar_one_or_none()
                if task is None or task.status not in _SWEPT_STATUSES:
                    continue
                dependency_ids = dependency_ids_from_details(task.details)
                if task.status == TaskStatus.PENDING.value:
                    if not dependency_ids:
                        continue
                    gate, _ = await dependency_status(db, entity_id=task.entity_id, dependency_ids=dependency_ids)
                    if gate == "waiting":
                        # An open predecessor still holds it; closing that
                        # predecessor brings this one along.
                        continue
                # Re-check under the row lock: a run, card or edit may have arrived.
                still_stale = (await db.execute(
                    select(Task.id).where(
                        Task.id == task_id, *_no_live_reason(), *_quiet_since(cutoff),
                    )
                )).scalar_one_or_none()
                if still_stale is None:
                    continue
                closed += await _close_with_dependents(db, task, now=now, cutoff=cutoff)
                await db.commit()
        except Exception:
            logger.warning("stale_work: could not close Task %s", task_id, exc_info=True)
    return closed


async def expire_stale_commitments(*, now: datetime | None = None, limit: int = 200) -> int:
    """Expire waiting asks whose source ended or that are ``STALE_AFTER`` late."""
    from packages.core.humans.service import resolve_commitment
    from packages.core.models.execution import ExecutionStep
    from packages.core.models.participant import HumanCommitment
    from packages.core.models.proposal import ProposalItemRecord

    now = now or datetime.now(timezone.utc)
    cutoff = now - STALE_AFTER
    source_ended = or_(
        (HumanCommitment.source_kind == "proposal_item") & ~exists().where(
            ProposalItemRecord.id == HumanCommitment.source_id,
            ProposalItemRecord.status.not_in(_ENDED_PROPOSAL_ITEMS),
        ),
        (HumanCommitment.source_kind == "execution_step") & ~exists().where(
            ExecutionStep.id == HumanCommitment.source_id,
            ExecutionStep.step_status.not_in(_ENDED_STEPS),
        ),
    )
    late = func.coalesce(HumanCommitment.expected_by, HumanCommitment.requested_at) < cutoff
    async with async_session() as db:
        ids = list((await db.execute(
            select(HumanCommitment.id)
            .where(HumanCommitment.status == "waiting", or_(source_ended, late))
            .order_by(HumanCommitment.requested_at, HumanCommitment.id)
            .limit(max(1, int(limit)))
        )).scalars().all())

    expired = 0
    for commitment_id in ids:
        try:
            async with async_session() as db:
                commitment = (await db.execute(
                    select(HumanCommitment).where(
                        HumanCommitment.id == commitment_id,
                        HumanCommitment.status == "waiting",
                        or_(source_ended, late),
                    )
                    .with_for_update()
                )).scalar_one_or_none()
                if commitment is None or commitment.status != "waiting":
                    continue
                await resolve_commitment(db, commitment, status="expired")
                await db.commit()
                expired += 1
        except Exception:
            logger.warning("stale_work: could not expire commitment %s", commitment_id, exc_info=True)
    return expired


async def run_stale_work_sweep(*, now: datetime | None = None) -> dict[str, int]:
    """One pass. One failing row never stops the others."""
    now = now or datetime.now(timezone.utc)
    return {
        "tasks_closed": await close_stale_tasks(now=now),
        "commitments_expired": await expire_stale_commitments(now=now),
    }


__all__ = [
    "STALE_AFTER",
    "STALE_CLOSED_KEY",
    "close_stale_tasks",
    "expire_stale_commitments",
    "run_stale_work_sweep",
]
