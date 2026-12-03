"""Every configuration writer leaves one change row with the right before/after."""
from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy import select

from auth_helpers import register_user_and_get_token
from packages.core.change_origin import request_origin_scope, use_change_origin
from packages.core.models.automation_revision import AutomationRevision
from packages.core.models.base import generate_ulid
from packages.core.models.user import Entity
from packages.core.models.workspace import Workspace, WorkspaceOperationDraft


async def _rows(db, target_id, **where):
    query = select(AutomationRevision).where(AutomationRevision.target_id == target_id)
    for key, value in where.items():
        query = query.where(getattr(AutomationRevision, key) == value)
    return list((await db.execute(query.order_by(AutomationRevision.revision))).scalars())


async def _api_workspace(client, name="writers"):
    registered = await register_user_and_get_token(client, {
        "username": f"{name}_owner", "email": f"{name}_owner@example.test",
        "password": "ChangeWriters2026!", "entity_name": f"{name} team",
    })
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    created = await client.post("/api/v1/workspaces", headers=headers, json={"name": name})
    assert created.status_code == 201, created.text
    return headers, created.json()["id"], created.json()["entity_id"]


async def _entity_workspace(db):
    entity = Entity(id=generate_ulid(), name="writers", plan_id="plan_enterprise")
    workspace = Workspace(id=generate_ulid(), entity_id=entity.id, name="writers")
    db.add_all([entity, workspace])
    await db.flush()
    return entity.id, workspace.id


async def test_an_applied_draft_writes_one_row_and_remembers_who_staged_it(client, db_session):
    headers, workspace_id, _entity = await _api_workspace(client, "draft_apply")
    rules = [{"description": "Ask before posting", "rule_type": "approval_required",
              "action_patterns": ["social_post.publish"]}]
    response = await client.put(f"/api/v1/workspaces/{workspace_id}/rules", headers=headers, json={"rules": rules})
    assert response.status_code == 200, response.text

    rows = await _rows(db_session, workspace_id, target_kind="workspace_operation")
    assert len(rows) == 1
    row = rows[0]
    workspace = await db_session.get(Workspace, workspace_id)
    assert row.revision == workspace.operation_revision
    assert (row.operation, row.source, row.changed_by_kind) == ("update", "ui", "user")
    assert set(row.before) == set(row.after) and "rules" in row.after
    assert row.before["rules"] != row.after["rules"]
    assert [rule["description"] for rule in row.after["rules"]][-1] == "Ask before posting"
    draft = await db_session.get(WorkspaceOperationDraft, row.draft_id)
    assert draft.origin["source"] == "ui" and draft.origin["actor_kind"] == "user"
    assert row.summary and "rules" in row.summary


_ADD_RULE = [{"op": "rule.add", "payload": {"description": "Ask before posting", "rule_type": "approval_required",
                                            "action_patterns": ["social_post.publish"]}}]


async def test_nobody_can_pass_off_a_draft_as_the_undo_of_a_change(client, db_session):
    from packages.core.ai.runtime.workspace_operation_actions import runtime_workspace_operation_action

    headers, workspace_id, entity_id = await _api_workspace(client, "revert_spoof")
    spoofed = f"change_revert:{generate_ulid()}"
    response = await client.post(f"/api/v1/workspaces/{workspace_id}/operation/drafts", headers=headers,
                                 json={"source_event_id": spoofed, "patches": _ADD_RULE})
    assert response.status_code == 400, response.text
    assert "source_event_id" in response.json()["detail"]
    answer = json.loads(await runtime_workspace_operation_action(
        entity_id=entity_id, workspace_id=workspace_id, params={
            "action": "create_draft", "source_event_id": spoofed, "patches": _ADD_RULE,
        },
    ))
    assert "source_event_id" in answer["error"]
    drafts = (await db_session.execute(select(WorkspaceOperationDraft).where(
        WorkspaceOperationDraft.workspace_id == workspace_id))).scalars().all()
    assert drafts == []


async def test_a_draft_undoes_only_a_change_of_its_own_workspace(db_session):
    from packages.core.change_log import record_change
    from packages.core.services.workspace_operation_service import apply_operation_draft, create_operation_draft

    entity_id, workspace_id = await _entity_workspace(db_session)
    other_entity, other_workspace = await _entity_workspace(db_session)
    changes = {}
    for owner, home in ((entity_id, workspace_id), (other_entity, other_workspace)):
        changes[home] = await record_change(
            db_session, target_kind="skill", target_id=generate_ulid(), workspace_id=home, entity_id=owner,
            revision=2, operation="update", before={"system_prompt": "a"}, after={"system_prompt": "b"},
        )
    await db_session.commit()

    for number, (event, expected) in enumerate((
        (changes[workspace_id].id, changes[workspace_id].id),
        (changes[other_workspace].id, None),
        ("not-a-change-" + "x" * 60, None),
    )):
        draft = await create_operation_draft(
            db_session, workspace_id, entity_id, source_event_id=f"change_revert:{event}",
            initial_patches=[{"op": "rule.add", "payload": {
                "description": f"Never email customers {number}", "rule_type": "deny",
                "action_patterns": ["email.send"]}}],
        )
        await apply_operation_draft(db_session, draft.id, entity_id, workspace_id, user_confirmation=True)
        row = (await _rows(db_session, workspace_id, draft_id=draft.id))[-1]
        assert row.reverts_change_id == expected


async def test_an_applied_draft_lands_above_an_already_logged_workspace_revision(client, db_session):
    headers, workspace_id, entity_id = await _api_workspace(client, "draft_reused")
    workspace = await db_session.get(Workspace, workspace_id)
    taken = int(workspace.operation_revision or 0) + 1
    db_session.add(AutomationRevision(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id,
        target_kind="workspace_operation", target_id=workspace_id, revision=taken,
        changed_by_kind="system", operation="update", source="system",
    ))
    await db_session.commit()

    rules = [{"description": "Ask before posting", "rule_type": "approval_required",
              "action_patterns": ["social_post.publish"]}]
    response = await client.put(f"/api/v1/workspaces/{workspace_id}/rules", headers=headers, json={"rules": rules})
    assert response.status_code == 200, response.text

    rows = await _rows(db_session, workspace_id, target_kind="workspace_operation")
    assert [row.revision for row in rows] == [taken, taken + 1]
    await db_session.refresh(workspace)
    assert workspace.operation_revision == taken + 1 and rows[-1].draft_id


