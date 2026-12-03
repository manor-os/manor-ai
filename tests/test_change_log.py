"""The Workspace change log foundation: rows, cleaning, origin and transactions."""
from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select, text

from auth_helpers import register_user_and_get_token
from packages.core import change_log
from packages.core.change_log import HIDDEN, MAX_SIDE_BYTES, contains_hidden, is_omitted, record_change
from packages.core.goals.service import update_goal
from packages.core.models.automation_revision import AutomationRevision
from packages.core.models.base import generate_ulid
from packages.core.models.goal import Goal
from packages.core.models.workspace import Workspace
from packages.core.revisions import bump_revision, record_created, record_deleted
from packages.core.services.auth_service import create_access_token

from packages.core.change_origin import (
    ChangeOrigin, current_change_origin, origin_from_claims, request_origin_scope, use_change_origin,
)


@pytest.mark.parametrize(("claims", "expected"), [
    ({"sub": "u1"}, ("ui", None, {})),
    ({"sub": "u1", "azp": "oauth-client"}, ("api", "oauth-client", {})),
    ({"sub": "u1", "azp": "pat:01PAT", "act": {"sub": "mcp:pat:01PAT"}}, ("mcp", "pat:01PAT", {})),
    ({"sub": "u1", "azp": "pat:01PAT"}, ("mcp", "pat:01PAT", {})),
    ({"sub": "u1", "typ": "impersonation", "impersonation_session_id": "sess1"},
     ("ui", None, {"support_session": "sess1"})),
], ids=["browser", "oauth-api", "mcp-internal", "pat", "support-session"])
def test_origin_from_claims(claims, expected):
    origin = origin_from_claims(claims)
    assert (origin.source, origin.actor_client, dict(origin.context)) == expected
    assert (origin.actor_kind, origin.actor_id) == ("user", "u1")


def test_use_change_origin_overrides_merges_context_and_restores():
    with request_origin_scope():
        assert current_change_origin() == ChangeOrigin()
        with use_change_origin(source="agent", actor_kind="agent", actor_id="a1",
                               context={"task_id": "t1", "ignored_key": "x"}):
            with use_change_origin(context={"conversation_id": "c1"}):
                inner = current_change_origin()
        assert (inner.source, inner.actor_id) == ("agent", "a1")
        assert dict(inner.context) == {"task_id": "t1", "conversation_id": "c1"}
        assert current_change_origin().source == "system"
    with pytest.raises(ValueError):
        with use_change_origin(source="revert"):
            pass


async def test_record_change_cleans_secrets_and_translations_and_keeps_changed_fields(db_session):
    before = {
        "system_prompt": "old", "tools": ["a"],
        "config": {"env_var_values": {"KEY": "secret"}, "credentials_configured": True, "mode": "x",
                   "i18n": {"zh": {"_auto": True, "title": "机器"}}},
    }
    after = {**before, "system_prompt": "new", "config": {**before["config"], "mode": "y"}}
    with use_change_origin(source="mcp", actor_kind="user", actor_id="u1", actor_client="pat:01P",
                           context={"draft_id": "D1", "task_id": "T1"}):
        row = await record_change(
            db_session, target_kind="skill", target_id=generate_ulid(), workspace_id="ws1",
            entity_id="e1", revision=2, operation="update", before=before, after=after,
            summary="Skill prompt changed",
        )
    stored = await db_session.get(AutomationRevision, row.id)
    assert stored.before == {"system_prompt": "old", "config": {"mode": "x"}}
    assert stored.after == {"system_prompt": "new", "config": {"mode": "y"}}
    assert (stored.source, stored.actor_client, stored.changed_by_kind, stored.changed_by_id) == (
        "mcp", "pat:01P", "user", "u1")
    assert (stored.draft_id, stored.context) == ("D1", {"task_id": "T1"})
    assert "secret" not in str(stored.before) + str(stored.after) + str(stored.patch)


