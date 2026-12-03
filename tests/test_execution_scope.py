"""The execution scope: which run, step, Task and Workspace a piece of work belongs to, and its mode."""
from __future__ import annotations

import ast
import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from packages.core.execution_scope import (
    ExecutionScope,
    bind_scope,
    chat_turn_scope_overrides,
    current_scope,
    is_test_scope,
    run_mode_columns,
    scope_for_run,
    scope_from_params,
    scoped,
    use_scope,
)
from packages.core.services.workflow_run_trace_api import run_capture_state


def test_use_scope_restores_the_outer_scope_even_when_the_body_raises():
    # Catches: a failed step leaving its run and step attribution on whatever runs next.
    with use_scope(workflow_run_id="run_outer"):
        with pytest.raises(RuntimeError):
            with use_scope(step_id="step_a"):
                assert current_scope().step_id == "step_a"
                raise RuntimeError("boom")
        assert current_scope() == ExecutionScope(workflow_run_id="run_outer")
    assert current_scope() == ExecutionScope()


@pytest.mark.asyncio
async def test_gathered_siblings_never_see_each_others_scope():
    # Catches: foreach children run with asyncio.gather writing usage to a sibling's run.
    seen: dict[str, str | None] = {}

    async def child(run_id: str) -> None:
        with use_scope(workflow_run_id=run_id):
            await asyncio.sleep(0)
            seen[run_id] = current_scope().workflow_run_id

    await asyncio.gather(child("run_a"), child("run_b"))
    assert seen == {"run_a": "run_a", "run_b": "run_b"}
    assert current_scope().workflow_run_id is None


@pytest.mark.asyncio
async def test_to_thread_carries_the_scope():
    with use_scope(workflow_run_id="run_t", step_id="s"):
        assert await asyncio.to_thread(lambda: current_scope().step_id) == "s"


@pytest.mark.asyncio
async def test_bind_scope_inside_a_scoped_coroutine_never_leaks_to_its_caller():
    @scoped
    async def step() -> str | None:
        bind_scope(step_id="inner")
        await asyncio.sleep(0)
        return current_scope().step_id

    with use_scope(workflow_run_id="run_1", step_id="outer"):
        assert await step() == "inner"
        assert current_scope().step_id == "outer"


def test_scope_round_trips_through_params():
    scope = ExecutionScope(
        workflow_run_id="run_1", step_id="draft", task_id="task_1", workspace_id="ws_1",
        execution_mode="test", test_run_id="tr_1", test_attempt_id="ta_1", capture="full",
        capture_expires_at="2026-11-30T00:00:00+00:00",
    )
    assert scope_from_params(scope.to_params()) == scope
    assert scope_from_params({"execution_mode": "bogus", "capture": "everything"}) == ExecutionScope()
    assert scope_from_params(None) == ExecutionScope()


def test_scope_for_run_reads_its_columns_and_trusted_context_only():
    # Catches: a caller-supplied trigger field marking a live run as a test (or carrying capture).
    later = datetime.now(timezone.utc) + timedelta(days=1)
    run = SimpleNamespace(
        id="run_1", workspace_id="ws_1", execution_mode="test", test_run_id="tr_1", capture_expires_at=later,
        trigger_data={
            "test_attempt_id": "forged", "capture": "full",
            "_workflow_runtime_context": {"task_id": "task_1", "test_attempt_id": "ta_1", "capture": "full"},
        },
    )
    assert scope_for_run(run) == ExecutionScope(
        workflow_run_id="run_1", task_id="task_1", workspace_id="ws_1", execution_mode="test",
        test_run_id="tr_1", test_attempt_id="ta_1", capture="full", capture_expires_at=later.isoformat(),
    )
    live = SimpleNamespace(id="run_2", workspace_id=None, trigger_data={"test_attempt_id": "forged"})
    assert scope_for_run(live) == ExecutionScope(workflow_run_id="run_2")


@pytest.mark.parametrize("expires_in", [None, timedelta(seconds=-1)], ids=["no-expiry", "past-expiry"])
def test_a_full_record_ends_at_its_expiry_whatever_the_context_says(expires_in):
    # Catches: a pause or cancel that read the row before the purge putting "full" back on a
    # run no purge will look at again, and a retry taking a full record from it.
    now = datetime.now(timezone.utc)
    run = SimpleNamespace(
        id="run_1", workspace_id=None, capture_expires_at=now + expires_in if expires_in else None,
        trigger_data={"_workflow_runtime_context": {"capture": "full"}},
    )
    assert scope_for_run(run) == ExecutionScope(workflow_run_id="run_1")
    assert run_mode_columns(run)["capture_expires_at"] is None
    assert run_capture_state(run)["state"] == "expired"


