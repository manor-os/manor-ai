"""End Workflow runs whose question to a person went unanswered.

A run paused at a step that asks a person to approve or answer is reminded
at a day and at four days, like an authorization (attention ``needs_input``).
Nobody answering by ``UNANSWERED_AUTHORIZATION_HOURS`` ends it the same way
an authorization lapses: the run is stopped by the system, so nothing it was
waiting to do runs; what it already made is kept; its card closes as expired
and its Chat line says nobody answered and that it can be run again.

Reminders for these waits come from attention delivery, so a run lapses only
where that delivery is on. A wait parked on an approval request is left to
the authorization expiry, which resumes the run when the request lapses.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.attention.delivery import delivery_enabled
from packages.core.attention.watchers.needs_input import person_wait_type, wait_started_at
from packages.core.constants.approvals import ApprovalStatus
from packages.core.database import async_session
from packages.core.models.hitl_request import HitlRequest
from packages.core.models.workflow import WorkflowRun
from packages.core.services.hitl_reminders import UNANSWERED_AUTHORIZATION_HOURS, UNANSWERED_REASON

logger = logging.getLogger(__name__)

ACTOR_ID = "system"
#: How many parents up a waiting subworkflow may sit; deeper is never stopped here.
_MAX_DEPTH = 10


def lapse_after() -> timedelta:
    return timedelta(hours=UNANSWERED_AUTHORIZATION_HOURS)


def ended_unanswered(run: object) -> bool:
    """Whether this run was stopped because nobody answered its wait."""
    from packages.core.services.workflow_run_control import CONTROL_KEY

    trigger_data = getattr(run, "trigger_data", None)
    control = trigger_data.get(CONTROL_KEY) if isinstance(trigger_data, dict) else None
    return (
        str(getattr(run, "status", "") or "") == "cancelled"
        and isinstance(control, dict)
        and control.get("reason") == UNANSWERED_REASON
    )


def _lapsed(run: WorkflowRun, now: datetime) -> bool:
    return person_wait_type(run) is not None and now - wait_started_at(run) >= lapse_after()


async def _parked_on_request(db: AsyncSession, run_id: str) -> bool:
    from packages.core.services.workflow_runtime_approvals import CONTEXT_KEY

    parked_run_id = HitlRequest.context[(CONTEXT_KEY, "payload", "workflow_run_id")].as_string()
    return (await db.execute(
        select(HitlRequest.id).where(
            HitlRequest.status == ApprovalStatus.PENDING.value,
            parked_run_id == run_id,
        ).limit(1)
    )).first() is not None


async def _top_run(db: AsyncSession, run: WorkflowRun) -> WorkflowRun | None:
    """The outermost run a waiting subworkflow belongs to: stopping it stops the whole run."""
    cursor = run
    for _ in range(_MAX_DEPTH):
        parent_id = str((cursor.trigger_data or {}).get("parent_run_id") or "")
        if not parent_id:
            return cursor
        parent = (await db.execute(
            select(WorkflowRun).where(
                WorkflowRun.id == parent_id,
                WorkflowRun.entity_id == run.entity_id,
            ).with_for_update(skip_locked=True)
        )).scalar_one_or_none()
        if parent is None or parent.status not in {"pending", "running", "paused", "waiting"}:
            return None
        cursor = parent
    return None


async def _end(db: AsyncSession, waiting: WorkflowRun, *, now: datetime) -> WorkflowRun | None:
    """Stop the run ``waiting`` belongs to; the caller commits. None when it is not ours to stop now."""
    from packages.core.ai.workflow_runner import mark_workflow_terminal_effects_pending
    from packages.core.constants.task import CancelSource
    from packages.core.services.workflow_chat_projection import project_workflow_run_status
    from packages.core.services.workflow_run_control import (
        CONTROL_KEY,
        active_subworkflow_descendant_ids,
        cancel_active_subworkflow_descendants,
        cancel_run,
    )
    from packages.core.services.workflow_run_execution_claim import revoke_workflow_run_execution_claims
    from packages.core.services.workflow_service import latest_workflow_run_family_attempt

    top = await _top_run(db, waiting)
    if top is None:
        return None
    # A later attempt of the same run is the live one; this wait is not.
    if (await latest_workflow_run_family_attempt(db, top)).id != top.id:
        return None
    descendant_ids = await active_subworkflow_descendant_ids(db, top)
    cancel_run(top, actor_id=ACTOR_ID, source=CancelSource.SYSTEM, at=now)
    trigger_data = dict(top.trigger_data or {})
    trigger_data[CONTROL_KEY] = {
        **dict(trigger_data.get(CONTROL_KEY) or {}),
        "reason": UNANSWERED_REASON,
        "unanswered_step_id": str(waiting.current_step_id or ""),
        **({"unanswered_run_id": str(waiting.id)} if waiting.id != top.id else {}),
    }
    top.trigger_data = trigger_data
    children = await cancel_active_subworkflow_descendants(
        db, top, actor_id=ACTOR_ID, at=now, descendant_run_ids=descendant_ids,
    )
    await revoke_workflow_run_execution_claims(db, [top.id, *descendant_ids])
    for run in (top, *children):
        mark_workflow_terminal_effects_pending(run)
    await project_workflow_run_status(db, run=top)
    return top


async def expire_unanswered_workflow_waits(*, now: datetime | None = None, limit: int = 100) -> int:
    """Stop up to ``limit`` runs whose wait on a person lapsed, one transaction each."""
    from packages.core.ai.workflow_runner import finalize_workflow_terminal_effects_best_effort

    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        # A wait starts after its run does, so only runs this old can have lapsed.
        rows = (await db.execute(
            select(WorkflowRun.id, WorkflowRun.entity_id).where(
                WorkflowRun.status == "paused",
                WorkflowRun.workspace_id.is_not(None),
                WorkflowRun.current_step_id.is_not(None),
                WorkflowRun.created_at < now - lapse_after(),
            ).order_by(WorkflowRun.created_at, WorkflowRun.id)
        )).all()
        enabled: dict[str, bool] = {}
        candidate_ids = []
        for run_id, entity_id in rows:
            if entity_id not in enabled:
                enabled[entity_id] = await delivery_enabled(db, entity_id)
            if enabled[entity_id]:
                candidate_ids.append(run_id)

    ended = 0
    for run_id in candidate_ids:
        if ended >= limit:
            break
        try:
            async with async_session() as db:
                waiting = (await db.execute(
                    select(WorkflowRun).where(WorkflowRun.id == run_id)
                    .with_for_update(skip_locked=True).execution_options(populate_existing=True)
                )).scalar_one_or_none()
                # Re-checked under the lock: an answer may have arrived.
                if waiting is None or not _lapsed(waiting, now) or await _parked_on_request(db, waiting.id):
                    continue
                top = await _end(db, waiting, now=now)
                if top is None:
                    continue
                await db.commit()
                ended += 1
                await finalize_workflow_terminal_effects_best_effort(top, db, context="unanswered wait")
        except Exception:
            logger.warning("workflow_wait_expiry: could not end run %s", run_id, exc_info=True)
    return ended


__all__ = ["ended_unanswered", "expire_unanswered_workflow_waits", "lapse_after"]
