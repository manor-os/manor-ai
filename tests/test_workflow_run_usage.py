"""A run's usage summary and the Workspace run health built on runs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from packages.core.models.base import generate_ulid
from packages.core.models.usage import TokenUsageLog, ToolCallLog
from packages.core.models.workflow import WorkflowRun
from packages.core.models.workspace import Workspace


def _run(entity_id: str, workspace_id: str | None, **fields) -> WorkflowRun:
    run_id = fields.pop("id", None) or generate_ulid()
    return WorkflowRun(
        id=run_id, workflow_id="wf_1", entity_id=entity_id, workspace_id=workspace_id,
        lineage_root_run_id=fields.pop("lineage_root_run_id", run_id), attempt_number=1,
        status=fields.pop("status", "completed"), variables={}, step_results={},
        trigger_data=fields.pop("trigger_data", {}), **fields,
    )


def _tokens(entity_id, run_id, step_id, prompt, completion, cost=None):
    return TokenUsageLog(
        id=generate_ulid(), entity_id=entity_id, model="m", prompt_tokens=prompt,
        completion_tokens=completion, total_tokens=prompt + completion, cost_usd=cost,
        workflow_run_id=run_id, step_id=step_id, source="workflow",
    )


def _tool(entity_id, run_id, step_id, *, success=True):
    return ToolCallLog(
        id=generate_ulid(), entity_id=entity_id, tool_name="web_search", workflow_run_id=run_id,
        step_id=step_id, success=success, outcome="success" if success else "error",
    )


@pytest.mark.asyncio
async def test_the_summary_groups_by_step_and_adds_each_childs_total(db_session):
    # Catches: sub-step usage missing from its step (including a parallel sub-step
    # with its own id), unattributed usage dropped, a child's spend missing from
    # its parent, or a retry family summed together.
    from packages.core.services.workflow_run_usage import compute_run_usage_summary

    entity_id = generate_ulid()
    parent = _run(entity_id, None, execution_snapshot={"steps": [
        {"id": "draft", "type": "llm"},
        {"id": "fan", "type": "parallel", "config": {"steps": [{"type": "llm"}, {"id": "gated", "type": "llm"}]}},
    ]})
    child = _run(
        entity_id, None, trigger_data={"parent_run_id": parent.id, "parent_step_id": "each"},
        usage_summary={"schema_version": 1, "total": {
            "credits": 5, "cost_usd": 0.5, "tokens_in": 7, "tokens_out": 3,
            "llm_calls": 2, "tool_calls": 3, "tool_errors": 1,
        }},
    )
    db_session.add_all([
        parent, child,
        _tokens(entity_id, parent.id, "draft", 100, 20, 0.01),
        _tokens(entity_id, parent.id, "fan_sub_0", 10, 2, 0.002),
        _tokens(entity_id, parent.id, "gated", 4, 1),
        _tokens(entity_id, parent.id, None, 1, 1),
        _tokens(entity_id, child.id, "inner", 999, 999),
        _tool(entity_id, parent.id, "draft"),
        _tool(entity_id, parent.id, "draft", success=False),
    ])
    await db_session.flush()

    summary = await compute_run_usage_summary(db_session, parent)

    assert summary["schema_version"] == 1
    assert summary["own"] == {
        "credits": 0, "cost_usd": pytest.approx(0.012), "tokens_in": 115, "tokens_out": 24,
        "llm_calls": 4, "tool_calls": 2, "tool_errors": 1,
    }
    assert summary["by_step"]["draft"]["llm_calls"] == 1 and summary["by_step"]["draft"]["tool_calls"] == 2
    assert summary["by_step"]["draft"]["tool_errors"] == 1
    assert summary["by_step"]["fan"]["tokens_in"] == 14 and summary["by_step"]["fan"]["llm_calls"] == 2
    assert "gated" not in summary["by_step"]
    assert summary["by_step"]["_unattributed"]["llm_calls"] == 1
    assert summary["by_step"]["each"]["subrun_ids"] == [child.id]
    assert {key: summary["by_step"]["each"][key] for key in ("llm_calls", "tool_calls", "tool_errors")} == {
        "llm_calls": 2, "tool_calls": 3, "tool_errors": 1,
    }
    assert summary["subruns"] == {
        "count": 1, "credits": 5, "cost_usd": 0.5, "tokens_in": 7, "tokens_out": 3,
        "llm_calls": 2, "tool_calls": 3, "tool_errors": 1,
    }
    assert summary["total"] == {
        "credits": 5, "cost_usd": pytest.approx(0.512), "tokens_in": 122, "tokens_out": 27,
        "llm_calls": 6, "tool_calls": 5, "tool_errors": 2,
    }


@pytest.mark.asyncio
async def test_a_child_without_a_summary_counts_its_own_rows_and_its_childrens_totals(db_session):
    # Catches: a child still running (or whose summary failed) dropping its spend, or its own
    # children's spend, from its parent's total.
    from packages.core.services.workflow_run_usage import compute_run_usage_summary

    entity_id = generate_ulid()
    parent = _run(entity_id, None)
    child = _run(entity_id, None, status="running", trigger_data={"parent_run_id": parent.id, "parent_step_id": "each"})
    grandchild = _run(
        entity_id, None, trigger_data={"parent_run_id": child.id},
        usage_summary={"total": {
            "credits": 0, "cost_usd": 0.25, "tokens_in": 30, "tokens_out": 6,
            "llm_calls": 2, "tool_calls": 3, "tool_errors": 1,
        }},
    )
    db_session.add_all([
        parent, child, grandchild,
        _tokens(entity_id, child.id, "inner", 10, 2, 0.1),
        _tool(entity_id, child.id, "inner", success=False),
        _tokens(entity_id, grandchild.id, "deep", 999, 999),
    ])
    await db_session.flush()

    summary = await compute_run_usage_summary(db_session, parent)

    assert summary["subruns"] == {
        "count": 1, "credits": 0, "cost_usd": pytest.approx(0.35), "tokens_in": 40, "tokens_out": 8,
        "llm_calls": 3, "tool_calls": 4, "tool_errors": 2,
    }
    assert summary["by_step"]["each"]["subrun_ids"] == [child.id]
    assert {key: summary["by_step"]["each"][key] for key in ("llm_calls", "tool_calls", "tool_errors")} == {
        "llm_calls": 3, "tool_calls": 4, "tool_errors": 2,
    }


@pytest.mark.asyncio
async def test_a_late_charge_on_a_child_run_reaches_every_settled_ancestor(db_session):
    # Catches: a clip charged after a sub-workflow child settled leaving its parent's total
    # (what top-level run health reads) short, or an unsettled ancestor written early.
    from packages.core.services.workflow_run_usage import (
        refresh_run_usage_summary,
        refresh_usage_summary_if_settled,
    )

    entity_id = generate_ulid()
    root = _run(entity_id, None, status="running")
    parent = _run(entity_id, None, trigger_data={"parent_run_id": root.id})
    child = _run(entity_id, None, trigger_data={"parent_run_id": parent.id, "parent_step_id": "clip"})
    db_session.add_all([root, parent, child, _tokens(entity_id, child.id, "clip", 5, 1)])
    await db_session.flush()
    await refresh_run_usage_summary(db_session, child)
    await refresh_run_usage_summary(db_session, parent)
    db_session.add(_tokens(entity_id, child.id, "clip", 100, 20))
    await db_session.flush()

    await refresh_usage_summary_if_settled(db_session, child.id)

    await db_session.refresh(parent)
    await db_session.refresh(root)
    assert child.usage_summary["total"]["tokens_in"] == 105
    assert parent.usage_summary["subruns"]["tokens_in"] == 105
    assert parent.usage_summary["subruns"]["llm_calls"] == 2
    assert parent.usage_summary["total"]["tokens_out"] == 21
    assert root.usage_summary is None


@pytest.mark.asyncio
async def test_run_health_counts_top_level_live_runs_per_workspace_window(db_session):
    # Catches: test runs, child runs, node tests or cancelled runs moving a failure rate
    # a rollout gate reads, or one Workspace's window applied to another.
    from packages.core.services.run_health import workspace_run_health

    entity_id = generate_ulid()
    ws_a = Workspace(id=generate_ulid(), entity_id=entity_id, name="A", status="active")
    ws_b = Workspace(id=generate_ulid(), entity_id=entity_id, name="B", status="active")
    ws_test = Workspace(id=generate_ulid(), entity_id=entity_id, name="T", status="active", kind="test")
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=3)
    parent = _run(entity_id, ws_a.id, created_at=now)
    rows = [
        parent,
        _run(entity_id, ws_a.id, created_at=now, usage_summary={"total": {"credits": 4}}),
        _run(entity_id, ws_a.id, status="failed", error="model provider outage: upstream", created_at=now),
        _run(entity_id, ws_a.id, status="cancelled", created_at=now),
        _run(entity_id, ws_a.id, status="failed", execution_mode="test", created_at=now),
        _run(entity_id, ws_a.id, status="failed", test_run_id="tr_1", created_at=now),
        _run(entity_id, ws_a.id, status="failed", trigger_source="node_test", created_at=now),
        _run(entity_id, ws_a.id, status="failed", trigger_data={"parent_run_id": parent.id}, created_at=now),
        _run(entity_id, ws_b.id, status="failed", error="boom", created_at=old),
        _run(entity_id, ws_test.id, status="failed", created_at=now),
    ]
    db_session.add_all([ws_a, ws_b, ws_test, *rows])
    await db_session.flush()

    health = await workspace_run_health(
        db_session, [ws_a.id, ws_b.id, ws_test.id],
        {ws_a.id: now - timedelta(hours=1), ws_b.id: now - timedelta(days=7), ws_test.id: now - timedelta(days=7)},
        now + timedelta(minutes=1),
    )

    assert health[ws_a.id] == {
        "runs": 4, "completed": 2, "failed": 1, "platform_failed": 1, "failure_rate": pytest.approx(1 / 3),
        "credits": 4, "credits_complete": False,
    }
    assert health[ws_b.id]["failed"] == 1 and health[ws_b.id]["failure_rate"] == 1.0
    assert health[ws_test.id] == {
        "runs": 0, "completed": 0, "failed": 0, "platform_failed": 0, "failure_rate": None,
        "credits": 0, "credits_complete": True,
    }