def test_a_scope_records_fully_only_until_its_expiry():
    now = datetime.now(timezone.utc)
    later = (now + timedelta(hours=1)).isoformat()
    assert ExecutionScope(capture="full", capture_expires_at=later).records_fully(now) is True
    # The run outlived its record while it worked.
    assert ExecutionScope(capture="full", capture_expires_at=later).records_fully(now + timedelta(hours=2)) is False
    for expires_at in (None, "soon", "2999-01-01T00:00:00"):
        assert ExecutionScope(capture="full", capture_expires_at=expires_at).records_fully(now) is False
    assert ExecutionScope(capture_expires_at=later).records_fully(now) is False


def test_a_test_workspace_counts_as_test_even_for_a_live_scope():
    assert is_test_scope(ExecutionScope(execution_mode="test")) is True
    assert is_test_scope(ExecutionScope(test_run_id="tr_1")) is True
    assert is_test_scope(ExecutionScope(), SimpleNamespace(kind="test")) is True
    assert is_test_scope(ExecutionScope(), SimpleNamespace(kind="project")) is False
    assert is_test_scope(ExecutionScope()) is False


def test_a_chat_turn_is_a_test_only_when_its_conversation_says_so():
    assert chat_turn_scope_overrides(None, workspace_id="ws_1") == {}
    assert chat_turn_scope_overrides({"title": "x"}, workspace_id="ws_1") == {}
    assert chat_turn_scope_overrides(
        {"test_attempt_id": "ta_1", "test_run_id": "tr_1"}, workspace_id="ws_1",
    ) == {"execution_mode": "test", "test_attempt_id": "ta_1", "test_run_id": "tr_1", "workspace_id": "ws_1"}


@pytest.mark.asyncio
async def test_a_run_in_a_test_workspace_is_a_test_run(db_session):
    # Catches: a live-mode run in a hidden test Workspace counted as live work.
    from packages.core.execution_scope import is_test_run
    from packages.core.models.base import generate_ulid
    from packages.core.models.workspace import Workspace

    ws = Workspace(id=generate_ulid(), entity_id=generate_ulid(), name="T", status="active", kind="test")
    db_session.add(ws)
    await db_session.flush()
    assert await is_test_run(db_session, SimpleNamespace(id="r", workspace_id=ws.id, trigger_data={})) is True
    assert await is_test_run(db_session, SimpleNamespace(id="r", workspace_id=None, trigger_data={})) is False


def _new_run_rows(tree: ast.AST) -> list[tuple[int, bool]]:
    """``(line, states its mode)`` of every place the module makes a ``workflow_runs`` row."""
    names = {"WorkflowRun"} | {
        alias.asname
        for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        for alias in node.names if alias.name == "WorkflowRun" and alias.asname
    }

    def called(node: ast.AST) -> str | None:
        return getattr(node, "id", None) or getattr(node, "attr", None)

    rows = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if called(node.func) in names:
            spread = [keyword.value for keyword in node.keywords if keyword.arg is None]
            rows.append((node.lineno, any(
                isinstance(value, ast.Call) and called(value.func) == "run_mode_columns" for value in spread
            )))
        elif called(node.func) == "insert" and any(called(argument) in names for argument in node.args):
            rows.append((node.lineno, False))
    return rows


def test_every_new_run_row_states_its_mode():
    # Static contract (R3): a place that makes a run without the mode columns lets a test run's
    # retry or child run live, or keeps a full record forever.
    root = Path(__file__).resolve().parents[1]
    skipped = {"node_modules", "tests", "__pycache__", ".venv", "venv", "site-packages", "dist", "build", ".next"}
    found = []
    for package in ("packages", "apps", "scripts"):
        for directory, dirs, names in os.walk(root / package):
            dirs[:] = sorted(name for name in dirs if name not in skipped)
            for name in sorted(names):
                if not name.endswith(".py"):
                    continue
                path = Path(directory) / name
                source = path.read_text(encoding="utf-8")
                if "WorkflowRun" in source:
                    where = path.relative_to(root)
                    found += [(f"{where}:{line}", ok) for line, ok in _new_run_rows(ast.parse(source))]
    assert len(found) >= 6, "the scan no longer finds where runs are made"
    assert [place for place, ok in found if not ok] == []


def test_a_run_made_from_another_takes_its_mode_and_its_own_expiry():
    now = datetime(2026, 11, 23, tzinfo=timezone.utc)
    source = SimpleNamespace(
        id="run_1", workspace_id=None, execution_mode="test", test_run_id="tr_1",
        capture_expires_at=now + timedelta(days=1),
        trigger_data={"_workflow_runtime_context": {"capture": "full"}},
    )
    copied = {"execution_mode": "test", "test_run_id": "tr_1", "capture_expires_at": now + timedelta(days=7)}
    assert run_mode_columns(source, now=now) == copied
    assert run_mode_columns(execution_mode="test", test_run_id="tr_1", capture="full", now=now) == copied
    assert run_mode_columns() == {"execution_mode": "live", "test_run_id": None, "capture_expires_at": None}
    for unknown in ({"execution_mode": "dry"}, {"capture": "all"}):
        with pytest.raises(ValueError):
            run_mode_columns(**unknown)