async def test_knowledge_settings_written_outside_a_draft_are_logged(client, db_session):
    headers, workspace_id, _entity = await _api_workspace(client, "knowledge_log")
    group = await client.post(f"/api/v1/workspaces/{workspace_id}/documents/groups", headers=headers,
                              json={"name": "Reference"})
    assert group.status_code == 201, group.text
    purpose = await client.put(f"/api/v1/workspaces/{workspace_id}/documents/groups/{group.json()['id']}",
                               headers=headers, json={"purpose": "Menus and prices"})
    assert purpose.status_code == 200, purpose.text
    rows = await _rows(db_session, workspace_id, target_kind="workspace_operation")
    latest = rows[-1]
    assert latest.after["knowledge_policy"]["group_purposes"][group.json()["id"]] == "Menus and prices"
    assert (latest.source, latest.changed_by_kind) == ("ui", "user")
    workspace = await db_session.get(Workspace, workspace_id)
    assert latest.revision == workspace.operation_revision

    # Removing the collection is document-group bookkeeping, not a settings change.
    removed = await client.delete(f"/api/v1/workspaces/{workspace_id}/documents/groups/{group.json()['id']}",
                                  headers=headers)
    assert removed.status_code == 204, removed.text
    assert len(await _rows(db_session, workspace_id, target_kind="workspace_operation")) == len(rows)


async def test_listing_documents_fills_in_the_default_collection_without_a_change_row(client, db_session):
    headers, workspace_id, _entity = await _api_workspace(client, "knowledge_read")
    workspace = await db_session.get(Workspace, workspace_id)
    workspace.operating_model = {**(workspace.operating_model or {}), "knowledge": {}}
    await db_session.commit()
    logged = len(await _rows(db_session, workspace_id, target_kind="workspace_operation"))

    listed = await client.get(f"/api/v1/workspaces/{workspace_id}/documents", headers=headers)
    assert listed.status_code == 200, listed.text

    await db_session.refresh(workspace)
    assert workspace.operating_model["knowledge"]["default_group_ids"]
    assert len(await _rows(db_session, workspace_id, target_kind="workspace_operation")) == logged


async def test_repair_logs_only_when_the_revision_moves(db_session):
    from packages.core.services.workspace_operation_service import repair_workspace_operation_runtime

    entity_id, workspace_id = await _entity_workspace(db_session)
    workspace = await db_session.get(Workspace, workspace_id)
    workspace.operating_model = {"rules": [{"description": "Never email customers", "rule_type": "deny",
                                            "action_patterns": ["email.send"]}]}
    await db_session.flush()
    await repair_workspace_operation_runtime(db_session, workspace_id, entity_id)
    first = await _rows(db_session, workspace_id, target_kind="workspace_operation")
    await repair_workspace_operation_runtime(db_session, workspace_id, entity_id)
    second = await _rows(db_session, workspace_id, target_kind="workspace_operation")
    assert len(first) == 1 and len(second) == 1
    assert first[0].source == "system" and "rules" in first[0].after
    assert first[0].revision == workspace.operation_revision


async def test_restoring_a_workspace_whose_agent_was_deleted_logs_the_unmapping(db_session):
    from datetime import datetime, timezone

    from packages.core.models.workspace import Agent, AgentSubscription
    from packages.core.services.entity_service import _unmap_deleted_agents

    entity_id, workspace_id = await _entity_workspace(db_session)
    agent = Agent(id=generate_ulid(), entity_id=entity_id, name="Gone", deleted_at=datetime.now(timezone.utc))
    subscription = AgentSubscription(id=generate_ulid(), entity_id=entity_id, agent_id=agent.id,
                                     workspace_id=workspace_id, service_key="front_desk", status="active")
    workspace = await db_session.get(Workspace, workspace_id)
    workspace.operating_model = {"agent_mappings": [{"agent_id": agent.id, "service_key": "front_desk"}]}
    workspace.operation_revision = 4
    db_session.add_all([agent, subscription])
    await db_session.flush()

    unmapped = await _unmap_deleted_agents(db_session, workspace)

    assert [item["agent_id"] for item in unmapped] == [agent.id]
    rows = await _rows(db_session, workspace_id, target_kind="workspace_operation")
    assert len(rows) == 1 and rows[0].revision == workspace.operation_revision == 5
    assert (rows[0].source, rows[0].changed_by_kind, rows[0].causation_id) == ("system", "system", agent.id)
    assert rows[0].before["agent_mappings"][0]["agent_id"] == agent.id and rows[0].after["agent_mappings"] == []


_STEPS = [{"id": "trigger", "type": "trigger", "name": "Start", "config": {}, "next": ["end"]},
          {"id": "end", "type": "end", "name": "Done", "config": {}, "next": []}]


async def test_flow_and_binding_writers(db_session):
    from packages.core.services import workflow_service as svc

    entity_id, workspace_id = await _entity_workspace(db_session)
    wf = await svc.create_workflow(db_session, entity_id, "Intake", _STEPS, workspace_id=workspace_id)
    await svc.update_workflow(db_session, wf.id, entity_id, name="Intake v2", description="cosmetic")
    binding = await svc.create_workflow_binding(db_session, entity_id, wf.id, workspace_id=workspace_id)
    await svc.update_binding(db_session, binding.id, entity_id, name="Front desk")
    assert binding.revision == 2
    assert await svc.delete_binding(db_session, binding.id, entity_id)
    assert await svc.delete_workflow(db_session, wf.id, entity_id)

    flow_rows = await _rows(db_session, wf.id)
    assert [(r.operation, r.revision) for r in flow_rows] == [("create", 1), ("update", 2), ("delete", 3)]
    assert flow_rows[0].after["name"] == "Intake" and flow_rows[0].before is None
    assert (flow_rows[1].before, flow_rows[1].after) == ({"name": "Intake"}, {"name": "Intake v2"})
    assert flow_rows[2].before["name"] == "Intake v2" and flow_rows[2].after is None
    binding_rows = await _rows(db_session, binding.id)
    assert [r.operation for r in binding_rows] == ["create", "update", "delete"]
    assert binding_rows[1].before == {"name": None} and binding_rows[1].after == {"name": "Front desk"}
    assert all(r.workspace_id == workspace_id for r in flow_rows + binding_rows)


