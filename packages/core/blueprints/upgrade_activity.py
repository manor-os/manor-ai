"""Bounded, read-only execution preflight for in-place Blueprint changes."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.execution import (
    ExecutionPlanStatus,
    PLAN_TERMINAL_STATUSES,
    ScheduledRunStatus,
)
from packages.core.constants.review import ReviewRunStatus
from packages.core.constants.task import TaskStatus
from packages.core.constants.workflow import WORKFLOW_RUN_OPEN_STATUSES
from packages.core.models.execution import ExecutionPlan
from packages.core.models.review_run import ReviewRun
from packages.core.models.runtime_run import RuntimeRun, RuntimeRunStatus
from packages.core.models.scheduler import AgentExecution, ScheduledJob, ScheduledJobRun
from packages.core.models.task import Task
from packages.core.models.workflow import WorkflowRun
from packages.core.models.workspace import Workspace
from packages.core.services.workflow_chat_projection import workflow_run_display_name


def waits_on_person(run: WorkflowRun) -> bool:
    """A paused Workflow run that only waits for a person, and answers from its own frozen steps.

    Such a run can wait for days. An in-place upgrade leaves it as it is: it
    continues with the configuration it started with (its execution snapshot),
    and answering it reads that snapshot, not the live definition. A run without
    a snapshot checks the live definition when answered, so it still waits for
    the upgrade; so does a run waiting on an event, media, a timer or a child run.
    """
    if run.status != "paused":
        return False
    from packages.core.services.workflow_connection_wait import is_connection_wait
    from packages.core.services.workflow_run_control import is_manually_paused
    from packages.core.services.workflow_run_trace import execution_snapshot_for_run

    snapshot = execution_snapshot_for_run(None, run)
    if snapshot is None:
        return False
    if is_manually_paused(run):
        return True
    result = (run.step_results or {}).get(run.current_step_id) or {}
    if is_connection_wait(result):
        return True
    step = next((item for item in snapshot.get("steps") or []
                 if isinstance(item, dict) and item.get("id") == run.current_step_id), None)
    if not step or step.get("type") != "wait" or (isinstance(result, dict) and result.get("resume_strategy") == "blocked"):
        return False
    return (step.get("config") or {}).get("wait_type", "approval") in {"approval", "input"}


async def active_runs(db: AsyncSession, *, workspace: Workspace) -> list[dict]:
    """The open executions an in-place upgrade waits for (runs waiting only on a person excluded)."""
    blocking, _waiting = await open_runs(db, workspace=workspace)
    return blocking


async def open_runs(db: AsyncSession, *, workspace: Workspace) -> tuple[list[dict], list[dict]]:
    """List open execution identities without cancelling or modifying them.

    Returns the ones an upgrade waits for, and the Workflow runs that only wait
    for a person (``waits_on_person``), which it does not.

    RuntimeRun is part of the shared core schema and OSS export. Deployment
    settings determine whether Chat uses it; an empty table adds no blocker.
    The caller holds the Workspace lifecycle boundary during apply and undo.
    """
    result, waiting = [], []
    for model, kind, statuses in (
        (WorkflowRun, "workflow", WORKFLOW_RUN_OPEN_STATUSES),
        (ExecutionPlan, "plan", tuple(set(ExecutionPlanStatus) - PLAN_TERMINAL_STATUSES)),
        (AgentExecution, "agent", ("pending", "running", "paused")),
        (Task, "task", (TaskStatus.IN_PROGRESS,)),
        (ReviewRun, "review", (ReviewRunStatus.RUNNING,)),
        (RuntimeRun, "chat", RuntimeRunStatus.active_root()),
    ):
        rows = (await db.execute(select(model).where(
            model.entity_id == workspace.entity_id,
            model.workspace_id == workspace.id,
            model.status.in_(statuses),
        ).order_by(model.id).limit(101))).scalars().all()
        # People read these names: a Plan is the Task it carries out, a Flow run
        # the name it was started under; an ID is the last resort.
        task_titles = {}
        if kind == "plan" and rows:
            task_titles = dict((await db.execute(select(Task.id, Task.title).where(
                Task.id.in_({row.task_id for row in rows if row.task_id}),
            ))).all())
        for row in rows:
            item = {
                "id": row.id, "kind": kind, "status": row.status,
                "name": (
                    task_titles.get(getattr(row, "task_id", None))
                    or (workflow_run_display_name(row) if kind == "workflow" else None)
                    or getattr(row, "title", None) or getattr(row, "name", None) or row.id
                ),
            }
            if kind == "workflow":
                item["workflow_id"] = row.workflow_id
            (waiting if kind == "workflow" and waits_on_person(row) else result).append(item)
    rows = (await db.execute(select(ScheduledJobRun, ScheduledJob.name).join(
        ScheduledJob, ScheduledJob.job_id == ScheduledJobRun.job_id,
    ).where(
        ScheduledJob.workspace_id == workspace.id,
        ScheduledJob.entity_id == workspace.entity_id,
        ScheduledJobRun.status == ScheduledRunStatus.RUNNING,
    ).order_by(ScheduledJobRun.id).limit(101))).all()
    result.extend({"id": row.id, "kind": "scheduled_job", "status": row.status, "name": name or row.id}
                  for row, name in rows)
    return result, waiting
