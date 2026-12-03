"""A run that only tries a Workflow out does not act outside Manor, and no approval setting is touched for it."""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock

import pytest

from packages.core.governance.action_effects import ACTION_EFFECTS
from packages.core.governance.approval_policy import ApprovalCategory
from packages.core.governance.policy import PolicyDecision
from packages.core.governance.service import rehearsal_performs
from packages.core.services.runtime_authorization.domain import PermissionDecision

pytestmark = pytest.mark.unit


def test_a_rehearsal_does_what_stays_inside_and_nothing_else():
    def performs(impact, category, gate="policy"):
        return rehearsal_performs(impact=impact, category=category, gate=gate)

    assert performs("read", "read") and performs("reversible", "files") and performs("reversible", "workspace")
    for outside in ("communication", "publishing", "purchases", "automation"):
        assert not performs("external", outside)
    assert not performs("destructive", "deletion")
    # Someone else's screen, a person to ask, another run to hand to, an effect nobody declared.
    assert not performs("reversible", "browser")
    assert not performs("reversible", "workspace", "leaf_only")
    assert not performs(None, None) and not performs("unknown", "unknown")


def test_every_declared_effect_that_leaves_manor_is_one_a_rehearsal_does_not_perform():
    """Guards the class: an action declared later is placed by its declared effect, not by a list here."""
    assert set(get_args(ApprovalCategory)) == {
        "read", "browser", "files", "communication", "publishing", "deletion", "purchases", "automation",
        "workspace", "unknown"}, "a new category: decide whether a rehearsal performs it"
    for key, effect in ACTION_EFFECTS.items():
        performed = rehearsal_performs(impact=effect.impact, category=effect.category, gate=effect.gate.value)
        if effect.impact in {"external", "destructive"} or effect.category in {
                "communication", "publishing", "purchases", "deletion", "browser"}:
            assert not performed, key


async def _gate(monkeypatch, tool: str, arguments: dict, *, rehearsal: bool) -> tuple[str | None, AsyncMock]:
    from packages.core import database
    from packages.core.ai.runtime import approval_service, envelope
    from packages.core.ai.runtime.approval_classifier import classify_runtime_tool
    from packages.core.ai.runtime.surfaces import ChatSurface
    from packages.core.governance import approvals, service as governance
    from packages.core.services import runtime_authorization

    run = SimpleNamespace(trigger_data={"_workflow_runtime_context": {"rehearsal": True}} if rehearsal else {})

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(get=AsyncMock(return_value=run))

    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(runtime_authorization, "authorize_runtime_action",
                        AsyncMock(return_value=PermissionDecision.allow()))
    monkeypatch.setattr(envelope, "runtime_effective_tool_scope",
                        lambda **kwargs: SimpleNamespace(searchable_tool_names=lambda: {tool}))
    monkeypatch.setattr(governance, "workflow_run_execution_block", AsyncMock(return_value=None))
    # The account's own settings, reached only when the rehearsal lets the action through.
    policy = AsyncMock(return_value=PolicyDecision(False, reason="the account's own rule"))
    monkeypatch.setattr(approvals, "_policy_decision", policy)
    result = await approval_service.guard_runtime_tool_action(
        name=tool, arguments={**arguments, "_workflow_run_id_from_context": "run-1"}, entity_id="e", user_id="u",
        workspace_id=None, conversation_id=None, classification=classify_runtime_tool(tool, arguments),
        operation_id="runtime:run:call:one",
        runtime_envelope=SimpleNamespace(surface=ChatSurface.WORKFLOW_AGENT_STEP, metadata={}, principal=None,
                                         discovered_tool_grants=None),
    )
    return result, policy


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,arguments", [
    ("send_email", {"to": "owner@example.test", "subject": "Daily report", "body": "Sales were 8,420."}),
    ("request_input", {"question": "Which store?"}),
])
async def test_a_rehearsal_run_does_not_send_or_ask_and_reads_no_approval_setting(monkeypatch, tool, arguments):
    result, policy = await _gate(monkeypatch, tool, arguments, rehearsal=True)
    assert "not_performed_in_rehearsal" in result and '"action_executed": false' in result
    policy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,arguments", [
    ("write_file", {"path": "report.md", "content": "Sales were 8,420."}),
    ("record_stat_assessment", {}),
])
async def test_a_rehearsal_run_does_what_stays_inside_under_the_accounts_own_settings(monkeypatch, tool, arguments):
    result, policy = await _gate(monkeypatch, tool, arguments, rehearsal=True)
    assert "not_performed_in_rehearsal" not in str(result)
    policy.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_ordinary_run_is_judged_by_the_accounts_settings_alone(monkeypatch):
    result, policy = await _gate(monkeypatch, "send_email", {"to": "owner@example.test", "subject": "s", "body": "b"},
                                 rehearsal=False)
    assert "not_performed_in_rehearsal" not in str(result) and "blocked_by_governance" in result
    policy.assert_awaited_once()