async def test_a_webhook_binding_never_logs_its_token(db_session):
    from packages.core.services import workflow_service as svc

    entity_id, workspace_id = await _entity_workspace(db_session)
    wf = await svc.create_workflow(db_session, entity_id, "Inbound", _STEPS, workspace_id=workspace_id)
    binding = await svc.create_workflow_binding(db_session, entity_id, wf.id, workspace_id=workspace_id,
                                                trigger_type="webhook", trigger_config={"source": "form"})
    await svc.update_binding(db_session, binding.id, entity_id, trigger_config={"source": "site"})
    token, replacement = binding.trigger_config["webhook_token"], "xY9_" * 12
    assert token
    # Replacing it says that the inbound URL changed; sending it back changes nothing.
    for _ in range(2):
        await svc.update_binding(db_session, binding.id, entity_id,
                                 trigger_config={"source": "site", "webhook_token": replacement})
    assert await svc.delete_binding(db_session, binding.id, entity_id)

    rows = await _rows(db_session, binding.id)
    assert [r.operation for r in rows] == ["create", "update", "update", "delete"]
    assert rows[1].after == {"trigger_config": {"source": "site"}}
    assert (rows[2].before, rows[2].after) == ({"webhook_token": None}, {"webhook_token": "updated"})
    for secret in (token, replacement):
        assert secret not in str([(r.before, r.after, r.patch) for r in rows])


async def test_skill_writers_never_keep_credentials(db_session, monkeypatch):
    from packages.core.models.workspace import Agent
    from packages.core.services import skill_service

    monkeypatch.setattr(skill_service, "_save_skill_files_to_minio", lambda *_args, **_kwargs: None)
    entity_id, workspace_id = await _entity_workspace(db_session)
    skill = await skill_service.create_skill(
        db_session, entity_id, "Pricing", "Quote prices.", workspace_id=workspace_id,
        config={"env_var_values": {"API_KEY": "sk-live-1"}, "credentials_configured": True, "mode": "a"},
    )
    await skill_service.update_skill(db_session, skill.id, entity_id, system_prompt="Quote prices in EUR.",
                                     config={**skill.config, "mode": "b"})
    agent = Agent(id=generate_ulid(), entity_id=entity_id, name="Sales", workspace_id=workspace_id)
    db_session.add(agent)
    await db_session.flush()
    await skill_service.bind_skill_to_agent(db_session, agent.id, skill.id, entity_id)
    # Binding an already-active skill again changes nothing the agent can do.
    await skill_service.bind_skill_to_agent(db_session, agent.id, skill.id, entity_id)
    await skill_service.unbind_skill_from_agent(db_session, agent.id, skill.id)
    assert await skill_service.delete_skill(db_session, skill.id, entity_id)

    skill_rows = await _rows(db_session, skill.id)
    assert [r.operation for r in skill_rows] == ["create", "update", "delete"]
    assert skill_rows[1].before == {"system_prompt": "Quote prices.", "config": {"mode": "a"}}
    assert "sk-live-1" not in str([(r.before, r.after, r.patch) for r in skill_rows])
    assert "credentials_configured" not in str([(r.before, r.after) for r in skill_rows])
    agent_rows = await _rows(db_session, agent.id)
    assert [r.after for r in agent_rows] == [{"skills": {"bound": [skill.id]}}, {"skills": {"unbound": [skill.id]}}]
    assert agent.revision == 3


async def test_saving_skill_credentials_logs_that_they_changed_never_their_values(client, db_session, monkeypatch):
    from packages.core.models.skill import Skill
    from packages.core.services import skill_file_storage

    headers, _workspace_id, _entity = await _api_workspace(client, "skill_credentials")
    created = await client.post("/api/v1/skills", headers=headers, json={
        "name": "Credentialed", "system_prompt": "Use the configured API.",
        "config": {"env_vars": [{"name": "API_KEY", "required": True}]},
    })
    assert created.status_code == 201, created.text
    skill_id = created.json()["id"]
    stored: dict = {}

    def save(_entity_id, _skill_id, values, **_kwargs):
        stored.update(values)
        return True

    monkeypatch.setattr(skill_file_storage, "load_skill_credentials", lambda *_a, **_k: dict(stored))
    monkeypatch.setattr(skill_file_storage, "save_skill_credentials", save)

    url = f"/api/v1/skills/{skill_id}/credentials"
    saved = await client.put(url, headers=headers, json={"values": {"API_KEY": "sk-secret-credential-42"}})
    assert saved.status_code == 200, saved.text
    # Nothing submitted and nothing changed: no new row.
    kept = await client.put(url, headers=headers, json={"values": {}})
    assert kept.status_code == 200, kept.text

    rows = [r for r in await _rows(db_session, skill_id) if r.operation == "update"]
    assert len(rows) == 1
    assert (rows[0].before, rows[0].after) == ({"credentials": None}, {"credentials": "updated"})
    skill = await db_session.get(Skill, skill_id)
    await db_session.refresh(skill)
    assert rows[0].revision == skill.revision
    every_row = await _rows(db_session, skill_id)
    assert "sk-secret-credential-42" not in str([(r.before, r.after, r.patch, r.context) for r in every_row])
    assert "credentials_configured" not in str([(r.before, r.after, r.patch) for r in every_row])


