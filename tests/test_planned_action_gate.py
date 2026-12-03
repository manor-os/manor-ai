"""planned_action_v1 in the Workflow runner and the runtime tool gate."""

from datetime import datetime, timedelta, timezone

import pytest

from packages.core.ai.workflow_runner import WorkflowRunner, _trusted_workflow_context
from packages.core.models.base import generate_ulid
from packages.core.models.task import Conversation, Message
from packages.core.models.workflow import WorkflowActionGrant, WorkflowProject
from packages.core.services.planned_action_grants import (
    create_planned_action_grant,
    create_standing_consent_grant,
)
from tests.test_automated_run_approvals import _running_workflow

APPROVED = {"status": "completed", "resumed": True, "wait_type": "approval", "approved": True}


def _window():
    now = datetime.now(timezone.utc)
    return {"not_before": (now - timedelta(minutes=5)).isoformat(),
            "not_after": (now + timedelta(hours=2)).isoformat()}


async def _ready_item(db, ids):
    project = WorkflowProject(
        id=generate_ulid(), entity_id=ids["entity_id"], workspace_id=ids["workspace_id"],
        project_type="marketing_item", project_key=f"item:{generate_ulid()}", current_stage="ready",
        created_by=ids["user_id"],
        state={"qa_status": "pass", "qa_checked_sha256": "a" * 64, "content_sha256": "a" * 64,
               "qa_workflow_id": "wf-qa"})
    db.add(project)
    await db.commit()
    return project


def _scope(project_id, account_id="acct1"):
    return {"version": 1, "item_project_id": project_id, "qa_workflow_id": "wf-qa", "window": _window(),
            "actions": [{"tool": "mcp__facebook__publish_instagram_media", "account_id": account_id,
                         "max_calls": 1, "args_match": {"ig_user_id": "ig1"}}]}


def _grant_step(**config):
    return {"id": "grant", "type": "workflow_action_grant",
            "config": {"operation": "create", "grant_type": "planned_action_v1", "output_var": "grant", **config}}


async def _run_step(db, run, step):
    return await WorkflowRunner()._execute_workflow_action_grant_step(step, {}, run, db)


async def _approved(db, run, ids, approved=True):
    run.step_results = {"approve_plan": {**APPROVED, "approved": approved, "approved_by": ids["user_id"]}}
    await db.commit()


@pytest.mark.asyncio
async def test_runner_creates_planned_grant_after_owner_approval(db_session):
    ids, run = await _running_workflow(db_session)
    project = await _ready_item(db_session, ids)
    await _approved(db_session, run, ids)
    result = await _run_step(db_session, run, _grant_step(
        approval_step_id="approve_plan", project_id=project.id, scope=_scope(project.id)))
    assert result["status"] == "completed", result
    grant = await db_session.get(WorkflowActionGrant, result["output"]["grant_id"])
    assert grant.grant_type == "planned_action_v1"
    assert grant.scope["consent"] == {"kind": "approval", "step_id": "approve_plan"}
    # Lives until the item's window closes (plus grace), not the default one-day grant TTL clamp.
    assert grant.expires_at > datetime.now(timezone.utc) + timedelta(hours=2)
    assert _trusted_workflow_context(run)["workflow_action_grant_id"] == grant.id


@pytest.mark.asyncio
async def test_runner_creates_one_planned_grant_per_scope(db_session):
    ids, run = await _running_workflow(db_session)
    first, second = await _ready_item(db_session, ids), await _ready_item(db_session, ids)
    await _approved(db_session, run, ids)
    result = await _run_step(db_session, run, _grant_step(
        approval_step_id="approve_plan", scopes=[_scope(first.id), _scope(second.id)]))
    assert result["status"] == "completed" and result["output"]["count"] == 2
    grants = [await db_session.get(WorkflowActionGrant, gid) for gid in result["output"]["grant_ids"]]
    assert {grant.project_id for grant in grants} == {first.id, second.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [False, None])
async def test_runner_refuses_planned_grants_without_owner_approval(db_session, approved):
    ids, run = await _running_workflow(db_session)
    item = await _ready_item(db_session, ids)
    if approved is not None:
        await _approved(db_session, run, ids, approved=approved)
    result = await _run_step(db_session, run, _grant_step(approval_step_id="approve_plan", scopes=[_scope(item.id)]))
    assert result["status"] == "failed"


@pytest.mark.asyncio
async def test_runner_refuses_a_scope_naming_another_workspaces_project(db_session):
    ids, run = await _running_workflow(db_session)
    other_ids, _ = await _running_workflow(db_session)
    foreign = await _ready_item(db_session, other_ids)
    await _approved(db_session, run, ids)
    result = await _run_step(db_session, run, _grant_step(approval_step_id="approve_plan", scopes=[_scope(foreign.id)]))
    assert result["status"] == "failed"


