"""A developer's trace of one run: its steps, each with the model and tool calls it made.

Built from the run's ``execution_trace`` and the usage and tool-call rows
tied to it by ``workflow_run_id``. Credits are shown, never the platform's
cost. Tool arguments are redacted again on the way out and lose ``_`` keys.
A foreach child is listed by id only; read its own trace (its own access check).
"""
from __future__ import annotations

import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from packages.core.execution_scope import (
    CAPTURE_CONTEXT_KEY,
    CAPTURE_EXPIRED,
    keeps_full_record,
    run_runtime_context,
    scope_for_run,
)
from packages.core.models.usage import TokenUsageLog, ToolCallLog
from packages.core.models.workflow import WorkflowRun
from packages.core.services.workflow_run_trace import redact_sensitive_value, summarize_trace_text
from packages.core.services.workflow_run_usage import (
    UNATTRIBUTED,
    compute_run_usage_summary,
    parallel_sub_step_parents,
    summary_step_id,
    summary_step_id_column,
)

logger = logging.getLogger(__name__)

# Late writes (fire-and-forget tool rows, media settled after the run) land within a day.
LIVE_SUMMARY_WINDOW = timedelta(hours=24)
EXTERNAL_AGENT_SOURCE = "external_agent"
MAX_OFFSET = 1_000_000


class TraceCursorError(ValueError):
    """A cursor this route did not hand out."""


def encode_cursor(data: dict[str, int]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(value: str | None, key: str) -> int:
    """The offset in a cursor handed out for ``key`` (steps or one step's calls); 0 without a cursor."""
    if not value:
        return 0
    try:
        data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except ValueError as exc:
        raise TraceCursorError("bad cursor") from exc
    offset = data[key] if isinstance(data, dict) and set(data) == {key} else None
    if type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
        raise TraceCursorError("bad cursor")
    return offset


def without_cost(value: Any) -> Any:
    """The value with every ``cost_usd`` removed (R7: credits only)."""
    if isinstance(value, dict):
        return {key: without_cost(child) for key, child in value.items() if key != "cost_usd"}
    if isinstance(value, list):
        return [without_cost(child) for child in value]
    return value


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else value


def _bare_step(step_id: str) -> dict[str, Any]:
    """A step with calls but no trace entry (the unattributed bucket, or a step past the trace's capacity)."""
    return {"step_id": step_id, "type": "unattributed" if step_id == UNATTRIBUTED else "",
            "child_run_ids": [], "bare": True}


def _trace_steps(run: WorkflowRun) -> list[dict[str, Any]]:
    steps: dict[str, dict[str, Any]] = {}
    for entry in run.execution_trace or []:
        if not isinstance(entry, dict) or not entry.get("node_id"):
            continue
        node_id = str(entry["node_id"])
        step = steps.setdefault(node_id, {
            "step_id": node_id, "type": entry.get("node_type") or "", "status": None,
            "started_at": None, "finished_at": None, "duration_ms": None,
            "input_summary": None, "output_summary": None, "error": None, "child_run_ids": [],
        })
        step["status"] = entry.get("status")
        for key, source in (("started_at", "started_at"), ("finished_at", "completed_at"),
                            ("duration_ms", "duration_ms"), ("input_summary", "input_summary"),
                            ("output_summary", "output_summary")):
            if entry.get(source) is not None:
                step[key] = entry[source]
        if entry.get("error"):
            step["error"] = summarize_trace_text(entry["error"], fallback="")
        for child_id in entry.get("child_run_ids") or []:
            if child_id not in step["child_run_ids"]:
                step["child_run_ids"].append(child_id)
    return list(steps.values())


async def _rows(
    db: AsyncSession, model, run_id: str, step_ids: list[str], parents: dict[str, str], skip: int, keep: int,
) -> list[Any]:
    """The run's rows for these steps (with their parallel sub-steps): ``keep`` per step, after ``skip``."""
    if not step_ids:
        return []
    step = summary_step_id_column(model.step_id, parents)
    inner = select(model, step.label("summary_step")).where(model.workflow_run_id == run_id).subquery()
    ranked = select(inner, func.row_number().over(
        partition_by=inner.c.summary_step, order_by=(inner.c.created_at, inner.c.id),
    ).label("rank")).where(inner.c.summary_step.in_(step_ids)).subquery()
    row = aliased(model, ranked)
    result = await db.execute(
        select(row).where(ranked.c.rank > skip, ranked.c.rank <= skip + keep)
        .order_by(ranked.c.created_at, ranked.c.id)
    )
    return list(result.scalars().all())


def _without_internal_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_internal_keys(child) for key, child in value.items() if not str(key).startswith("_")}
    if isinstance(value, list):
        return [_without_internal_keys(child) for child in value]
    return value


def _clean_args(args: Any) -> Any:
    return redact_sensitive_value(_without_internal_keys(args))


def run_capture_state(run: WorkflowRun) -> dict[str, Any]:
    """Whether the run keeps full records. ``available`` is what its row says; storage is not asked.

    A record past its expiry is not read, whether or not the purge has reached it.
    """
    kept = run_runtime_context(run).get(CAPTURE_CONTEXT_KEY)
    mode = "full" if kept in ("full", CAPTURE_EXPIRED) else "summary"
    state = "none" if mode == "summary" else "available" if keeps_full_record(run) else "expired"
    return {"mode": mode, "expires_at": _iso(run.capture_expires_at), "state": state}