async def test_a_direct_governance_edit_is_logged(client, db_session, monkeypatch):
    from apps.api.routers import governance

    headers, workspace_id, _entity = await _api_workspace(client, "governance_log")
    current = governance.get_policy

    async def stale(*args, **kwargs):
        # A cache a moment behind: the row must still say what was replaced.
        return replace(await current(*args, **kwargs), max_risk_level="low")

    monkeypatch.setattr(governance, "get_policy", stale)
    response = await client.put(f"/api/v1/workspaces/{workspace_id}/governance", headers=headers,
                                json={"policy": {"max_risk_level": "medium"}, "change_summary": "Lower ceiling"})
    assert response.status_code == 200, response.text
    rows = await _rows(db_session, workspace_id, target_kind="governance_policy")
    assert [(row.before, row.after) for row in rows] == [({"max_risk_level": "high"}, {"max_risk_level": "medium"})]
    assert rows[0].revision == response.json()["revision"] and rows[0].summary == "Lower ceiling"


async def test_scheduled_job_writers(db_session):
    from packages.core.services import scheduler_service as svc

    entity_id, workspace_id = await _entity_workspace(db_session)
    job = await svc.create_scheduled_job(
        db_session, entity_id, f"log:{generate_ulid()}", "Morning brief",
        schedule_kind="cron", cron_expr="0 8 * * *", execution_type="agent",
        payload_message="Write the brief", workspace_id=workspace_id,
        require_workspace=False, publish_realtime=False,
    )
    job_id = job.id
    await svc.update_scheduled_job(db_session, job_id, entity_id, cron_expr="0 9 * * *")
    assert await svc.delete_scheduled_job(db_session, job_id, entity_id)
    rows = await _rows(db_session, job_id)
    assert [r.operation for r in rows] == ["create", "update", "delete"]
    assert rows[0].before is None and rows[0].after["cron_expr"] == "0 8 * * *"
    assert (rows[1].before, rows[1].after) == ({"cron_expr": "0 8 * * *"}, {"cron_expr": "0 9 * * *"})
    assert rows[2].before["cron_expr"] == "0 9 * * *" and rows[2].after is None
    assert all(r.workspace_id == workspace_id for r in rows)


async def test_goal_writers(db_session):
    from packages.core.goals.service import create_goal, delete_goal, update_goal

    entity_id, workspace_id = await _entity_workspace(db_session)
    goal = await create_goal(db_session, entity_id=entity_id, title="Weekly guests", metric_key="guests",
                             target_value=10, workspace_id=workspace_id, install_schedule=False)
    await update_goal(db_session, goal.id, entity_id, target_value=Decimal("15"))
    assert await delete_goal(db_session, goal.id, entity_id)
    rows = await _rows(db_session, goal.id)
    assert [r.operation for r in rows] == ["create", "update", "delete"]
    assert rows[0].before is None and rows[0].after["title"] == "Weekly guests"
    # The stored target reads back at the column's scale; the new one is the value given.
    assert (rows[1].before, rows[1].after) == ({"target_value": "10.0000"}, {"target_value": "15"})
    assert (rows[2].before, rows[2].after) == ({"status": "active"}, {"status": "abandoned"})


async def test_goals_changed_behind_the_goal_editor_are_logged(db_session):
    from packages.core.blueprints.promote import _retire_simulation_measurement_sources
    from packages.core.models.goal import Goal
    from packages.core.services.workspace_operation_service import _sync_goals_from_operation_state

    _entity_id, workspace_id = await _entity_workspace(db_session)
    workspace = await db_session.get(Workspace, workspace_id)
    spec = {"title": "Weekly guests", "metric_key": "guests", "target_value": 10, "measurement_cadence": "daily",
            "measurement_source": {"provider": "sandbox_stats", "params": {}}}
    # A draft adds a goal, going live drops its practice source, and a later draft leaves it out.
    await _sync_goals_from_operation_state(db_session, workspace, [spec], deactivate_missing=False)
    goal = (await db_session.execute(select(Goal).where(Goal.workspace_id == workspace_id))).scalar_one()
    assert await _retire_simulation_measurement_sources(db_session, workspace_id) == 1
    await _sync_goals_from_operation_state(
        db_session, workspace, [{"title": "Other", "metric_key": "other", "target_value": 1, "status": "paused"}],
        deactivate_missing=True)
    rows = await _rows(db_session, goal.id)
    assert [r.operation for r in rows] == ["create", "update", "update"]
    assert rows[1].before["measurement_source"]["provider"] == "sandbox_stats"
    assert rows[1].after["measurement_source"]["provider"] == "manual"
    assert (rows[2].before, rows[2].after) == ({"status": "active"}, {"status": "paused"})
    other = (await db_session.execute(select(Goal).where(
        Goal.workspace_id == workspace_id, Goal.metric_key == "other"))).scalar_one()
    assert other.status == "paused" and (await _rows(db_session, other.id))[-1].after == {"status": "paused"}


async def test_a_retired_built_in_skill_is_logged_once(db_session):
    from packages.core.models.skill import Skill
    from packages.core.services import builtin_skill_loader as loader

    skill = Skill(id=generate_ulid(), entity_id=None, name="Retired", slug=sorted(loader._RETIRED_BUILTIN_SKILL_SLUGS)[0],
                  system_prompt="Old.", is_public=True, status="active")
    db_session.add(skill)
    await db_session.flush()
    for _ in range(2):
        await loader._retire_removed_builtin_skills(db_session)
    rows = await _rows(db_session, skill.id)
    assert [(r.before, r.after) for r in rows] == [({"status": "active"}, {"status": "inactive"})]