_SECRET = "hunter2-abcdef0123456789"
_FLOW_WITH_SECRETS = {
    "steps": [{
        "id": "call", "type": "http", "config": {
            "url": f"https://bot:{_SECRET}@api.example.test/v1?api_key={_SECRET}&page=2",
            "headers": {"Authorization": f"Bearer {_SECRET}", "X-Auth": _SECRET, "Accept": "application/json",
                        "X-Api-Key": "{{crm_key}}"},
            "query_list": [{"key": "Authorization", "value": _SECRET}, {"name": "page", "value": "2"}],
            "body": '{"clientSecret": "%s", "max_tokens": 256}' % _SECRET,
            "text_body": '{"password": "{{crm_password}}"}',
        },
    }],
    "variables": [{"key": "stripe_secret_key", "default": ""}, {"key": "smtp_password", "default": _SECRET}],
    "config": {"channels": [{"role": "external", "config": {"public_token": _SECRET}}], "credentials": {"u": _SECRET}},
    "input_schema": {"type": "object", "properties": {
        "api_key": {"type": "string", "description": "Your key", "default": _SECRET}}},
    "settings": {"max_tokens": 4000, "token_count": 12, "env_vars": [{"name": "API_KEY", "required": True}]},
}


def test_a_side_never_holds_a_credential_and_says_where_one_was():
    clean = change_log.sanitize_side("workflow_definition", _FLOW_WITH_SECRETS)
    assert _SECRET not in str(clean)
    config = clean["steps"][0]["config"]
    assert config["headers"] == {"Authorization": HIDDEN, "X-Auth": HIDDEN, "Accept": "application/json",
                                 "X-Api-Key": "{{crm_key}}"}
    assert config["query_list"] == [{"key": "Authorization", "value": HIDDEN}, {"name": "page", "value": "2"}]
    assert config["url"].startswith("https://") and config["url"].endswith("&page=2")
    assert "max_tokens" in config["body"] and config["text_body"] == '{"password": "{{crm_password}}"}'
    assert clean["variables"][0]["default"] == "" and clean["variables"][1]["default"] == HIDDEN
    assert clean["config"] == {"channels": [{"role": "external", "config": {"public_token": HIDDEN}}],
                               "credentials": HIDDEN}
    # Names of settings and declared fields are not credentials.
    assert clean["input_schema"]["properties"]["api_key"] == {
        "type": "string", "description": "Your key", "default": HIDDEN}
    assert clean["settings"] == _FLOW_WITH_SECRETS["settings"]
    assert all(contains_hidden(clean[key]) for key in ("steps", "variables", "config", "input_schema"))
    assert not contains_hidden(clean["settings"])
    assert change_log.sanitize_side("workflow_definition", clean) == clean


async def test_a_changed_credential_shows_as_a_hidden_change_and_an_unchanged_one_does_not(db_session):
    row = await record_change(
        db_session, target_kind="workflow_binding", target_id=generate_ulid(), workspace_id="ws1", entity_id="e1",
        revision=2, operation="update",
        before={"variables": {"api_token": "one"}, "config": {"api_token": "same"}, "name": "a"},
        after={"variables": {"api_token": "two"}, "config": {"api_token": "same"}, "name": "b"},
        patch={"variables": {"api_token": "two"}}, summary=f"Set the header Authorization: Bearer {_SECRET}",
    )
    assert row.before == {"variables": {"api_token": HIDDEN}, "name": "a"}
    assert row.after == {"variables": {"api_token": HIDDEN}, "name": "b"}
    assert row.patch == {"variables": {"api_token": HIDDEN}}
    assert _SECRET not in row.summary and row.summary.startswith("Set the header Authorization:")


async def test_a_change_to_machine_translations_alone_is_not_a_change(db_session):
    goal = await _goal(db_session)
    config = {"mode": "x"}
    translated = {"mode": "x", "i18n": {"zh": {"_auto": True, "title": "机器"}}}
    assert await bump_revision(
        db_session, goal, patch={"measurement_source": translated}, before={"measurement_source": config},
    ) == 1
    assert goal.revision == 1 and await _goal_revisions(db_session, goal.id) == []
    workspace = Workspace(id=generate_ulid(), entity_id=goal.entity_id, name="Translated", operation_revision=3)
    assert await change_log.record_operation_change(
        db_session, workspace, before={"operating_model": {"app_view": config}},
        after={"operating_model": {"app_view": translated}},
    ) is None


