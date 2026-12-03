"""A Workflow wait nobody answers ends like an unanswered authorization.

Staging 2026-11-28: a restaurant Workspace held three "approve these assets
for publication at the planned time" waits for 12-19 days after both
reminders, long past the planned time, with nothing left to end them.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from packages.core.attention import delivery
from packages.core.models.base import generate_ulid
from packages.core.models.task import Conversation, Message
from packages.core.models.workflow import WorkflowDefinition, WorkflowRun
from packages.core.models.workspace import Workspace
from packages.core.services import feature_flags

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)


class _SessionContext:
    def __init__(self, db_session) -> None:
        self.db_session = db_session

    async def __aenter__(self):
        return self.db_session

    async def __aexit__(self, *_args):
        return False


@pytest.fixture
def expiry(db_session, monkeypatch):
    from packages.core.ai import workflow_runner
    from packages.core.services import workflow_wait_expiry

    monkeypatch.setattr(workflow_wait_expiry, "async_session", lambda: _SessionContext(db_session))
    finalized: list[str] = []

    async def finalize(run, _db, **_kwargs):
        finalized.append(run.id)
        return True

    monkeypatch.setattr(workflow_runner, "finalize_workflow_terminal_effects_best_effort", finalize)
    workflow_wait_expiry.finalized = finalized
    return workflow_wait_expiry


async def _workspace(db, *, delivery_on: bool) -> tuple[str, str, WorkflowDefinition]:
    entity_id, workspace_id = generate_ulid(), generate_ulid()
    if delivery_on:
        await feature_flags.seed_known_flags(db)
        await feature_flags.set_override(
            db, key=delivery.FLAG, scope="tenant", scope_id=entity_id, enabled=True,
            set_by_admin_id=None, set_reason="test",
        )
    workflow = WorkflowDefinition(id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id,
                                  name="Produce social item", steps=[])
    db.add_all([Workspace(id=workspace_id, entity_id=entity_id, name="Restaurant", status="active"), workflow])
    return entity_id, workspace_id, workflow


def _paused(entity_id: str, workspace_id: str, workflow: WorkflowDefinition, *, waited: timedelta,
            wait_type: str = "approval", step_id: str = "approve", **fields) -> WorkflowRun:
    started = NOW - waited
    return WorkflowRun(**{
        "id": generate_ulid(), "workflow_id": workflow.id, "entity_id": entity_id, "workspace_id": workspace_id,
        "status": "paused", "current_step_id": step_id, "created_at": started - H,
        "step_results": {step_id: {"status": "paused", "step_id": step_id, "wait_type": wait_type}},
        "execution_trace": [{"node_id": step_id, "status": "paused", "completed_at": started.isoformat()}],
        **fields,
    })


@pytest.mark.asyncio
async def test_a_wait_nobody_answered_in_five_days_ends_and_its_card_says_so(expiry, db_session):
    entity_id, workspace_id, workflow = await _workspace(db_session, delivery_on=True)
    lapsed = _paused(entity_id, workspace_id, workflow, waited=5 * 24 * H + H)
    lapsed_input = _paused(entity_id, workspace_id, workflow, waited=19 * 24 * H, wait_type="input", step_id="brief")
    # Not lapsed yet, not a person's wait, or not reminded here: left alone.
    recent = _paused(entity_id, workspace_id, workflow, waited=4 * 24 * H)
    timer = _paused(entity_id, workspace_id, workflow, waited=9 * 24 * H, wait_type="timer", step_id="cool_down")
    other_entity, other_workspace, other_workflow = await _workspace(db_session, delivery_on=False)
    unreminded = _paused(other_entity, other_workspace, other_workflow, waited=9 * 24 * H)
    conversation = Conversation(id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id,
                                title="Workspace", channel="workspace", scope="workspace_main")
    card = Message(id=generate_ulid(), conversation_id=conversation.id, role="assistant", author_kind="system",
                   content="Approve these exact assets?", message_kind="workflow_activity",
                   pending_action={"kind": "workflow_approval", "workflow_run_id": lapsed.id,
                                   "step_id": "approve", "options": ["approve", "reject"]})
    db_session.add_all([lapsed, lapsed_input, recent, timer, unreminded, conversation, card])
    await db_session.commit()

    assert await expiry.expire_unanswered_workflow_waits(now=NOW) == 2

    for row in (lapsed, lapsed_input, recent, timer, unreminded, card):
        await db_session.refresh(row)
    assert (lapsed.status, lapsed_input.status) == ("cancelled", "cancelled")
    assert expiry.ended_unanswered(lapsed) and lapsed.cancel_source == "system"
    assert sorted(expiry.finalized) == sorted([lapsed.id, lapsed_input.id])
    assert {recent.status, timer.status, unreminded.status} == {"paused"}
    # The card can no longer be answered, and reads as lapsed, not as stopped by someone.
    assert card.resolved_at is not None and card.resolution["choice"] == "expired"

    # A second pass finds nothing more to end.
    assert await expiry.expire_unanswered_workflow_waits(now=NOW + H) == 0


@pytest.mark.asyncio
async def test_a_waiting_subworkflow_ends_its_whole_run_and_a_parked_approval_is_left_to_its_own_expiry(
    expiry, db_session,
):
    from packages.core.models.hitl_request import HitlRequest
    from packages.core.services.workflow_runtime_approvals import CONTEXT_KEY

    entity_id, workspace_id, workflow = await _workspace(db_session, delivery_on=True)
    parent = WorkflowRun(id=generate_ulid(), workflow_id=workflow.id, entity_id=entity_id, workspace_id=workspace_id,
                         status="running", current_step_id="each_post", created_at=NOW - 10 * 24 * H,
                         step_results={}, execution_trace=[])
    child = _paused(entity_id, workspace_id, workflow, waited=6 * 24 * H, trigger_data={"parent_run_id": parent.id})
    parked = _paused(entity_id, workspace_id, workflow, waited=6 * 24 * H, step_id="publish")
    request = HitlRequest(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id, action_key="instagram.post",
        risk_level="medium", origin_kind="tool_call", status="pending", hitl_type="authorize",
        dedup_key=f"test:{generate_ulid()}", payload={}, created_at=NOW - H,
        context={CONTEXT_KEY: {"payload": {"workflow_run_id": parked.id}}},
    )
    db_session.add_all([parent, child, parked, request])
    await db_session.commit()

    assert await expiry.expire_unanswered_workflow_waits(now=NOW) == 1

    for row in (parent, child, parked):
        await db_session.refresh(row)
    assert (parent.status, child.status, parked.status) == ("cancelled", "cancelled", "paused")
    assert expiry.ended_unanswered(parent)
