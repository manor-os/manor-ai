from types import SimpleNamespace
from unittest.mock import AsyncMock

import json
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_allowed", [False, True])
async def test_global_knowledge_read_does_not_bypass_workspace_artifact_acl(
    monkeypatch, workspace_allowed,
):
    from packages.core.services import document_access

    class Result:
        def scalars(self):
            return self

        def all(self):
            return []

    class WorkspaceResult:
        def all(self):
            return [("workspace-1", "artifact-1", None)]

    db = SimpleNamespace(execute=AsyncMock(side_effect=[Result(), WorkspaceResult()]))
    ctx = SimpleNamespace(
        entity_available=True,
        can_read_all_documents=True,
        preload_documents=AsyncMock(),
        _workspace_readable=AsyncMock(return_value=workspace_allowed),
    )
    monkeypatch.setattr(
        document_access.DocumentAccessContext,
        "load",
        AsyncMock(return_value=ctx),
    )
    path = "Workspaces/_by_id/artifact-1/unprojected.txt"

    blocked = await document_access.unreadable_document_paths(
        db,
        entity_id="entity-1",
        rel_paths=[path],
        user_id="knowledge-manager",
    )

    assert blocked == (set() if workspace_allowed else {path})


def test_userless_runtime_does_not_trust_model_workspace_argument():
    from packages.core.ai.runtime.tool_context import (
        runtime_tool_call_context_from_kwargs,
        runtime_trusted_workspace_id_from_context,
    )

    forged = runtime_tool_call_context_from_kwargs({"workspace_id": "workspace-forged"})
    assert runtime_trusted_workspace_id_from_context(forged) is None

    envelope = SimpleNamespace(workspace_id="workspace-trusted")
    trusted = runtime_tool_call_context_from_kwargs({
        "workspace_id": "workspace-trusted",
        "_runtime_envelope_from_context": envelope,
    })
    assert runtime_trusted_workspace_id_from_context(trusted) == "workspace-trusted"


@pytest.mark.asyncio
async def test_entity_wide_runtime_reads_fail_closed_without_actor_scope():
    from packages.core.ai.runtime.agent_provisioning import (
        runtime_query_entity_agents_action,
    )
    from packages.core.ai.runtime.scheduling import (
        runtime_list_scheduled_jobs_action,
        runtime_query_scheduled_jobs_action,
    )
    from packages.core.ai.runtime.task_actions import (
        runtime_get_task_details_action,
        runtime_search_tasks_action,
    )
    from packages.core.ai.runtime.manor_actions import (
        runtime_manor_list_document_folders,
        runtime_manor_list_document_groups,
        runtime_manor_list_workspaces,
    )

    assert "context is required" in json.loads(
        await runtime_search_tasks_action(entity_id="entity-1")
    )["error"]
    assert "context is required" in json.loads(
        await runtime_get_task_details_action(
            entity_id="entity-1",
            params={"task_id": "task-1"},
        )
    )["error"]
    assert "context is required" in json.loads(
        await runtime_list_scheduled_jobs_action(entity_id="entity-1")
    )["error"]
    assert "context is required" in json.loads(
        await runtime_query_scheduled_jobs_action(entity_id="entity-1")
    )["error"]
    assert "context is required" in json.loads(
        await runtime_query_entity_agents_action(
            entity_id="entity-1",
            enforce_viewer_scope=True,
        )
    )["error"]
    assert "context is required" in json.loads(
        await runtime_manor_list_workspaces(object(), entity_id="entity-1")
    )["error"]
    assert "context is required" in json.loads(
        await runtime_manor_list_document_folders(
            object(), entity_id="entity-1"
        )
    )["error"]
    assert "context is required" in json.loads(
        await runtime_manor_list_document_groups(
            object(), entity_id="entity-1"
        )
    )["error"]


@pytest.mark.asyncio
async def test_runtime_scheduled_job_mutation_requires_target_workspace_write(
    monkeypatch,
):
    from packages.core.ai.runtime.scheduling import (
        _runtime_can_manage_scheduled_job,
    )
    from packages.core.services import workspace_access

    job = SimpleNamespace(workspace_id="workspace-private")
    can_write = AsyncMock(return_value=False)
    monkeypatch.setattr(workspace_access, "user_can_write_workspace_id", can_write)

    assert not await _runtime_can_manage_scheduled_job(
        object(),
        entity_id="entity-1",
        job=job,
        user_id="admin-user",
        workspace_id=None,
    )
    assert not await _runtime_can_manage_scheduled_job(
        object(),
        entity_id="entity-1",
        job=job,
        user_id=None,
        workspace_id="workspace-other",
    )
    assert await _runtime_can_manage_scheduled_job(
        object(),
        entity_id="entity-1",
        job=job,
        user_id=None,
        workspace_id="workspace-private",
    )