async def test_no_side_is_stored_as_sql_null(db_session):
    goal = await _goal(db_session)
    await record_created(db_session, goal)
    stored = (await db_session.execute(text(
        "SELECT before IS NULL, patch IS NULL, context IS NULL, after IS NULL FROM automation_revisions "
        "WHERE target_id = :id"), {"id": goal.id})).one()
    assert tuple(stored) == (True, True, True, False)


async def test_an_oversized_side_is_kept_as_a_digest(db_session):
    huge = {"steps": ["x" * (MAX_SIDE_BYTES + 10)]}
    row = await record_change(
        db_session, target_kind="workflow_definition", target_id=generate_ulid(), workspace_id=None,
        entity_id="e1", revision=1, operation="create", before=None, after=huge,
    )
    assert row.before is None
    assert is_omitted(row.after) and row.after["_omitted"] == "too_large" and row.after["bytes"] > MAX_SIDE_BYTES


async def _goal(db, **extra):
    goal = Goal(entity_id=generate_ulid(), title="Rev", metric_key="mrr",
                target_value=Decimal("100"), status="active", **extra)
    db.add(goal)
    await db.flush()
    return goal


async def test_bump_revision_takes_the_database_value_and_records_before(db_session):
    goal = await _goal(db_session)
    # Another writer moved the row without this session seeing it.
    await db_session.execute(text("UPDATE goals SET revision = revision + 5 WHERE id = :id"), {"id": goal.id})
    new = await bump_revision(db_session, goal, patch={"status": "paused"}, before={"status": "active"})
    assert new == 7 and goal.revision == 7
    row = (await db_session.execute(select(AutomationRevision).where(
        AutomationRevision.target_id == goal.id))).scalar_one()
    assert (row.revision, row.operation, row.before, row.after, row.source) == (
        7, "update", {"status": "active"}, {"status": "paused"}, "system")


async def _logged(db, goal_id, revision):
    # A row logged before the target's revision column caught up (pre-change-log
    # writes, or an earlier row with the same id).
    await record_change(db, target_kind="goal", target_id=goal_id, workspace_id=None, entity_id="e1",
                        revision=revision, operation="update", before={"status": "a"}, after={"status": "b"})


async def _goal_revisions(db, goal_id):
    return [(r.operation, r.revision) for r in (await db.execute(
        select(AutomationRevision).where(AutomationRevision.target_id == goal_id)
        .order_by(AutomationRevision.revision))).scalars()]


async def test_bump_revision_lands_above_a_logged_revision_the_row_never_reached(db_session):
    goal = await _goal(db_session)
    await _logged(db_session, goal.id, 4)
    assert await bump_revision(db_session, goal, patch={"status": "paused"}, before={"status": "active"}) == 5
    assert goal.revision == 5


async def test_a_row_recreated_with_a_logged_id_records_above_its_history(db_session):
    goal_id = generate_ulid()
    await _logged(db_session, goal_id, 3)
    goal = await _goal(db_session, id=goal_id)
    await record_created(db_session, goal)
    assert goal.revision == 4
    assert await bump_revision(db_session, goal, patch={"status": "paused"}, before={"status": "active"}) == 5
    assert await _goal_revisions(db_session, goal_id) == [("update", 3), ("create", 4), ("update", 5)]


async def test_deleting_a_row_behind_its_log_records_above_it(db_session):
    goal = await _goal(db_session)
    await _logged(db_session, goal.id, 3)
    await record_deleted(db_session, goal)
    assert await _goal_revisions(db_session, goal.id) == [("update", 3), ("delete", 4)]


@pytest.mark.parametrize(("origin", "named", "recorded"), [
    # Runtime scheduling passes TaskActor kinds ("manor" = the master agent).
    ({}, {"changed_by_kind": "manor"}, ("agent", None)),
    ({"source": "agent", "actor_kind": "agent", "actor_id": "agent1"}, {"changed_by_kind": "agent"},
     ("agent", "agent1")),
    ({}, {"changed_by_kind": "user"}, ("system", None)),
    ({"source": "agent", "actor_kind": "agent", "actor_id": "agent1"}, {"changed_by_kind": "user"},
     ("agent", "agent1")),
    ({}, {"changed_by_kind": "user", "changed_by_id": "u1"}, ("user", "u1")),
], ids=["master-agent", "origin-agent", "nameless-person", "nameless-person-of-an-agent", "person"])
async def test_bump_revision_names_who_really_changed_it(db_session, origin, named, recorded):
    goal = await _goal(db_session)
    with use_change_origin(**origin):
        await bump_revision(db_session, goal, patch={"status": "paused"}, before={"status": "active"}, **named)
    row = (await db_session.execute(select(AutomationRevision).where(
        AutomationRevision.target_id == goal.id))).scalar_one()
    assert (row.changed_by_kind, row.changed_by_id) == recorded


