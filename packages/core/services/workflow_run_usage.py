"""A Workflow run's usage summary: credits, tokens and calls, per step and with its child runs.

Rows are found by ``workflow_run_id`` (never ``operation_id``), so Apify,
media and external agent spend inside the run counts. A parallel group's
sub-steps roll up into the group's step: ``{step}_sub_N`` by its id, and a
sub-step with its own id through the run's execution snapshot. Rows with no
step go to ``_unattributed``. Each retry or revision is its own run with its
own summary. The summary is for developers (the trace route) and platform
reconciliation; ordinary run endpoints never show it.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models.usage import TokenUsageLog, ToolCallLog
from packages.core.models.workflow import WorkflowRun

SCHEMA_VERSION = 1
UNATTRIBUTED = "_unattributed"
_SUB_STEP = re.compile(r"(?:_sub_\d+)+$")
_TERMINAL = frozenset({"completed", "failed", "cancelled"})


def parallel_sub_step_parents(run: WorkflowRun) -> dict[str, str]:
    """Sub-steps of the run's parallel groups that have their own id, mapped to the group's top-level step."""
    snapshot = run.execution_snapshot if isinstance(run.execution_snapshot, dict) else {}
    steps = snapshot.get("steps")
    if not isinstance(steps, list):
        return {}
    top_level = {str(step.get("id")) for step in steps if isinstance(step, dict) and step.get("id")}
    parents: dict[str, str] = {}

    def walk(group: list[Any], owner: str | None) -> None:
        for step in group:
            if not isinstance(step, dict):
                continue
            step_id = str(step.get("id") or "")
            if owner and step_id and step_id not in top_level:
                parents[step_id] = owner
            config = step.get("config")
            sub_steps = config.get("steps") if isinstance(config, dict) else None
            if step.get("type") == "parallel" and isinstance(sub_steps, list):
                walk(sub_steps, owner or step_id or None)

    walk(steps, None)
    return parents


def summary_step_id(step_id: str | None, parents: dict[str, str] | None = None) -> str:
    """The step a row's usage counts toward."""
    if not step_id:
        return UNATTRIBUTED
    if parents and step_id in parents:
        return parents[step_id]
    return _SUB_STEP.sub("", step_id)


def summary_step_id_column(column: Any, parents: dict[str, str]) -> Any:
    """:func:`summary_step_id` of a row's step id column, in SQL."""
    own = func.regexp_replace(func.coalesce(func.nullif(column, ""), UNATTRIBUTED), _SUB_STEP.pattern, "")
    return case(parents, value=column, else_=own) if parents else own


def _step_bucket() -> dict[str, Any]:
    return {"credits": 0, "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0,
            "llm_calls": 0, "tool_calls": 0, "tool_errors": 0, "subrun_ids": []}


def _totals(summary: Any) -> dict[str, Any] | None:
    total = summary.get("total") if isinstance(summary, dict) else None
    return total if isinstance(total, dict) else None


_TOTAL_KEYS = ("credits", "cost_usd", "tokens_in", "tokens_out", "llm_calls", "tool_calls", "tool_errors")
# Sub-workflows nest a few levels; past this a child's own children are left out.
_MAX_DEPTH = 16


async def _children(db: AsyncSession, run_id: str, entity_id: str) -> list[tuple[str, Any, Any]]:
    """Each child run's id, stored total and parent step, without loading the child rows."""
    return list((await db.execute(
        select(
            WorkflowRun.id,
            WorkflowRun.usage_summary["total"],
            WorkflowRun.trigger_data["parent_step_id"].as_string(),
        ).where(
            WorkflowRun.trigger_data["parent_run_id"].as_string() == str(run_id),
            WorkflowRun.entity_id == entity_id,
        ).order_by(WorkflowRun.created_at, WorkflowRun.id)
    )).all())


async def _unsummarized_total(db: AsyncSession, run_id: str, entity_id: str, seen: set[str]) -> dict[str, Any]:
    """The total of a child with no summary yet (still running, or its summary failed).

    Only the sums a total needs: one aggregate per usage table and the
    grandchildren's stored totals, no per-step grouping and no child row (its
    snapshot and trace are the heavy columns). Nothing is written; the child
    writes its own summary when it settles.
    """
    from packages.core.constants.plans import is_cloud

    seen = seen | {str(run_id)}
    tokens_in, tokens_out, cost, llm_calls = (await db.execute(
        select(
            func.coalesce(func.sum(TokenUsageLog.prompt_tokens), 0),
            func.coalesce(func.sum(TokenUsageLog.completion_tokens), 0),
            func.coalesce(func.sum(TokenUsageLog.cost_usd), 0),
            func.count(),
        ).where(TokenUsageLog.workflow_run_id == run_id, TokenUsageLog.entity_id == entity_id)
    )).one()
    tool_calls, tool_errors = (await db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(case((ToolCallLog.success.is_(False), 1), else_=0)), 0),
        ).where(ToolCallLog.workflow_run_id == run_id, ToolCallLog.entity_id == entity_id)
    )).one()
    total: dict[str, Any] = {
        "credits": 0, "cost_usd": float(cost), "tokens_in": int(tokens_in), "tokens_out": int(tokens_out),
        "llm_calls": int(llm_calls), "tool_calls": int(tool_calls), "tool_errors": int(tool_errors),
    }
    if is_cloud():
        from packages.core.models.billing import CreditUsageLog

        total["credits"] = int(await db.scalar(
            select(func.coalesce(func.sum(CreditUsageLog.total_credit), 0))
            .where(CreditUsageLog.workflow_run_id == run_id, CreditUsageLog.entity_id == entity_id)
        ) or 0)
    if len(seen) > _MAX_DEPTH:
        return total
    for child_id, child_total, _step in await _children(db, run_id, entity_id):
        if str(child_id) in seen:
            continue
        sub = _totals({"total": child_total}) or await _unsummarized_total(db, child_id, entity_id, seen)
        for key in _TOTAL_KEYS:
            total[key] += sub.get(key) or 0
    return total


