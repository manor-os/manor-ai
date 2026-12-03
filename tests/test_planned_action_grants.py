"""planned_action_v1 grants: one approved plan item authorizes exact later calls."""

from datetime import datetime, timedelta, timezone

import pytest

from packages.core.models.base import generate_ulid
from packages.core.models.task import Conversation, Message
from packages.core.models.workflow import WorkflowProject
from packages.core.services.planned_action_grants import (
    PLANNED_ACTION_EXCLUDED_TOOLS,
    STANDING_GRANT_TYPE,
    authorize_planned_action_call,
    create_planned_action_grant,
    create_standing_consent_grant,
    find_planned_action_grant,
    find_standing_consent,
    match_planned_action,
    normalize_planned_action_scope,
    planned_action_item_ready,
    verify_owner_request_consent,
)

NOW = datetime(2026, 11, 26, 17, 0, tzinfo=timezone.utc)


def _scope(**overrides):
    scope = {
        "version": 1,
        "item_project_id": "item1",
        "qa_workflow_id": "wf-qa",
        "window": {"not_before": "2026-11-26T16:30:00+00:00", "not_after": "2026-11-26T18:30:00+00:00"},
        "actions": [
            {"tool": "mcp__facebook__publish_instagram_media", "account_id": "acct1", "max_calls": 1,
             "args_match": {"ig_user_id": "ig1"}},
        ],
    }
    scope.update(overrides)
    return scope


def test_normalize_adds_call_counters_and_keeps_actions():
    scope = normalize_planned_action_scope(_scope())
    assert scope["calls"] == [0]
    assert scope["actions"][0]["tool"] == "mcp__facebook__publish_instagram_media"


@pytest.mark.parametrize("bad", [
    {"version": 2},
    {"item_project_id": ""},
    {"qa_workflow_id": ""},
    {"window": {"not_before": "2026-11-26T18:30:00+00:00", "not_after": "2026-11-26T16:30:00+00:00"}},
    {"window": {"not_before": "2026-11-26T16:30:00", "not_after": "2026-11-26T18:30:00+00:00"}},
    {"actions": []},
    {"actions": [{"tool": "mcp__tiktok__post_video", "account_id": "a", "max_calls": 1}]},
    {"actions": [{"tool": "mcp__facebook__publish_instagram_media", "account_id": "", "max_calls": 1}]},
    {"actions": [{"tool": "mcp__facebook__publish_instagram_media", "account_id": "a", "max_calls": 0}]},
    {"actions": [{"tool": "mcp__facebook__publish_instagram_media", "account_id": "a", "max_calls": 501}]},
    {"actions": [{"tool": "web_search", "account_id": "a", "max_calls": 1}]},
])
def test_normalize_rejects_malformed_scope(bad):
    with pytest.raises(ValueError):
        normalize_planned_action_scope(_scope(**bad))


def test_tiktok_is_excluded():
    assert {"mcp__tiktok__post_video", "mcp__tiktok__post_photo"} <= PLANNED_ACTION_EXCLUDED_TOOLS


def test_match_returns_index_for_exact_call():
    scope = normalize_planned_action_scope(_scope())
    assert match_planned_action(scope, tool_name="mcp__facebook__publish_instagram_media",
                                arguments={"ig_user_id": "ig1", "creation_id": "c1"},
                                account_id="acct1", now=NOW) == 0


@pytest.mark.parametrize("change", [
    {"tool_name": "mcp__facebook__create_post"},
    {"account_id": "acct2"},
    {"account_id": None},
    {"arguments": {"ig_user_id": "ig2", "creation_id": "c1"}},
    {"now": datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc)},
    {"now": datetime(2026, 11, 26, 19, 0, tzinfo=timezone.utc)},
])
def test_match_refuses_anything_else(change):
    scope = normalize_planned_action_scope(_scope())
    call = {"tool_name": "mcp__facebook__publish_instagram_media",
            "arguments": {"ig_user_id": "ig1", "creation_id": "c1"}, "account_id": "acct1", "now": NOW}
    call.update(change)
    assert match_planned_action(scope, **call) is None