@pytest.mark.asyncio
async def test_workflow_batch_capabilities_do_not_grant_admin_hidden_workspace_control(
    monkeypatch,
):
    from apps.api.routers import workflows

    async def _no_writable_workspaces(*_args, **_kwargs):
        return set()

    async def _admin_role(*_args, **_kwargs):
        return "admin", True

    monkeypatch.setattr(
        workflows,
        "user_writable_workspace_ids",
        _no_writable_workspaces,
    )
    monkeypatch.setattr(
        workflows,
        "user_readable_workspace_ids",
        _no_writable_workspaces,
    )
    monkeypatch.setattr(
        workflows,
        "resolve_workspace_read_access",
        _admin_role,
    )
    runs = [
        SimpleNamespace(
            id="hidden-workspace-run",
            workspace_id="workspace-hidden",
            started_by="other-user",
        ),
        SimpleNamespace(
            id="entity-run",
            workspace_id=None,
            started_by="other-user",
        ),
        SimpleNamespace(
            id="own-run",
            workspace_id="workspace-hidden",
            started_by="admin-user",
        ),
    ]
    user = SimpleNamespace(
        id="admin-user",
        entity_id="entity-1",
        role="admin",
    )

    capabilities = await workflows._run_control_capabilities(
        object(),
        runs,
        user,
    )

    assert capabilities == {
        "hidden-workspace-run": False,
        "entity-run": True,
        "own-run": False,
    }


# ── Cross-Workspace targets ─────────────────────────────────────────────────
# The gate judges one Workspace per call. These cover the two ways a call
# could reach another one: a Workspace named below the top level, and an
# object fetched by id whose own Workspace the gate never saw.


def test_nested_workspace_selectors_join_the_call_scope():
    from packages.core.ai.runtime.tool_context import (
        RuntimeToolContextConflictError,
        runtime_tool_call_context_from_kwargs,
    )

    for kwargs in (
        {"params": {"workspace_id": "ws-b"}},
        {"target_workspace_id": "ws-b"},
        {"params": {"target_workspace_id": "ws-b"}},
        {"workspace_ids": ["ws-b"]},
    ):
        assert runtime_tool_call_context_from_kwargs(kwargs).workspace_id == "ws-b", kwargs

    in_workspace_a = SimpleNamespace(workspace_id="ws-a")
    for kwargs in (
        {"params": {"workspace_id": "ws-b"}, "_runtime_envelope_from_context": in_workspace_a},
        {"target_workspace_id": "ws-b", "_runtime_envelope_from_context": in_workspace_a},
        {"workspace_ids": ["ws-a", "ws-b"]},
    ):
        with pytest.raises(RuntimeToolContextConflictError):
            runtime_tool_call_context_from_kwargs(kwargs)


class _ReuseSession:
    """Hand a runtime action that opens its own session the test's session."""

    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_exc):
        return None


async def _outsider(db, entity_id: str):
    """A company member who belongs to no Workspace."""
    from packages.core.models.base import generate_ulid
    from packages.core.models.user import User, UserMembership

    user = User(
        id=generate_ulid(), entity_id=entity_id,
        email=f"outsider-{generate_ulid()}@example.com", password_hash="test-only",
        role="member", status="active",
    )
    db.add_all([user, UserMembership(user_id=user.id, entity_id=entity_id, role="member", status="active")])
    await db.flush()
    return user


