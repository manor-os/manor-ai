"""A short typed or spoken verdict resolves the one open Workflow approval card."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from packages.core.models.base import generate_ulid
from packages.core.models.task import Conversation, Message
from packages.core.models.user import User
from packages.core.models.workflow import WorkflowDefinition, WorkflowRun
from packages.core.services.chat_approvals import resolve_chat_approval_turn
from packages.core.services.workflow_chat_projection import project_workflow_step
from packages.core.services.workflow_run_trace import build_execution_snapshot


async def _paused_plan(db, *, entity_id=None, user_id=None, conversation_id=None):
    entity_id = entity_id or generate_ulid()
    user_id = user_id or generate_ulid()
    conversation_id = conversation_id or generate_ulid()
    run_id, workflow_id, binding_id = generate_ulid(), generate_ulid(), generate_ulid()
    step = {
        "id": "approve_plan", "type": "wait", "name": "Approve this week's plan",
        "config": {"wait_type": "approval", "message": "Approve this week's plan.",
                   "options": ["approve", "reject"], "approval_values": ["approve"],
                   "response_variable": "plan_decision"},
        "next": ["done"],
    }
    steps = [step, {"id": "done", "type": "end", "name": "Done"}]
    new_rows = []
    if await db.get(User, user_id) is None:
        new_rows.append(User(id=user_id, entity_id=entity_id, email=f"{user_id}@example.com",
                             password_hash="test-only", role="owner", status="active"))
    if await db.get(Conversation, conversation_id) is None:
        new_rows.append(Conversation(id=conversation_id, entity_id=entity_id, user_id=user_id,
                                     workspace_id=None, title="Chat", scope="channel"))
    activity_id = generate_ulid()
    activity = Message(id=activity_id, conversation_id=conversation_id, role="system", content="Running.",
                       author_kind="system", message_kind="workflow_activity",
                       meta={"workflow_run_id": run_id, "workflow_binding_id": binding_id,
                             "workflow_title": "Weekly plan", "workflow_status": "running", "workflow_steps": []})
    run = WorkflowRun(
        id=run_id, workflow_id=workflow_id, entity_id=entity_id, binding_id=binding_id, trigger_source="mcp",
        status="paused", current_step_id=step["id"], variables={},
        step_results={step["id"]: {"status": "paused", "wait_type": "approval"}},
        trigger_data={"_workflow_chat_origin": {"enabled": True, "conversation_id": conversation_id,
                                                "activity_message_id": activity_id,
                                                "projection": {"progress": True}, "wait_bridge": True}},
        definition_snapshot={"name": "weekly-plan", "nodes": steps}, execution_trace=[], started_by=user_id)
    workflow = WorkflowDefinition(id=workflow_id, entity_id=entity_id, created_by=user_id, name="weekly-plan",
                                  trigger_type="manual", steps=steps, variables={}, tags=[])
    run.execution_snapshot = build_execution_snapshot(workflow)
    db.add_all([*new_rows, activity, workflow, run])
    await db.commit()
    await project_workflow_step(db, run=run, step=step, status="paused",
                                result={"status": "paused", "wait_type": "approval",
                                        "output": "Approve this week's plan."})
    await db.commit()
    return {"entity_id": entity_id, "user_id": user_id, "conversation_id": conversation_id}, run


@pytest.fixture
def no_enqueue(monkeypatch):
    queued: list[str] = []
    monkeypatch.setattr("packages.core.ai.workflow_runner.WorkflowRunner.enqueue",
                        staticmethod(lambda run_id, *args, **kwargs: queued.append(run_id) or True))
    return queued


async def _reply(db, ids, text):
    return await resolve_chat_approval_turn(db, conversation_id=ids["conversation_id"],
                                            entity_id=ids["entity_id"], user_id=ids["user_id"], message=text)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply, choice", [("可以", "approve"), ("好的。", "approve"), ("ok", "approve"),
                                           ("不要", "reject"), ("别发", "reject")])
async def test_a_short_verdict_resolves_the_open_card(db_session, no_enqueue, reply, choice):
    ids, run = await _paused_plan(db_session)
    response, saved_text, save_user, metadata = await _reply(db_session, ids, reply)
    assert response and save_user is True and saved_text is None
    assert metadata == {"approval_kind": "workflow"}
    await db_session.commit()
    await db_session.refresh(run)
    if choice == "approve":
        assert run.status == "running" and run.step_results["approve_plan"]["approved"] is True
        assert no_enqueue == [run.id]
    else:
        assert run.status != "paused" and run.step_results["approve_plan"].get("approved") is not True
    card = (await db_session.execute(select(Message).where(
        Message.conversation_id == ids["conversation_id"], Message.pending_action.isnot(None)))).scalar_one()
    assert card.resolved_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["可以吗？", "可以，但是把价格改一下", "这周别发了", "帮我看看"])
async def test_a_question_or_instruction_goes_to_the_agent(db_session, no_enqueue, reply):
    ids, run = await _paused_plan(db_session)
    assert await _reply(db_session, ids, reply) == (None, None, True, None)
    await db_session.refresh(run)
    assert run.status == "paused" and no_enqueue == []


@pytest.mark.asyncio
async def test_two_open_cards_resolve_neither(db_session, no_enqueue):
    ids, first = await _paused_plan(db_session)
    _, second = await _paused_plan(db_session, **ids)
    assert await _reply(db_session, ids, "可以") == (None, None, True, None)
    for run in (first, second):
        await db_session.refresh(run)
        assert run.status == "paused"


@pytest.mark.asyncio
async def test_only_the_person_who_started_the_run_can_approve_by_reply(db_session, no_enqueue):
    ids, run = await _paused_plan(db_session)
    other = generate_ulid()
    db_session.add(User(id=other, entity_id=ids["entity_id"], email=f"{other}@example.com",
                        password_hash="test-only", role="member", status="active"))
    await db_session.commit()
    response, *_ = await _reply(db_session, {**ids, "user_id": other}, "可以")
    assert response is None
    await db_session.refresh(run)
    assert run.status == "paused"