async def with_capture_ids(trace: dict[str, Any], *, entity_id: str) -> dict[str, Any]:
    """The trace page with ``capture_id`` on each call that has a record.

    Asks object storage once, so call it after the database work. Storage that
    does not answer leaves the page without ids and the state ``unavailable``.
    """
    from packages.core.services import object_store, run_capture

    if trace["capture"]["state"] != "available":
        return trace
    try:
        if object_store.object_store() is None:
            raise RuntimeError("object storage is not configured")
        kinds = await run_capture.list_run_captures(entity_id, trace["run"]["id"])
    except Exception as exc:  # noqa: BLE001 - the trace is useful without its records
        logger.warning("run records could not be listed run=%s: %s", trace["run"]["id"], type(exc).__name__)
        trace["capture"]["state"] = "unavailable"
        return trace
    for step in trace["steps"]:
        for calls, kind in (("llm_calls", "llm"), ("tool_calls", "tool")):
            for call in step[calls]:
                if kinds.get(call["id"]) == kind:
                    call["capture_id"] = call["id"]
    return trace


async def build_run_trace(
    db: AsyncSession,
    run: WorkflowRun,
    *,
    step_id: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
    calls_limit: int = 100,
) -> dict[str, Any]:
    """One page of the run's trace: ``limit`` steps, or one step's calls past a cursor."""
    from packages.core.constants.plans import is_cloud

    offset = decode_cursor(cursor, "calls" if step_id else "steps")
    steps = _trace_steps(run)
    call_offset = offset if step_id else 0
    if step_id:
        page = [step for step in steps if step["step_id"] == step_id] or [_bare_step(step_id)]
        more_steps = False
    else:
        page = steps[offset:offset + limit]
        more_steps = offset + limit < len(steps)
        if not more_steps:
            page = [*page, _bare_step(UNATTRIBUTED)]

    parents = parallel_sub_step_parents(run)
    ids = [step["step_id"] for step in page]
    # One more than the limit tells whether calls follow.
    token_rows = await _rows(db, TokenUsageLog, run.id, ids, parents, call_offset, calls_limit + 1)
    tool_rows = await _rows(db, ToolCallLog, run.id, ids, parents, call_offset, calls_limit + 1)

    credits: dict[str, int] = {}
    if is_cloud() and token_rows:
        from packages.core.models.billing import CreditUsageLog

        credit_rows = await db.execute(
            select(CreditUsageLog.token_usage_log_id, func.sum(CreditUsageLog.total_credit))
            .where(CreditUsageLog.token_usage_log_id.in_([row.id for row in token_rows]))
            .group_by(CreditUsageLog.token_usage_log_id)
        )
        credits = {str(token_id): int(total or 0) for token_id, total in credit_rows.all()}

    llm_by_step: dict[str, list[dict[str, Any]]] = {}
    agents_by_step: dict[str, list[str]] = {}
    for row in token_rows:
        key = summary_step_id(row.step_id, parents)
        llm_by_step.setdefault(key, []).append({
            "id": row.id, "step_id": row.step_id, "model": row.model, "provider": row.provider,
            "tokens_in": row.prompt_tokens, "tokens_out": row.completion_tokens,
            "cache_read_tokens": row.cache_read_tokens, "credits": credits.get(str(row.id)),
            "duration_ms": row.duration_ms, "billing_mode": row.billing_mode, "source": row.source,
            "created_at": _iso(row.created_at), "capture_id": None,
        })
        if row.source == EXTERNAL_AGENT_SOURCE and row.operation_id:
            agents = agents_by_step.setdefault(key, [])
            if row.operation_id not in agents:
                agents.append(row.operation_id)
    tools_by_step: dict[str, list[dict[str, Any]]] = {}
    for row in tool_rows:
        tools_by_step.setdefault(summary_step_id(row.step_id, parents), []).append({
            "id": row.id, "step_id": row.step_id, "tool_name": row.tool_name, "source": row.source,
            "args": _clean_args(row.tool_args), "outcome": row.outcome, "success": row.success,
            "error": summarize_trace_text(row.error, fallback="") if row.error else None,
            "result_chars": row.result_chars, "duration_ms": row.duration_ms,
            "created_at": _iso(row.created_at), "capture_id": None,
        })

    calls_truncated = False
    out_steps = []
    for step in page:
        key = step["step_id"]
        llm = llm_by_step.get(key, [])
        tools = tools_by_step.get(key, [])
        bare = step.get("bare", False)
        if bare and not llm and not tools:
            continue
        entry = {
            **{name: value for name, value in step.items() if name != "bare"},
            "llm_calls": llm[:calls_limit], "tool_calls": tools[:calls_limit],
            "external_agent_run_ids": agents_by_step.get(key, []),
            "llm_calls_truncated": len(llm) > calls_limit, "tool_calls_truncated": len(tools) > calls_limit,
        }
        calls_truncated = calls_truncated or entry["llm_calls_truncated"] or entry["tool_calls_truncated"]
        out_steps.append(entry)

    if step_id:
        next_cursor = encode_cursor({"calls": offset + calls_limit}) if calls_truncated else None
    else:
        next_cursor = encode_cursor({"steps": offset + limit}) if more_steps else None

    summary = run.usage_summary if isinstance(run.usage_summary, dict) else None
    recent = run.completed_at is None or run.completed_at > datetime.now(timezone.utc) - LIVE_SUMMARY_WINDOW
    # Counting live reads every unsettled child, so only the run's first page does it.
    if not cursor and not step_id and (summary is None or recent):
        summary = await compute_run_usage_summary(db, run)
    scope = scope_for_run(run)
    return {
        "run": {
            "id": run.id, "workflow_id": run.workflow_id, "workspace_id": run.workspace_id,
            "status": run.status, "execution_mode": scope.execution_mode, "test_run_id": scope.test_run_id,
            "started_at": _iso(run.started_at), "completed_at": _iso(run.completed_at),
            "usage_summary": without_cost(summary),
        },
        "capture": run_capture_state(run),
        "steps": out_steps,
        "next_cursor": next_cursor,
    }