@pytest.mark.asyncio
async def test_task_changes_by_id_check_the_tasks_own_workspace(db_session):
    from sqlalchemy import func, select

    from packages.core.ai.runtime.manor_actions import (
        runtime_manor_add_task_comment,
        runtime_manor_assign_task,
        runtime_manor_update_task,
    )
    from packages.core.models.task import TaskLog
    from tests.task_manual_helpers import task_manual_scenario

    scenario = await task_manual_scenario(db_session)
    outsider = await _outsider(db_session, scenario.entity_id)
    task_id = scenario.task.id

    async def logs() -> int:
        return await db_session.scalar(select(func.count()).select_from(TaskLog).where(TaskLog.task_id == task_id))

    before = await logs()
    for call, params in (
        (runtime_manor_update_task, {"task_id": task_id, "title": "Renamed by an outsider"}),
        (runtime_manor_assign_task, {"task_id": task_id, "agent_id": scenario.agent.id}),
        (runtime_manor_add_task_comment, {"task_id": task_id, "content": "Outsider note"}),
    ):
        result = json.loads(await call(
            db_session, entity_id=scenario.entity_id, user_id=outsider.id, params=params,
        ))
        assert result == {"error": "Task not found"}, call.__name__
    await db_session.refresh(scenario.task)
    assert scenario.task.title == "Read supplied evidence"
    assert await logs() == before

    added = json.loads(await runtime_manor_add_task_comment(
        db_session, entity_id=scenario.entity_id, user_id=scenario.user.id,
        params={"task_id": task_id, "content": "Owner note"},
    ))
    assert added["added"] is True
    assert await logs() == before + 1


@pytest.mark.asyncio
async def test_goal_status_and_measurements_follow_workspace_access(db_session, monkeypatch):
    from decimal import Decimal

    from packages.core.ai.runtime.goal_actions import (
        runtime_get_goal_status_action,
        runtime_update_goal_value_action,
    )
    from packages.core.models.goal import Goal
    from tests.task_manual_helpers import task_manual_scenario

    scenario = await task_manual_scenario(db_session)
    outsider = await _outsider(db_session, scenario.entity_id)
    goal = Goal(
        entity_id=scenario.entity_id, workspace_id=scenario.workspace.id,
        title="Private target", metric_key="signups", target_value=Decimal("100"),
    )
    db_session.add(goal)
    await db_session.flush()
    monkeypatch.setattr("packages.core.database.async_session", lambda: _ReuseSession(db_session))

    hidden = json.loads(await runtime_get_goal_status_action(entity_id=scenario.entity_id, user_id=outsider.id))
    assert [item["id"] for item in hidden["goals"]] == []
    refused = json.loads(await runtime_update_goal_value_action(
        entity_id=scenario.entity_id, user_id=outsider.id, params={"goal_id": goal.id, "value": 40},
    ))
    assert refused == {"error": "goal not found"}

    shown = json.loads(await runtime_get_goal_status_action(entity_id=scenario.entity_id, user_id=scenario.user.id))
    assert [item["id"] for item in shown["goals"]] == [goal.id]
    recorded = json.loads(await runtime_update_goal_value_action(
        entity_id=scenario.entity_id, user_id=scenario.user.id, params={"goal_id": goal.id, "value": 40},
    ))
    assert recorded["status"] == "persisted"


@pytest.mark.asyncio
async def test_workflow_lookups_by_id_check_the_workflows_own_workspace(db_session, monkeypatch):
    import packages.core.ai.tools.workflow_tools as tools
    from packages.core.models.workflow import WorkflowDefinition
    from tests.task_manual_helpers import task_manual_scenario

    scenario = await task_manual_scenario(db_session)
    outsider = await _outsider(db_session, scenario.entity_id)
    workflow = WorkflowDefinition(
        entity_id=scenario.entity_id, created_by=scenario.user.id,
        workspace_id=scenario.workspace.id, name="Private flow",
    )
    db_session.add(workflow)
    await db_session.flush()
    monkeypatch.setattr(tools, "async_session", lambda: _ReuseSession(db_session))

    def caller(user_id):
        return {"entity_id": scenario.entity_id, "workflow": workflow.id, "_user_id_from_context": user_id}

    for handler, extra in (
        (tools._get_workflow, {}),
        (tools._update_workflow, {"description": "Changed by an outsider"}),
        (tools._delete_workflow, {}),
    ):
        result = json.loads(await handler(**caller(outsider.id), **extra))
        assert result["ok"] is False and "not found" in result["error"].lower(), handler.__name__
    listed = json.loads(await tools._list_workflow_definitions(**caller(outsider.id)))
    assert workflow.id not in [item["id"] for item in listed["workflows"]]

    fetched = json.loads(await tools._get_workflow(**caller(scenario.user.id)))
    assert fetched["workflow"]["id"] == workflow.id