def test_match_refuses_when_calls_are_used_up():
    scope = normalize_planned_action_scope(_scope())
    scope["calls"] = [1]
    assert match_planned_action(scope, tool_name="mcp__facebook__publish_instagram_media",
                                arguments={"ig_user_id": "ig1"}, account_id="acct1", now=NOW) is None


def test_item_ready_requires_flow_two_pass_on_the_same_bytes():
    scope = normalize_planned_action_scope(_scope())
    ready = {"qa_status": "pass", "qa_checked_sha256": "a" * 64, "content_sha256": "a" * 64,
             "qa_workflow_id": "wf-qa"}
    assert planned_action_item_ready(scope, ready) is True
    for key, value in [("qa_status", "fail"), ("qa_checked_sha256", "b" * 64),
                       ("qa_workflow_id", "other"), ("content_sha256", "")]:
        assert planned_action_item_ready(scope, {**ready, key: value}) is False


READY = {"qa_status": "pass", "qa_checked_sha256": "a" * 64, "content_sha256": "a" * 64,
         "qa_workflow_id": "wf-qa"}


async def _item(db, state):
    project = WorkflowProject(id=generate_ulid(), entity_id="ent1", workspace_id="ws1",
                              project_type="marketing_item", project_key=f"item:{generate_ulid()}",
                              current_stage="ready", state=state, created_by="user1")
    db.add(project)
    await db.flush()
    return project


async def _grant(db, project, **scope_overrides):
    return await create_planned_action_grant(
        db, entity_id="ent1", workspace_id="ws1", workflow_run_id="plan-run",
        scope=_scope(item_project_id=project.id, **scope_overrides), granted_by="user1", now=NOW)


def _call(grant_id, **overrides):
    call = {"grant_id": grant_id, "entity_id": "ent1", "user_id": "user1", "workspace_id": "ws1",
            "tool_name": "mcp__facebook__publish_instagram_media",
            "arguments": {"ig_user_id": "ig1", "creation_id": "c1"}, "account_id": "acct1", "now": NOW}
    call.update(overrides)
    return call


@pytest.mark.asyncio
async def test_create_binds_item_and_expires_after_window(db_session):
    project = await _item(db_session, READY)
    grant = await _grant(db_session, project)
    assert grant.grant_type == "planned_action_v1"
    assert grant.project_id == project.id
    assert grant.expires_at == datetime(2026, 11, 26, 19, 30, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_create_refuses_a_window_that_already_passed(db_session):
    project = await _item(db_session, READY)
    with pytest.raises(ValueError):
        await create_planned_action_grant(
            db_session, entity_id="ent1", workspace_id="ws1", workflow_run_id="plan-run",
            scope=_scope(item_project_id=project.id), granted_by="user1",
            now=datetime(2026, 11, 27, tzinfo=timezone.utc))


@pytest.mark.asyncio
async def test_authorize_consumes_exactly_max_calls(db_session):
    project = await _item(db_session, READY)
    grant = await _grant(db_session, project)
    assert await authorize_planned_action_call(db_session, **_call(grant.id)) is not None
    assert await authorize_planned_action_call(db_session, **_call(grant.id)) is None
    await db_session.refresh(grant)
    assert grant.scope["calls"] == [1]
    assert grant.consumed_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"entity_id": "ent2"}, {"workspace_id": "ws2"}, {"user_id": "user2"},
    {"account_id": "acct2"}, {"tool_name": "mcp__facebook__create_post"},
])
async def test_authorize_refuses_other_scope(db_session, change):
    project = await _item(db_session, READY)
    grant = await _grant(db_session, project)
    assert await authorize_planned_action_call(db_session, **_call(grant.id, **change)) is None


@pytest.mark.asyncio
async def test_authorize_refuses_when_item_changed_after_qa(db_session):
    project = await _item(db_session, {**READY, "content_sha256": "b" * 64})
    grant = await _grant(db_session, project)
    assert await authorize_planned_action_call(db_session, **_call(grant.id)) is None


@pytest.mark.asyncio
async def test_authorize_refuses_revoked(db_session):
    project = await _item(db_session, READY)
    grant = await _grant(db_session, project)
    grant.revoked_at = NOW
    await db_session.flush()
    assert await authorize_planned_action_call(db_session, **_call(grant.id)) is None