async def test_agent_writers(db_session, monkeypatch):
    from packages.core.models.workspace import Agent
    from packages.core.services import agent_service

    async def model_ok(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent_service, "require_agent_model_available", model_ok)
    entity_id, workspace_id = await _entity_workspace(db_session)
    agent = Agent(id=generate_ulid(), entity_id=entity_id, name="Host", workspace_id=workspace_id,
                  system_prompt="Greet guests.")
    db_session.add(agent)
    await db_session.flush()
    await agent_service.update_agent(db_session, agent.id, entity_id, system_prompt="Greet guests warmly.")
    await agent_service.update_agent(db_session, agent.id, entity_id, config={"model": "ignored", "tone": "warm"})
    assert await agent_service.delete_agent(db_session, agent.id, entity_id)
    rows = await _rows(db_session, agent.id)
    assert [r.operation for r in rows] == ["update", "update", "delete"]
    assert rows[0].before == {"system_prompt": "Greet guests."}
    # The config as it is stored, not as it was sent.
    assert rows[1].after == {"config": agent.config}
    assert rows[2].before == {"deleted_at": None} and rows[2].after["deleted_at"]
    assert agent.revision == rows[-1].revision


async def test_agent_connected_app_actions_move_its_revision(db_session):
    from packages.core.models.mcp import MCPServer
    from packages.core.models.workspace import Agent
    from packages.core.services import agent_service

    entity_id, workspace_id = await _entity_workspace(db_session)
    agent = Agent(id=generate_ulid(), entity_id=entity_id, name="Ops", workspace_id=workspace_id)
    server = MCPServer(id=generate_ulid(), server_key=f"crm_{generate_ulid().lower()}", name="CRM",
                       transport="http", endpoint="https://example.invalid/mcp", auth_type="none",
                       status="active")
    db_session.add_all([agent, server])
    await db_session.flush()
    find, note = (agent_service.AgentMCPActionToolRef(server_key=server.server_key, action=action)
                  for action in ("find_contact", "add_note"))
    find_id, note_id = (agent_service.AgentMCPActionToolIdFactory.create(server.server_key, ref.action)
                        for ref in (find, note))
    update = partial(agent_service.update_agent_mcp_action_refs, db_session, agent_id=agent.id,
                     available_actions_by_server={})
    assert await update(bind=True, refs=[find]) == 1
    # Already allowed: nothing changes, nothing is logged.
    assert await update(bind=True, refs=[find]) == 0
    # Only what was really added or taken away is named.
    assert await update(bind=True, refs=[find, note]) == 1
    assert await update(bind=False, refs=[find]) == 1
    assert await update(bind=False, refs=[find, note]) == 1
    rows = await _rows(db_session, agent.id)
    assert [(r.before, r.after) for r in rows] == [
        ({"mcp_actions": {was: [item]}}, {"mcp_actions": {now: [item]}}) for was, now, item in (
            ("unbound", "bound", find_id), ("unbound", "bound", note_id),
            ("bound", "unbound", find_id), ("bound", "unbound", note_id),
        )
    ]
    assert agent.revision == rows[-1].revision


async def test_giving_an_agent_tools_and_app_actions_is_one_change(db_session):
    from packages.core.models.mcp import AgentMCPBinding, MCPServer
    from packages.core.models.workspace import Agent, ToolDefinition
    from packages.core.services import agent_service
    from packages.core.services.agent_access_log import one_agent_access_change

    entity_id, workspace_id = await _entity_workspace(db_session)
    key = f"crm{generate_ulid().lower()}"
    agent = Agent(id=generate_ulid(), entity_id=entity_id, name="Ops", workspace_id=workspace_id)
    server = MCPServer(id=generate_ulid(), server_key=key, name="CRM", transport="http",
                       endpoint="https://example.invalid/mcp", auth_type="none", status="active")
    plain, mirrored = (ToolDefinition(id=generate_ulid(), name=name, status="active")
                       for name in (f"plain_{key}", f"mcp__{key}__find_contact"))
    db_session.add_all([agent, server, plain, mirrored])
    await db_session.flush()
    find_id, note_id = (agent_service.AgentMCPActionToolIdFactory.create(key, action)
                        for action in ("find_contact", "add_note"))

    # One save: a tool, an app action picked as a tool, and an app action by its id.
    async with one_agent_access_change(db_session, agent.id):
        await agent_service.bind_tools(db_session, agent.id, [plain.id, mirrored.id])
        await agent_service.update_agent_mcp_action_refs(
            db_session, agent_id=agent.id, bind=True, available_actions_by_server={},
            refs=[agent_service.AgentMCPActionToolRef(server_key=key, action="add_note")],
        )
    # Already bound: no row.
    await agent_service.bind_tools(db_session, agent.id, [plain.id])
    await agent_service.unbind_tools(db_session, agent.id, [plain.id])

    rows = await _rows(db_session, agent.id)
    assert [(r.before, r.after) for r in rows] == [
        ({"tools": {"unbound": [plain.id]}, "mcp_actions": {"unbound": sorted([find_id, note_id])}},
         {"tools": {"bound": [plain.id]}, "mcp_actions": {"bound": sorted([find_id, note_id])}}),
        ({"tools": {"bound": [plain.id]}}, {"tools": {"unbound": [plain.id]}}),
    ]
    assert rows[0].summary == "Gave the agent tools and connected app actions"
    assert agent.revision == rows[-1].revision
    binding = (await db_session.execute(select(AgentMCPBinding).where(
        AgentMCPBinding.agent_id == agent.id))).scalar_one()
    assert "find_contact" in binding.allowed_tools


async def test_provisioning_an_existing_agent_again_logs_the_access_it_gains(db_session):
    from packages.core.models.skill import Skill
    from packages.core.models.workspace import ToolDefinition
    from packages.core.services.agent_provisioning_service import CustomAgentSpec, provision_custom_agent

    entity_id, _workspace_id = await _entity_workspace(db_session)
    tool = ToolDefinition(id=generate_ulid(), name=f"tool_{generate_ulid().lower()}", status="active")
    skill = Skill(id=generate_ulid(), entity_id=entity_id, name="Quote", slug="quote", system_prompt="Quote.",
                  status="active")
    db_session.add_all([tool, skill])
    await db_session.flush()
    spec = CustomAgentSpec(agent_name="Researcher", system_prompt="Research.", agent_slug="researcher",
                           tool_bindings=[tool.name])
    first = await provision_custom_agent(db_session, entity_id=entity_id, spec=spec)
    again = replace(spec, skill_bindings=[skill.id])
    for _ in range(2):
        assert (await provision_custom_agent(db_session, entity_id=entity_id, spec=again)).agent_id == first.agent_id
    rows = await _rows(db_session, first.agent_id)
    assert [(r.operation, r.after.get("skills")) for r in rows] == [("create", None), ("update", {"bound": [skill.id]})]