async def compute_run_usage_summary(db: AsyncSession, run: WorkflowRun) -> dict[str, Any]:
    """The summary from the run's own rows and its children's totals (not written)."""
    from packages.core.constants.plans import is_cloud

    parents = parallel_sub_step_parents(run)
    by_step: dict[str, dict[str, Any]] = {}
    own = {"credits": 0, "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0,
           "llm_calls": 0, "tool_calls": 0, "tool_errors": 0}

    def bucket(step_id: str | None) -> dict[str, Any]:
        return by_step.setdefault(summary_step_id(step_id, parents), _step_bucket())

    token_rows = await db.execute(
        select(
            TokenUsageLog.step_id,
            func.coalesce(func.sum(TokenUsageLog.prompt_tokens), 0),
            func.coalesce(func.sum(TokenUsageLog.completion_tokens), 0),
            func.coalesce(func.sum(TokenUsageLog.cost_usd), 0),
            func.count(),
        ).where(TokenUsageLog.workflow_run_id == run.id, TokenUsageLog.entity_id == run.entity_id).group_by(TokenUsageLog.step_id)
    )
    for step_id, tokens_in, tokens_out, cost, calls in token_rows.all():
        target = bucket(step_id)
        for key, value in (("tokens_in", int(tokens_in)), ("tokens_out", int(tokens_out)), ("llm_calls", int(calls))):
            target[key] += value
            own[key] += value
        target["cost_usd"] += float(cost)
        own["cost_usd"] += float(cost)

    if is_cloud():
        from packages.core.models.billing import CreditUsageLog

        credit_rows = await db.execute(
            select(CreditUsageLog.step_id, func.coalesce(func.sum(CreditUsageLog.total_credit), 0))
            .where(CreditUsageLog.workflow_run_id == run.id, CreditUsageLog.entity_id == run.entity_id).group_by(CreditUsageLog.step_id)
        )
        for step_id, credits in credit_rows.all():
            bucket(step_id)["credits"] += int(credits)
            own["credits"] += int(credits)

    tool_rows = await db.execute(
        select(
            ToolCallLog.step_id, func.count(),
            func.coalesce(func.sum(case((ToolCallLog.success.is_(False), 1), else_=0)), 0),
        ).where(ToolCallLog.workflow_run_id == run.id, ToolCallLog.entity_id == run.entity_id).group_by(ToolCallLog.step_id)
    )
    for step_id, calls, errors in tool_rows.all():
        bucket(step_id)["tool_calls"] += int(calls)
        bucket(step_id)["tool_errors"] += int(errors)
        own["tool_calls"] += int(calls)
        own["tool_errors"] += int(errors)

    subruns = {"count": 0, **{key: 0 for key in _TOTAL_KEYS}}
    for child_id, child_total, parent_step in await _children(db, run.id, run.entity_id):
        total = _totals({"total": child_total}) or await _unsummarized_total(db, child_id, run.entity_id, {str(run.id)})
        subruns["count"] += 1
        for key in _TOTAL_KEYS:
            subruns[key] += total.get(key) or 0
        parent_bucket = bucket(str(parent_step) if parent_step else None)
        parent_bucket["subrun_ids"].append(str(child_id))
        for key in _TOTAL_KEYS:
            parent_bucket[key] += total.get(key) or 0

    return {
        "schema_version": SCHEMA_VERSION,
        "computed_at": datetime.now(timezone.utc).isoformat(),
        "own": own,
        "subruns": subruns,
        "total": {key: own[key] + subruns[key] for key in _TOTAL_KEYS},
        "by_step": by_step,
    }


async def refresh_run_usage_summary(db: AsyncSession, run: WorkflowRun) -> None:
    """Recompute and overwrite the run's summary; the caller commits. Safe to repeat."""
    run.usage_summary = await compute_run_usage_summary(db, run)


async def refresh_usage_summary_if_settled(db: AsyncSession, run_id: str | None) -> None:
    """After a late charge (a media job settled after its run ended), bring a settled run's summary up to date.

    A sub-workflow or foreach child's parent holds the child's total in its
    own, so each settled ancestor is refreshed too, nearest first. The walk
    stops at the first ancestor still running (it computes its summary when it
    settles), at another Entity's run, and after ``_MAX_DEPTH`` levels.
    """
    seen: set[str] = set()
    entity_id = None
    while run_id and str(run_id) not in seen and len(seen) < _MAX_DEPTH:
        seen.add(str(run_id))
        run = await db.get(WorkflowRun, str(run_id))
        if run is None or run.status not in _TERMINAL or (entity_id and run.entity_id != entity_id):
            break
        entity_id = run.entity_id
        await refresh_run_usage_summary(db, run)
        # The parent reads this summary through a query.
        await db.flush()
        trigger_data = run.trigger_data if isinstance(run.trigger_data, dict) else {}
        run_id = trigger_data.get("parent_run_id")
    if entity_id:  # at least one run was refreshed
        await db.commit()