@pytest.mark.asyncio
async def test_runner_attach_puts_live_grant_in_trusted_context(db_session):
    ids, run = await _running_workflow(db_session)
    project = await _ready_item(db_session, ids)
    grant = await create_planned_action_grant(
        db_session, entity_id=ids["entity_id"], workspace_id=ids["workspace_id"], workflow_run_id="plan-run",
        scope=_scope(project.id), granted_by=ids["user_id"])
    await db_session.commit()
    attach = {"id": "attach", "type": "workflow_action_grant",
              "config": {"operation": "attach", "project_id": project.id, "output_var": "grant"}}
    result = await _run_step(db_session, run, attach)
    assert result["status"] == "completed" and result["output"]["attached"] is True
    assert _trusted_workflow_context(run)["workflow_action_grant_id"] == grant.id


@pytest.mark.asyncio
async def test_runner_attach_without_grant_attaches_nothing(db_session):
    ids, run = await _running_workflow(db_session)
    project = await _ready_item(db_session, ids)
    attach = {"id": "attach", "type": "workflow_action_grant",
              "config": {"operation": "attach", "project_id": project.id, "output_var": "grant"}}
    result = await _run_step(db_session, run, attach)
    assert result["status"] == "completed" and result["output"]["attached"] is False
    assert not _trusted_workflow_context(run).get("workflow_action_grant_id")


@pytest.mark.asyncio
async def test_project_step_keeps_planned_grant_only_for_its_project(db_session):
    ids, run = await _running_workflow(db_session)
    item, other = await _ready_item(db_session, ids), await _ready_item(db_session, ids)
    grant = await create_planned_action_grant(
        db_session, entity_id=ids["entity_id"], workspace_id=ids["workspace_id"], workflow_run_id="plan-run",
        scope=_scope(item.id), granted_by=ids["user_id"])
    await db_session.commit()
    runner = WorkflowRunner()
    await runner._execute_workflow_action_grant_step({"id": "attach", "type": "workflow_action_grant",
        "config": {"operation": "attach", "project_id": item.id}}, {}, run, db_session)

    def get_step(project_id):
        return {"id": "get", "type": "workflow_project", "config": {
            "operation": "get", "project_type": "marketing_item", "project_id": project_id, "output_var": "p"}}

    result = await runner._execute_workflow_project_step(get_step(item.id), {}, run, db_session)
    assert result["status"] == "completed", result
    assert _trusted_workflow_context(run)["workflow_action_grant_id"] == grant.id
    await runner._execute_workflow_project_step(get_step(other.id), {}, run, db_session)
    assert not _trusted_workflow_context(run).get("workflow_action_grant_id")


async def _owner_message(db, ids):
    conversation = Conversation(id=generate_ulid(), entity_id=ids["entity_id"], user_id=ids["user_id"],
                                workspace_id=ids["workspace_id"])
    message = Message(id=generate_ulid(), conversation_id=conversation.id, role="user", content="推一下新品",
                      author_kind="user", meta={"author_user_id": ids["user_id"]})
    db.add_all([conversation, message])
    await db.commit()
    return message


@pytest.mark.asyncio
async def test_runner_grants_from_the_owners_own_message(db_session):
    ids, run = await _running_workflow(db_session)
    item = await _ready_item(db_session, ids)
    message = await _owner_message(db_session, ids)
    result = await _run_step(db_session, run, _grant_step(
        project_id=item.id, consent_message_id=message.id, scope=_scope(item.id)))
    assert result["status"] == "completed", result
    grant = await db_session.get(WorkflowActionGrant, result["output"]["grant_id"])
    assert grant.scope["consent"] == {"kind": "owner_request", "message_id": message.id}


@pytest.mark.asyncio
async def test_runner_grants_from_standing_consent_for_covered_accounts_only(db_session):
    ids, run = await _running_workflow(db_session)
    item = await _ready_item(db_session, ids)
    standing = await create_standing_consent_grant(
        db_session, entity_id=ids["entity_id"], workspace_id=ids["workspace_id"], workflow_run_id="r0",
        granted_by=ids["user_id"], accounts=["acct1"])
    await db_session.commit()
    covered = await _run_step(db_session, run, _grant_step(
        project_id=item.id, standing_grant_id=standing.id, scope=_scope(item.id)))
    assert covered["status"] == "completed", covered
    uncovered = await _run_step(db_session, run, _grant_step(
        project_id=item.id, standing_grant_id=standing.id, scope=_scope(item.id, account_id="other")))
    assert uncovered["status"] == "failed"


