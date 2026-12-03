"""Class-level guards for the execution-path robustness contracts.

These do not test one instance of a fix; they scan the source so the same
class of regression cannot come back somewhere else in the same function.

1. Every ``continue`` in the dispatcher checkout loop must either record why
   the step was skipped (``_stamp_dispatch_skip``), move the step to a
   terminal/paused status itself, or be one of the explicitly allow-listed
   non-structural skips (retry backoff, target-worker mismatch, dependency
   waiting). A silent ``continue`` is exactly the "pending forever with no
   reason" class the watchdog cannot see.
2. The four dispatcher report surfaces must all check lease ownership before
   touching the step.
"""
from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DISPATCHER_SRC = REPO / "packages/core/dispatcher/service.py"

# ``if <test>: ... continue`` blocks that legitimately skip without a stamp.
# Each entry is a substring that must appear in the ``if`` test's source.
_ALLOWED_UNSTAMPED_SKIP_TESTS = (
    "step_retry_ready",          # retry backoff: the real error already explains it
    "target_worker_id",          # plan pinned to another worker
    'dep_status == "waiting"',   # dependency not done yet: expected
    "len(leased) >= max_n",      # window full for this pass
)


def _function_node(tree: ast.Module, name: str) -> ast.AsyncFunctionDef | ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def _block_records_skip(body: list[ast.stmt]) -> bool:
    """True when the statements around a ``continue`` explain the skip."""
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                target = node.func
                fname = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
                if fname == "_stamp_dispatch_skip":
                    return True
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if (
                        isinstance(tgt, ast.Attribute)
                        and tgt.attr in {"step_status"}
                        and isinstance(tgt.value, ast.Name)
                        and tgt.value.id == "step"
                    ):
                        return True
    return False


def _parent_map(node: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(node):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def test_every_dispatcher_skip_is_stamped_or_allow_listed() -> None:
    source = DISPATCHER_SRC.read_text()
    tree = ast.parse(source)
    fn = _function_node(tree, "_checkout_steps_for_worker_inner")
    parents = _parent_map(fn)
    lines = source.splitlines()

    unexplained: list[str] = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Continue):
            continue
        # Walk up to the nearest ``if`` / ``for`` that owns this continue.
        owner = parents.get(node)
        body: list[ast.stmt] | None = None
        while owner is not None and owner is not fn:
            if isinstance(owner, ast.If):
                body = owner.body if node in ast.walk(ast.Module(body=owner.body, type_ignores=[])) else owner.orelse
                break
            if isinstance(owner, ast.ExceptHandler):
                # ``except SomeError: step.step_status = FAILED; continue``
                body = owner.body
                break
            if isinstance(owner, (ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)):
                body = owner.body
                break
            owner = parents.get(owner)
        if body is None or not isinstance(owner, (ast.If, ast.ExceptHandler)):
            unexplained.append(f"line {node.lineno}: continue outside an if/except block")
            continue
        if _block_records_skip(body):
            continue
        if isinstance(owner, ast.ExceptHandler):
            unexplained.append(
                f"line {node.lineno}: except-block skips the step without failing it"
            )
            continue
        test_src = ast.get_source_segment(source, owner.test) or ""
        if any(marker in test_src for marker in _ALLOWED_UNSTAMPED_SKIP_TESTS):
            continue
        unexplained.append(
            f"line {node.lineno}: `if {test_src.strip()[:80]}` skips the step without "
            "_stamp_dispatch_skip or a status change"
        )
    assert not unexplained, (
        "dispatcher checkout skips a step silently — the executor watchdog can "
        "never escalate a skip it cannot see:\n" + "\n".join(unexplained)
        + f"\n(context: {lines[0][:60]}...)"
    )


@pytest.mark.parametrize(
    "surface",
    ["_complete_lease_inner", "fail_lease", "lease_needs_human", "extend_lease"],
)
def test_every_dispatcher_report_surface_checks_lease_ownership(surface: str) -> None:
    from packages.core.dispatcher.service import Dispatcher

    src = inspect.getsource(getattr(Dispatcher, surface))
    assert re.search(r"_lease_owns_step\(", src), (
        f"Dispatcher.{surface} reports on a step without checking the lease "
        "still owns it — a stale report would overwrite a reset or cancelled step"
    )


# --- a Task stops short of done only in a way somebody is set to lift ----------
#
# Owner rule (2026-11-30): a Task ends in one of three ways: done, waiting on a
# person, or stopped by a person. Any other stop is a technical one, and the
# platform recovers it without asking anyone. Before this, a stop the host
# decided itself (round budget, a crash, a wait it could not resume) carried
# no class, so nothing retried it and it sat in front of the customer.

TASK_LOOP_SRC = REPO / "packages/core/workers/task_agent_loop.py"
WORKERS_DIR = REPO / "packages/core/workers"
#: Files in ``workers/`` allowed to set a Task blocked without ``_block``.
_DIRECT_BLOCKS = {
    # No active Agent can run the Task: only a person can assign one.
    "task_run_host.py": 1,
}


def test_every_stop_of_the_task_loop_names_who_lifts_it() -> None:
    tree = ast.parse(TASK_LOOP_SRC.read_text())
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_block"
    ]
    assert len(calls) >= 10, "the scan found the loop's stops"
    unnamed = [node.lineno for node in calls if "blocked_by" not in {keyword.arg for keyword in node.keywords}]
    assert not unnamed, f"_block() without blocked_by at lines {unnamed}"


def test_nothing_else_in_the_task_workers_blocks_a_task_directly() -> None:
    found: dict[str, int] = {}
    for path in sorted(WORKERS_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Assign):
                continue
            if any(isinstance(target, ast.Attribute) and target.attr == "status" for target in node.targets) and (
                "TaskStatus.BLOCKED" in ast.unparse(node.value)
            ):
                found[path.name] = found.get(path.name, 0) + 1
    assert found == _DIRECT_BLOCKS


@pytest.mark.asyncio
async def test_a_technical_stop_is_the_platforms_to_recover_and_reads_plainly(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from packages.core.services.task_platform_block import TASK_BLOCK_CLASSES, task_block_message
    from packages.core.workers import task_agent_loop as loop

    written = AsyncMock(return_value=True)
    monkeypatch.setattr(loop, "_write_terminal", written)
    monkeypatch.setattr(loop, "_is_initiative_run", AsyncMock(return_value=False))
    monkeypatch.setattr(loop, "_task_locale", AsyncMock(return_value="en"))
    claim = SimpleNamespace(task_id="task-1")

    assert TASK_BLOCK_CLASSES == {"platform", "system", "agent", "person"}
    with pytest.raises(ValueError):
        await loop._block(None, claim, code="x", blocked_by="nobody", message="m", checkpoint={})

    await loop._block(
        None, claim, code="agent_loop_round_budget_exhausted", blocked_by="system",
        message="used its whole budget of 384 model rounds", checkpoint={},
    )
    technical = written.await_args.kwargs
    details = technical["log_metadata"]["coordinator_outcome"]["details"]
    # What platform_recovery reads to retry it, and the cause kept for staff.
    assert details["blocked_by"] == "system" and "384 model rounds" in details["platform_reason"]
    assert technical["log_message"] == task_block_message("system", "en")

    await loop._block(
        None, claim, code=loop._CREDIT_EXHAUSTED_CODE, blocked_by="person",
        message="out of credit", checkpoint={},
    )
    person = written.await_args.kwargs
    assert person["log_message"] == "out of credit"
    assert person["log_metadata"]["coordinator_outcome"]["details"]["blocked_by"] == "person"