async def test_initiative_status_changes_keep_their_before(db_session):
    from packages.core.models.agent_initiative import AgentInitiative
    from packages.core.models.workspace import Agent, AgentSubscription
    from packages.core.services.agent_initiative_decision import _NEEDS_SETUP_REASONS, _mark_needs_setup

    entity_id, workspace_id = await _entity_workspace(db_session)
    agent = Agent(id=generate_ulid(), entity_id=entity_id, name="Watcher", workspace_id=workspace_id)
    subscription = AgentSubscription(id=generate_ulid(), entity_id=entity_id, agent_id=agent.id,
                                     workspace_id=workspace_id, service_key="watch", status="active")
    db_session.add_all([agent, subscription])
    await db_session.flush()
    initiative = AgentInitiative(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id,
        agent_subscription_id=subscription.id, owner_user_id=generate_ulid(), name="Check",
        instruction="Check the Workspace status.", trigger_kind="interval", trigger_source="schedule",
        trigger_config={"kind": "interval", "every_seconds": 3600, "timezone": "UTC"},
        condition_config={}, decision_policy={}, delivery_policy={}, interruption_policy={}, status="active",
    )
    db_session.add(initiative)
    await db_session.flush()
    await _mark_needs_setup(db_session, initiative, reason_code=sorted(_NEEDS_SETUP_REASONS)[0], causation_id="run1")
    rows = await _rows(db_session, initiative.id)
    assert (rows[0].before, rows[0].after["status"], rows[0].source) == (
        {"status": "active", "reason_code": None}, "needs_setup", "system",
    )


async def test_strategist_changes_are_the_agents(db_session):
    from packages.core.proposals import change_executor
    from packages.core.services import workflow_service as svc

    entity_id, workspace_id = await _entity_workspace(db_session)
    wf = await svc.create_workflow(db_session, entity_id, "Digest", _STEPS, workspace_id=workspace_id)
    binding = await svc.create_workflow_binding(db_session, entity_id, wf.id, workspace_id=workspace_id)
    item = type("Item", (), {"id": "pi_1", "entity_id": entity_id, "workspace_id": workspace_id})()
    with use_change_origin(source="ui", actor_kind="user", actor_id="u1"):
        # Pausing what is already paused changes nothing.
        for _ in range(2):
            await change_executor._apply_automation_or_workflow(
                db_session, item, target_kind="workflow_binding", target_id=binding.id,
                operation="pause", patch={}, expected_revision=None,
            )
        assert binding.revision == 2
        created = await change_executor._apply_automation_or_workflow(
            db_session, item, target_kind="workflow_binding", target_id=None,
            operation="create", patch={"workflow_id": wf.id, "name": "Weekly"}, expected_revision=None,
        )
        await change_executor._apply_automation_or_workflow(
            db_session, item, target_kind="workflow_binding", target_id=created["target_id"],
            operation="delete", patch={}, expected_revision=None,
        )
    row = (await _rows(db_session, binding.id, operation="update"))[-1]
    assert (row.source, row.changed_by_kind, row.causation_id) == ("agent", "agent", "pi_1")
    assert row.before == {"enabled": True} and row.after == {"enabled": False}
    added = await _rows(db_session, created["target_id"])
    assert [(r.operation, r.source, r.causation_id) for r in added] == [
        ("create", "agent", "pi_1"), ("delete", "agent", "pi_1"),
    ]
    assert added[0].after["name"] == "Weekly" and added[1].before["name"] == "Weekly"
    assert added[1].after is None


async def test_strategist_changes_name_the_person_who_approved_them(db_session):
    from packages.core.proposals import change_executor

    entity_id, workspace_id = await _entity_workspace(db_session)
    item = type("Item", (), {"id": "pi_goal", "entity_id": entity_id, "workspace_id": workspace_id})()
    created = await change_executor._apply_goal_change(
        db_session, item, operation="create", target_id=None, expected_revision=None,
        patch={"title": "Weekly guests", "metric_key": "guests", "target_value": 10}, approved_by="u_owner",
    )
    await change_executor._apply_goal_change(
        db_session, item, operation="update", target_id=created["target_id"], expected_revision=None,
        patch={"target_value": 15}, approved_by="u_owner",
    )
    rows = await _rows(db_session, created["target_id"])
    assert [(r.operation, r.source, r.changed_by_kind, r.causation_id) for r in rows] == [
        ("create", "agent", "agent", "pi_goal"), ("update", "agent", "agent", "pi_goal"),
    ]
    assert all(r.context == {"on_behalf_of_user_id": "u_owner"} for r in rows)


