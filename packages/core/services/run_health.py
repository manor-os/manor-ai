"""How a Workspace's live Workflow runs went in a window (S7; E's rollout gate reads it).

Counted: top-level runs (no sub-workflow or foreach child, no node test) in
``execution_mode="live"`` with no ``test_run_id`` (what ``is_test_scope``
calls live) outside test Workspaces, created in
``[since, until)``. ``failure_rate = failed / (completed + failed)``;
cancelled runs are left out, and with no completed or failed run it is
``None``. ``/automation-health`` reports run counts only; this is the failure
rate definition the rollout refers to. ``platform_failed`` counts failures
whose error is a model-service failure (``PLATFORM_FAILURE_CODES``), not the
Workspace's own. ``credits`` sums the runs' usage summaries; a run without one
counts 0 and makes ``credits_complete`` False.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from sqlalchemy import DateTime, String, column, func, or_, select, values
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.execution_scope import TEST_WORKSPACE_KIND
from packages.core.models.workflow import WorkflowRun
from packages.core.models.workspace import Workspace


def _empty() -> dict[str, Any]:
    return {"runs": 0, "completed": 0, "failed": 0, "platform_failed": 0, "failure_rate": None,
            "credits": 0, "credits_complete": True}


async def workspace_run_health(
    db: AsyncSession,
    workspace_ids: Sequence[str],
    since: datetime | Mapping[str, datetime],
    until: datetime,
) -> dict[str, dict[str, Any]]:
    """Per Workspace: run counts, failure rate and credits of its live runs in the window.

    ``since`` is one start for every Workspace or a start per Workspace; a
    Workspace missing from that mapping keeps the all-zero result.

    No Entity or access scoping happens here: callers pass Workspace ids they
    already trust (resolved from the caller's own Entity or a platform job).
    """
    from packages.core.governance.error_signatures import PLATFORM_FAILURE_CODES, failure_code
    from packages.core.services.workflow_service import NOT_A_NODE_TEST, top_level_run_condition

    ids = sorted({str(ws) for ws in workspace_ids if ws})
    result = {ws: _empty() for ws in ids}
    if not ids:
        return result
    windows = [
        (ws, since[ws] if isinstance(since, Mapping) else since)
        for ws in ids
        if not isinstance(since, Mapping) or ws in since
    ]
    if not windows:
        return result
    starts = values(
        column("ws_id", String), column("since", DateTime(timezone=True)), name="run_health_starts",
    ).data(windows)
    window = (
        select(WorkflowRun)
        .join(starts, starts.c.ws_id == WorkflowRun.workspace_id)
        .join(Workspace, Workspace.id == WorkflowRun.workspace_id)
        .where(
            WorkflowRun.created_at >= starts.c.since,
            WorkflowRun.created_at < until,
            WorkflowRun.execution_mode == "live",
            WorkflowRun.test_run_id.is_(None),
            or_(Workspace.kind.is_(None), Workspace.kind != TEST_WORKSPACE_KIND),
            NOT_A_NODE_TEST,
            top_level_run_condition(),
        )
    )
    credits = WorkflowRun.usage_summary["total"]["credits"].as_integer()
    grouped = await db.execute(
        window.with_only_columns(
            WorkflowRun.workspace_id,
            func.count(),
            func.count().filter(WorkflowRun.status == "completed"),
            func.count().filter(WorkflowRun.status == "failed"),
            func.coalesce(func.sum(credits), 0),
            func.count().filter(WorkflowRun.usage_summary.is_(None)),
        ).group_by(WorkflowRun.workspace_id)
    )
    for ws, runs, completed, failed, credit_sum, missing in grouped.all():
        decided = int(completed) + int(failed)
        result[str(ws)].update(
            runs=int(runs), completed=int(completed), failed=int(failed), credits=int(credit_sum),
            failure_rate=(int(failed) / decided) if decided else None, credits_complete=int(missing) == 0,
        )
    failures = await db.execute(
        window.with_only_columns(WorkflowRun.workspace_id, WorkflowRun.error)
        .where(WorkflowRun.status == "failed")
    )
    for ws, error in failures.all():
        if failure_code(error) in PLATFORM_FAILURE_CODES:
            result[str(ws)]["platform_failed"] += 1
    return result