@pytest.mark.asyncio
async def test_find_returns_only_live_grant_of_that_owner(db_session):
    project = await _item(db_session, READY)
    grant = await _grant(db_session, project)
    found = await find_planned_action_grant(db_session, entity_id="ent1", workspace_id="ws1",
                                            project_id=project.id, granted_by="user1", now=NOW)
    assert found.id == grant.id
    assert await find_planned_action_grant(db_session, entity_id="ent1", workspace_id="ws1",
                                           project_id=project.id, granted_by="user2", now=NOW) is None


async def _owner_message(db, *, author="user1", workspace="ws1", role="user", kind="user", age_hours=1):
    conversation = Conversation(id=generate_ulid(), entity_id="ent1", user_id="user1", workspace_id=workspace)
    db.add(conversation)
    message = Message(id=generate_ulid(), conversation_id=conversation.id, role=role, content="做一条周末海鲜锅的视频",
                      author_kind=kind, meta={"author_user_id": author},
                      created_at=NOW - timedelta(hours=age_hours))
    db.add(message)
    await db.flush()
    return message


def _verify(message_id, **overrides):
    call = {"message_id": message_id, "entity_id": "ent1", "workspace_id": "ws1", "user_id": "user1",
            "item_count": 1, "latest_not_after": NOW + timedelta(days=2), "now": NOW}
    call.update(overrides)
    return call


@pytest.mark.asyncio
async def test_owner_message_is_consent(db_session):
    message = await _owner_message(db_session)
    consent = await verify_owner_request_consent(db_session, **_verify(message.id))
    assert consent == {"kind": "owner_request", "message_id": message.id}


@pytest.mark.asyncio
async def test_clip_only_owner_message_is_consent(db_session):
    # "拍一段": the owner sends a clip with no text.
    message = await _owner_message(db_session)
    message.content = ""
    message.attachments = {"files": [{"document_id": "doc1", "kind": "video"}]}
    await db_session.flush()
    consent = await verify_owner_request_consent(db_session, **_verify(message.id))
    assert consent["message_id"] == message.id


@pytest.mark.asyncio
@pytest.mark.parametrize("message_kwargs, verify_kwargs", [
    ({"author": "someone-else"}, {}),
    ({"role": "assistant", "kind": "agent"}, {}),
    ({"workspace": "ws2"}, {}),
    ({"age_hours": 25}, {}),
    ({}, {"item_count": 4}),
    ({}, {"latest_not_after": NOW + timedelta(days=8)}),
])
async def test_owner_message_consent_refuses(db_session, message_kwargs, verify_kwargs):
    message = await _owner_message(db_session, **message_kwargs)
    with pytest.raises(ValueError):
        await verify_owner_request_consent(db_session, **_verify(message.id, **verify_kwargs))


@pytest.mark.asyncio
async def test_owner_message_consent_is_used_once(db_session):
    message = await _owner_message(db_session)
    project = await _item(db_session, READY)
    await create_planned_action_grant(db_session, entity_id="ent1", workspace_id="ws1", workflow_run_id="r1",
        scope=_scope(item_project_id=project.id), granted_by="user1", now=NOW,
        consent={"kind": "owner_request", "message_id": message.id})
    with pytest.raises(ValueError):
        await verify_owner_request_consent(db_session, **_verify(message.id))


@pytest.mark.asyncio
async def test_standing_consent_lives_ninety_days_and_can_be_revoked(db_session):
    standing = await create_standing_consent_grant(db_session, entity_id="ent1", workspace_id="ws1",
        workflow_run_id="r1", granted_by="user1", accounts=["acct1"], now=NOW)
    assert standing.grant_type == STANDING_GRANT_TYPE
    assert standing.expires_at == NOW + timedelta(days=90)
    assert (await find_standing_consent(db_session, entity_id="ent1", workspace_id="ws1",
                                        granted_by="user1", now=NOW)).id == standing.id
    standing.revoked_at = NOW
    await db_session.flush()
    assert await find_standing_consent(db_session, entity_id="ent1", workspace_id="ws1",
                                       granted_by="user1", now=NOW) is None