async def test_a_new_agent_and_its_initiative_are_logged_and_so_is_deleting_the_initiative(client, db_session):
    from packages.core.models.task import Conversation

    headers, _workspace_id, entity_id = await _api_workspace(client, "initiative_log")
    agent = await client.post("/api/v1/agents", headers=headers,
                              json={"name": "News Scout", "system_prompt": "Track material news."})
    assert agent.status_code == 201, agent.text
    agent_id = agent.json()["id"]
    subscription = await client.post("/api/v1/agents/subscriptions", headers=headers, json={"agent_id": agent_id})
    assert subscription.status_code == 201, subscription.text
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    conversation = Conversation(entity_id=entity_id, user_id=me["id"], agent_id=agent_id, title="News",
                                channel="web", scope="channel", status="active")
    db_session.add(conversation)
    await db_session.commit()
    created = await client.post(
        f"/api/v1/agent-subscriptions/{subscription.json()['id']}/initiatives", headers=headers,
        json={
            "name": "Daily news", "instruction": "Look for material AI news.",
            "trigger": {"kind": "interval", "every_seconds": 3600, "timezone": "UTC"},
            "condition": {"semantic_condition": "Only material news."},
            "decision_policy": {"mode": "on_condition"},
            "delivery_policy": {"surface": {"kind": "conversation", "conversation_id": conversation.id}},
            "interruption_policy": {},
        },
    )
    assert created.status_code == 201, created.text
    initiative_id = created.json()["id"]
    deleted = await client.request("DELETE", f"/api/v1/agent-initiatives/{initiative_id}", headers=headers,
                                   json={"expected_revision": created.json()["revision"]})
    assert deleted.status_code == 204, deleted.text

    agent_rows = await _rows(db_session, agent_id)
    assert [(r.operation, r.source, r.changed_by_id) for r in agent_rows] == [("create", "ui", me["id"])]
    assert agent_rows[0].before is None and agent_rows[0].after["system_prompt"] == "Track material news."
    rows = await _rows(db_session, initiative_id)
    assert [(r.operation, r.source) for r in rows] == [("create", "ui"), ("delete", "ui")]
    assert rows[0].before is None and rows[0].after["name"] == "Daily news"
    assert (rows[1].before, rows[1].after) == ({"status": "active"}, {"status": "deleted"})
    # Its clock is the initiative's own, not another thing someone created.
    clock_created = (await db_session.execute(select(AutomationRevision).where(
        AutomationRevision.entity_id == entity_id, AutomationRevision.target_kind == "scheduled_job",
        AutomationRevision.operation == "create"))).scalars().all()
    assert clock_created == []


async def test_everything_created_outside_the_editors_is_logged(db_session, monkeypatch):
    from packages.core.models.skill import Skill
    from packages.core.models.task_template import TaskTemplate
    from packages.core.models.user import User
    from packages.core.models.workspace import Agent
    from packages.core.services.agent_provisioning_service import CustomAgentSpec, provision_custom_agent
    from packages.core.services.marketplace_agent_service import ensure_marketplace_agent_installed
    from packages.core.services.marketplace_skill_service import ensure_marketplace_skill_installed
    from packages.core.services import workflow_template_service
    from packages.core.services.site_connections import customer_service_subscription, ensure_form_flow
    from packages.core.services.template_service import setup_recurring_task

    entity_id, workspace_id = await _entity_workspace(db_session)
    provisioned = await provision_custom_agent(db_session, entity_id=entity_id, spec=CustomAgentSpec(
        agent_name="Researcher", system_prompt="Research carefully."))
    template = Agent(id=generate_ulid(), entity_id=None, name="Operator", slug=f"op-{generate_ulid().lower()}",
                     system_prompt="Operate carefully.", config={}, is_template=True, is_public=True,
                     source="marketplace", status="active", version="1.0")
    skill_template = Skill(id=generate_ulid(), entity_id=None, name="Summarise",
                           slug=f"sum-{generate_ulid().lower()}", system_prompt="Summarise.", tools=[],
                           is_public=True, status="active")
    db_session.add_all([template, skill_template])
    await db_session.flush()
    installed = await ensure_marketplace_agent_installed(db_session, entity_id=entity_id, agent_id=template.id)
    skill = await ensure_marketplace_skill_installed(db_session, entity_id=entity_id, skill_id=skill_template.id)
    user = User(id=generate_ulid(), entity_id=entity_id, email=f"{generate_ulid()}@example.test",
                password_hash="x", role="owner")
    db_session.add(user)
    await db_session.flush()
    workspace = await db_session.get(Workspace, workspace_id)
    site_agent_id = (await customer_service_subscription(db_session, user=user, workspace=workspace)).agent_id
    binding = await ensure_form_flow(db_session, user=user, workspace=workspace, action="lead")

    task_template = TaskTemplate(id=generate_ulid(), entity_id=entity_id, name="Weekly report",
                                 title_template="Weekly report")
    db_session.add(task_template)
    await db_session.flush()
    job = await setup_recurring_task(db_session, entity_id, task_template.id, "0 9 * * 1")
    spec = workflow_template_service.FlowTemplateSpec(
        id="flow_template:digest", key="digest", name="Digest", description="", icon="flow", version="1.0.0",
        trigger_type="manual", category="Content", tags=(), requirements=(), source_blueprint_id=None,
        values={"steps": _STEPS, "description": "Weekly digest"}, visible=True,
    )
    monkeypatch.setattr(workflow_template_service, "_template_specs", lambda: {spec.id: spec})
    flow = await workflow_template_service.install_flow_template(
        db_session, template_id=spec.id, entity_id=entity_id, installed_by="u1",
    )

    for target_id in (provisioned.agent_id, installed.id, skill.id, site_agent_id, binding.workflow_id, binding.id,
                      job.id, flow["workflow"]["id"]):
        rows = await _rows(db_session, target_id)
        assert [(r.operation, r.before is None) for r in rows] == [("create", True)], target_id
    assert (await _rows(db_session, installed.id))[0].after["system_prompt"] == "Operate carefully."
    assert (await _rows(db_session, binding.id))[0].workspace_id == workspace_id