async def test_a_failed_audit_write_rolls_the_change_back(db_session, monkeypatch):
    goal = await _goal(db_session)
    goal_id, entity_id = goal.id, goal.entity_id
    await db_session.commit()

    async def broken(*_args, **_kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(change_log, "record_change", broken)
    with pytest.raises(RuntimeError, match="audit store down"):
        await update_goal(db_session, goal_id, entity_id, target_value=Decimal("5"))
    await db_session.rollback()
    fresh = await db_session.get(Goal, goal_id, populate_existing=True)
    assert (fresh.target_value, fresh.revision) == (Decimal("100"), 1)


_STEPS = [{"id": "trigger", "type": "trigger", "name": "Start", "config": {}, "next": ["end"]},
          {"id": "end", "type": "end", "name": "Done", "config": {}, "next": []}]


async def _owner(client):
    registered = await register_user_and_get_token(client, {
        "username": "change_origin_owner", "email": "change_origin_owner@example.test",
        "password": "ChangeOrigin2026!", "entity_name": "Change Origin",
    })
    body = registered.json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body


async def test_rest_writes_record_ui_and_mcp_sources(client, db_session):
    headers, _body = await _owner(client)
    created = await client.post("/api/v1/workflows", headers=headers, json={"name": "Flow", "steps": _STEPS})
    assert created.status_code in (200, 201), created.text
    workflow_id = created.json()["id"]
    edited = await client.put(f"/api/v1/workflows/{workflow_id}", headers=headers, json={"name": "Flow 2"})
    assert edited.status_code == 200, edited.text

    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    internal = create_access_token(
        str(me["id"]), str(me["entity_id"]), str(me.get("role") or ""), token_version=0,
        actor="mcp:pat:01PAT", authorized_party="pat:01PAT",
    )
    edited = await client.put(f"/api/v1/workflows/{workflow_id}", headers={"Authorization": f"Bearer {internal}"},
                              json={"name": "Flow 3"})
    assert edited.status_code == 200, edited.text

    rows = (await db_session.execute(select(AutomationRevision).where(
        AutomationRevision.target_id == workflow_id, AutomationRevision.operation == "update",
    ).order_by(AutomationRevision.revision))).scalars().all()
    assert [(r.source, r.actor_client, r.changed_by_kind, r.changed_by_id) for r in rows] == [
        ("ui", None, "user", me["id"]), ("mcp", "pat:01PAT", "user", me["id"])]
    # The request's origin ended with the request.
    assert current_change_origin().source == "system"


async def test_agent_tool_calls_run_under_an_agent_origin(monkeypatch):
    from packages.core.ai.runtime import tool_registry

    seen = []

    class Registry:
        async def execute(self, name, args, **kwargs):
            seen.append(current_change_origin())
            return "ok"

    async def passthrough(**kwargs):
        return kwargs["result"]

    monkeypatch.setattr(tool_registry, "runtime_ensure_tool_registry_initialized", lambda: Registry())
    monkeypatch.setattr(
        "packages.core.ai.runtime.approval_service.runtime_auto_confirm_provider_approval", passthrough,
    )
    with request_origin_scope():
        await tool_registry.runtime_execute_tool(
            "workspace_operation", {"_workflow_run_id_from_context": "run1"},
            agent_id="agent1", user_id="user1", task_id="task1", conversation_id="conv1",
        )
        assert current_change_origin().source == "system"
    origin = seen[0]
    assert (origin.source, origin.actor_kind, origin.actor_id) == ("agent", "agent", "agent1")
    assert dict(origin.context) == {"on_behalf_of_user_id": "user1", "task_id": "task1",
                                    "conversation_id": "conv1", "workflow_run_id": "run1"}