@pytest.mark.asyncio
async def test_runner_standing_consent_needs_an_approval_and_can_be_found(db_session):
    ids, run = await _running_workflow(db_session)
    step = {"id": "standing", "type": "workflow_action_grant", "config": {
        "operation": "create", "grant_type": "planned_action_standing_v1", "approval_step_id": "approve_plan",
        "accounts": ["acct1"], "output_var": "standing"}}
    assert (await _run_step(db_session, run, step))["status"] == "failed"
    await _approved(db_session, run, ids)
    created = await _run_step(db_session, run, step)
    assert created["status"] == "completed", created
    found = await _run_step(db_session, run, {"id": "find", "type": "workflow_action_grant",
                                              "config": {"operation": "find_standing", "output_var": "s"}})
    assert found["output"] == {"grant_id": created["output"]["grant_id"], "active": True,
                               "expires_at": created["output"]["expires_at"]}


# ── Runtime tool gate ────────────────────────────────────────────────

TOOL = "mcp__facebook__publish_instagram_media"


async def _publishing_rule(db, ids, effect):
    from packages.core.governance import update_policy
    from packages.core.governance.approval_policy import ApprovalPolicyOverride, ApprovalRule
    from packages.core.governance.policy import WorkspacePolicy

    await update_policy(db, entity_id=ids["entity_id"], workspace_id=ids["workspace_id"], policy=WorkspacePolicy(
        approval=ApprovalPolicyOverride(mode="confirm_changes", rules=[ApprovalRule(
            id="publish-rule", effect=effect, selector={"kind": "category", "category": "publishing"},
        )])), changed_by=ids["user_id"])
    await db.commit()


async def _gate_call(ids, run, grant_id, *, surface=None, account_id="acct1", **arg_overrides):
    from dataclasses import replace

    from packages.core.ai.runtime.approval_service import guard_runtime_tool_action
    from packages.core.ai.runtime.surfaces import ChatSurface
    from tests.test_runtime_guard_unified_store import _runtime_envelope

    args = {"ig_user_id": "ig1", "creation_id": "c1",
            "_workflow_run_id_from_context": run.id, "_workflow_action_grant_id_from_context": grant_id}
    args.update(arg_overrides)
    envelope = replace(_runtime_envelope(ids, name=TOOL), surface=surface or ChatSurface.WORKFLOW_AGENT_STEP)
    return await guard_runtime_tool_action(
        **ids, conversation_id=None, name=TOOL, arguments=args, runtime_envelope=envelope,
        operation_id=f"runtime:workflow:{run.id}:call:{generate_ulid()}", account_id=account_id)


@pytest.fixture
def gate_db(db_session, monkeypatch):
    from packages.core import database
    from tests.test_runtime_guard_unified_store import _SessionContext

    monkeypatch.setattr(database, "async_session", lambda: _SessionContext(db_session))
    return db_session


async def _planned(db, ids):
    project = await _ready_item(db, ids)
    grant = await create_planned_action_grant(
        db, entity_id=ids["entity_id"], workspace_id=ids["workspace_id"], workflow_run_id="plan-run",
        scope=_scope(project.id), granted_by=ids["user_id"])
    await db.commit()
    return project, grant


def _error(result):
    import json
    return json.loads(result)["error"] if result else None


@pytest.mark.asyncio
async def test_gate_allows_planned_call_over_an_ask_rule_and_spends_it(gate_db):
    from sqlalchemy import select

    from packages.core.models.hitl_request import HitlRequest

    ids, run = await _running_workflow(gate_db)
    await _publishing_rule(gate_db, ids, "ask")
    _project, grant = await _planned(gate_db, ids)
    assert await _gate_call(ids, run, grant.id) is None
    hitl = (await gate_db.execute(select(HitlRequest).where(HitlRequest.entity_id == ids["entity_id"]))).scalars().all()
    assert hitl == []
    # The single call is spent: the same call again goes to a person.
    assert _error(await _gate_call(ids, run, grant.id)) == "approval_required"


@pytest.mark.asyncio
async def test_gate_still_denies_a_deny_rule(gate_db):
    ids, run = await _running_workflow(gate_db)
    await _publishing_rule(gate_db, ids, "deny")
    _project, grant = await _planned(gate_db, ids)
    assert _error(await _gate_call(ids, run, grant.id)) == "blocked_by_governance"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"ig_user_id": "someone-else"}, {"account_id": "acct2"}, {"account_id": None}])
async def test_gate_asks_when_the_call_leaves_the_plan(gate_db, change):
    ids, run = await _running_workflow(gate_db)
    await _publishing_rule(gate_db, ids, "ask")
    _project, grant = await _planned(gate_db, ids)
    assert _error(await _gate_call(ids, run, grant.id, **change)) == "approval_required"


@pytest.mark.asyncio
async def test_gate_ignores_planned_grant_outside_a_workflow(gate_db):
    from packages.core.ai.runtime.surfaces import ChatSurface

    ids, run = await _running_workflow(gate_db)
    await _publishing_rule(gate_db, ids, "ask")
    _project, grant = await _planned(gate_db, ids)
    result = await _gate_call(ids, run, grant.id, surface=ChatSurface.WORKSPACE_CHAT)
    assert _error(result) == "approval_required"