async def test_deleting_a_workspaces_automations_logs_each_removed_row(db_session):
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.services import scheduler_service
    from packages.core.services import workflow_service

    entity_id, workspace_id = await _entity_workspace(db_session)
    job = await scheduler_service.create_scheduled_job(
        db_session, entity_id, f"log:{generate_ulid()}", "Morning brief",
        schedule_kind="cron", cron_expr="0 8 * * *", execution_type="agent",
        payload_message="Write the brief", workspace_id=workspace_id,
        require_workspace=False, publish_realtime=False,
    )
    wf = await workflow_service.create_workflow(db_session, entity_id, "Inbound", _STEPS, workspace_id=workspace_id)
    binding = await workflow_service.create_workflow_binding(
        db_session, entity_id, wf.id, workspace_id=workspace_id, trigger_type="webhook",
    )
    manual = await workflow_service.create_workflow_binding(db_session, entity_id, wf.id, workspace_id=workspace_id)
    # Clocks Manor derives from the Workspace's own settings come back on their own.
    clocks = [ScheduledJob(id=generate_ulid(), job_id=job_id, entity_id=entity_id, workspace_id=workspace_id,
                           name="Clock", job_type="cron", execution_type=execution_type, execution_target={})
              for job_id, execution_type in ((f"sr:{workspace_id}", "strategist"), (f"br:{workspace_id}", "briefing"),
                                             (f"wsstat:{generate_ulid()}", "workspace_stat_collection"),
                                             (f"stat-review:{workspace_id}", "workflow"))]
    db_session.add_all(clocks)
    await db_session.flush()
    removed = await scheduler_service.delete_workspace_automations(db_session, workspace_id, entity_id)
    assert removed == {"scheduled_jobs": 5, "workflow_bindings": 1}
    for clock in clocks:
        assert await _rows(db_session, clock.id) == [], clock.job_id

    for target_id, key, value in ((job.id, "cron_expr", "0 8 * * *"), (binding.id, "trigger_type", "webhook")):
        rows = await _rows(db_session, target_id)
        assert [r.operation for r in rows] == ["create", "delete"]
        assert rows[1].after is None and rows[1].before[key] == value
        assert (rows[1].causation_id, rows[1].workspace_id) == (workspace_id, workspace_id)
    assert [r.operation for r in await _rows(db_session, manual.id)] == ["create"]


_CONFIGS = Path(__file__).resolve().parents[1] / "packages/core/blueprints/configs"


@pytest.mark.parametrize("config", ["practical/practical-meeting-notes-v1.json",
                                    "creative/creative-podcast-v1.json"])
async def test_an_install_marks_its_rows_and_leaves_a_release_fence(db_session, config):
    from packages.core.blueprints.installer import InstallMode, install_blueprint
    from packages.core.governance.approval_policy_service import account_defaults

    entity = Entity(id=generate_ulid(), name="install log", plan_id="plan_enterprise",
                    settings={"approval_defaults": account_defaults()})
    db_session.add(entity)
    await db_session.flush()
    payload = json.loads((_CONFIGS / config).read_text())
    # A Flow that calls another one is written in two passes, and starts switched off.
    first = payload["recipe"]["workflows"][0]
    payload["recipe"]["workflows"].insert(0, {
        "slug": "calls-another-flow", "name": "Calls another flow", "trigger_type": "manual", "enabled": False,
        "steps": [
            {"id": "start", "type": "trigger", "name": "Start", "config": {}, "next": ["call"]},
            {"id": "call", "type": "subworkflow", "name": "Call", "next": [],
             "config": {"source_workflow_key": first["slug"]}},
        ],
    })
    service_key = payload["recipe"]["subscriptions"][0]["service_key"]
    payload["recipe"]["scheduled_jobs"] = [{
        "job_id": "weekly", "name": "Weekly check", "schedule_kind": "cron", "cron_expr": "0 9 * * 1",
        "execution_type": "agent", "execution_target": {"service_key": service_key},
        "payload_message": "Check the week",
    }]
    with request_origin_scope():
        installed = await install_blueprint(db_session, entity_id=entity.id, payload=payload,
                                            mode=InstallMode.SIMULATE, blueprint_slug=payload["manifest"]["slug"])
    rows = list((await db_session.execute(select(AutomationRevision).where(
        AutomationRevision.workspace_id == installed.workspace_id))).scalars())
    assert rows and {r.source for r in rows} == {"install"}
    assert len({(r.context or {}).get("install_id") for r in rows}) == 1
    workspace = await db_session.get(Workspace, installed.workspace_id)
    fence = workspace.settings["_blueprint"]["release_fence"]
    assert fence["operation_revision"] == workspace.operation_revision
    assert any(key.startswith("workflow_definition:") for key in fence["components"])
    # Readers never see it, and sending back what they read keeps it.
    from packages.core.blueprints.registry import settings_without_package_alias
    from packages.core.services.entity_service import _generic_workspace_settings_update

    read = settings_without_package_alias(workspace.settings)
    assert "release_fence" not in read["_blueprint"] and read["_blueprint"]
    assert _generic_workspace_settings_update(workspace.settings, read) == workspace.settings
    # Every revisioned row the install made starts with a create row, and its
    # logged changes add up to what was installed.
    from packages.core.blueprints.release_fence import fence_matches
    from packages.core.change_log import sanitize_side
    from packages.core.models.goal import Goal
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.skill import Skill
    from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition
    from packages.core.models.workspace import Agent
    from packages.core.revisions import content_snapshot, target_kind_for

    seen = set()
    for model in (WorkflowDefinition, WorkflowBinding, Skill, Agent, ScheduledJob, Goal):
        for row in (await db_session.execute(select(model).where(model.workspace_id == workspace.id))).scalars():
            kind = target_kind_for(row)
            logged = await _rows(db_session, row.id, target_kind=kind)
            assert logged and logged[0].operation == "create", (kind, row.id)
            state = {}
            for change in logged:
                state.update(change.after)
            assert state == sanitize_side(kind, content_snapshot(row)), (kind, row.id)
            assert logged[-1].revision == row.revision
            seen.add(kind)
    assert seen == {"workflow_definition", "workflow_binding", "agent", "scheduled_job"}
    # A Flow the install just made is untouched by anyone.
    assert {d.revision for d in (await db_session.execute(select(WorkflowDefinition).where(
        WorkflowDefinition.workspace_id == workspace.id))).scalars()} == {1}
    assert await fence_matches(db_session, workspace) is True

    from packages.core.services.workflow_service import update_workflow

    flow = (await db_session.execute(select(WorkflowDefinition).where(
        WorkflowDefinition.workspace_id == workspace.id))).scalars().first()
    await update_workflow(db_session, flow.id, entity.id, name="Edited after the install")
    assert await fence_matches(db_session, workspace) is False
