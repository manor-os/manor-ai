"""The Workflow rehearsal at creation never costs a person their Workspace."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.models.base import generate_ulid
from packages.core.models.workspace_draft import WorkspaceDraft
from packages.core.services import workspace_draft_service as draft_service
from packages.core.tasks import workspace_draft_tasks


def _fields(builds: int, **extra) -> dict:
    return {"_plan_confirmed": {"builds": builds}, **extra}


def test_failed_workflows_go_back_once_and_only_with_two_build_turns_left():
    assert draft_service.flows_can_go_back(_fields(1))
    # One turn left could not both hold the draft back and still create it.
    assert not draft_service.flows_can_go_back(_fields(draft_service.BUILD_TURN_ATTEMPTS - 1))
    assert not draft_service.flows_can_go_back(_fields(1, _flow_proof={"sent_back": 1}))
    assert draft_service.flow_proof_issues(_fields(1)) == []


AGENT_FLOW = {"slug": "weekly_report", "name": "Weekly report", "steps": [
    {"id": "write", "type": "agent", "config": {"prompt": "Write the report."}}]}
FORM_FLOW = {"slug": "add_day", "name": "Add a day", "steps": [
    {"id": "save", "type": "workflow_project", "config": {"operation": "create", "project_type": "day"}}]}


@pytest.mark.asyncio
async def test_workflows_are_tried_once_as_they_are_and_a_failed_trial_goes_back_once(db_session, monkeypatch):
    """Only Workflows an Agent takes part in are tried; the same Workflows are not tried twice."""
    assert not draft_service.trial_needed(_fields(1, workflows=[FORM_FLOW]))
    assert draft_service.trial_needed(_fields(1, workflows=[FORM_FLOW, AGENT_FLOW]))
    assert not draft_service.trial_needed(_fields(1, workflows=[AGENT_FLOW], _flow_proof={"skipped": "it broke"}))

    async def unready(_db, checked, **_kwargs):
        checked.ready = not draft_service.flow_proof_issues(dict(checked.fields or {}))
        return True

    monkeypatch.setattr(draft_service, "_refresh_missing_from_lint", unready)
    # The person confirmed this plan; its fingerprint is not what is tested here.
    monkeypatch.setattr("packages.core.services.workspace_build_spec.plan_confirmed", lambda _fields: True)
    draft = WorkspaceDraft(id=generate_ulid(), entity_id=generate_ulid(), user_id=generate_ulid(), messages=[],
                           missing=[], ready=True, status="ready", fields=_fields(1, workflows=[AGENT_FLOW]))
    db_session.add(draft)
    await db_session.flush()
    await draft_service.begin_trial(db_session, draft=draft, workspace_id="copy-1")
    assert draft_service.trial_running(draft.fields) and draft.status == "ready"
    # Left running by a lost worker, it is no longer under way once its time is up.
    assert not draft_service.trial_running(draft.fields, now=draft.fields["_flow_proof"]["trial"]["started"] + 1e6)

    finding = [{"slug": "weekly_report", "message": "Workflow 'Weekly report' failed when it was tried."}]
    assert await draft_service.end_trial(db_session, draft_id=draft.id, findings=finding) == "returned"
    held = draft_service.flow_proof_issues(draft.fields)
    assert [(issue["severity"], issue["where"]) for issue in held] == [("P0", "workflows.weekly_report")]
    assert not draft.ready and not draft_service.trial_needed(draft.fields)
    # Its designer changes the Workflow: the changed one is tried, and a second failure does not go back.
    changed = {**AGENT_FLOW, "steps": [*AGENT_FLOW["steps"], {"id": "note", "type": "note"}]}
    draft.fields = {**draft.fields, "workflows": [changed]}
    assert draft_service.trial_needed(draft.fields) and draft_service.flow_proof_issues(draft.fields) == []
    assert await draft_service.end_trial(db_session, draft_id=draft.id, findings=finding) == "failed"
    assert not draft_service.trial_needed(draft.fields)
    assert await draft_service.end_trial(db_session, draft_id=draft.id, findings=[], broke="timed out") == "skipped"
    assert await draft_service.end_trial(db_session, draft_id=draft.id, findings=[]) == "passed"


@pytest.mark.asyncio
async def test_a_trial_that_sends_the_build_back_goes_on_building_at_once(db_session, monkeypatch):
    """Local trial 2026-11-23: a draft sent back by its trial waited for a sweep the build never needed."""
    from packages.core.services import workflow_rehearsal

    draft = WorkspaceDraft(id=generate_ulid(), entity_id=generate_ulid(), user_id=generate_ulid(), messages=[],
                           missing=[], ready=True, status="ready", fields=_fields(1, workflows=[AGENT_FLOW]))
    db_session.add(draft)
    await db_session.flush()
    await draft_service.begin_trial(db_session, draft=draft, workspace_id="copy-1")
    await db_session.commit()
    monkeypatch.setattr(workspace_draft_tasks, "async_session",
                        async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False))
    done: list = []

    async def trial(**where):
        done.append(("tried", where["workspace_id"]))
        return []

    async def end(draft_id, workspace_id, entity_id, **how):
        done.append(("ended", workspace_id))
        return "returned"

    async def not_created(draft_id):
        return None

    async def build_on(draft_id):
        done.append(("building", draft_id))

    monkeypatch.setattr(workflow_rehearsal, "trial_workspace_workflows", trial)
    monkeypatch.setattr(workspace_draft_tasks, "_end_trial", end)
    monkeypatch.setattr(workspace_draft_tasks, "create_confirmed_workspace", not_created)
    monkeypatch.setattr(workspace_draft_tasks, "continue_confirmed_build", build_on)
    assert await workspace_draft_tasks.try_built_workflows(draft.id) is None
    assert done == [("tried", "copy-1"), ("ended", "copy-1"), ("building", draft.id)]


@pytest.mark.asyncio
async def test_a_rehearsal_that_breaks_is_skipped_and_the_workspace_is_still_created(db_session, monkeypatch):
    draft = WorkspaceDraft(id=generate_ulid(), entity_id=generate_ulid(), user_id=generate_ulid(), messages=[],
                           missing=[], ready=True, status="ready", fields=_fields(1))
    db_session.add(draft)
    await db_session.commit()
    draft_id = draft.id
    monkeypatch.setattr(workspace_draft_tasks, "async_session",
                        async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False))
    created, rehearsed, faults, told = [], [], [], []

    async def finalize(db, *, draft_id, **_how):
        created.append(draft_id)
        return "workspace-1"

    async def no_page_failures(db, **_where):
        return []

    async def broken(db, **_where):
        rehearsed.append(True)
        raise RuntimeError("another operation is in progress")

    async def start(db, **_where):
        return None

    async def fault(**reported):
        faults.append(reported["code"])

    async def tell(draft_id, workspace_id):
        told.append(workspace_id)

    monkeypatch.setattr(draft_service, "finalize_confirmed_draft", finalize)
    monkeypatch.setattr(workspace_draft_tasks, "_page_failures", no_page_failures)
    monkeypatch.setattr(workspace_draft_tasks, "_flow_failures", broken)
    monkeypatch.setattr("packages.core.services.workspace_setup_service.dispatch_workspace_post_commit", start)
    monkeypatch.setattr("packages.core.services.platform_faults.report_platform_fault", fault)
    monkeypatch.setattr(workspace_draft_tasks, "_tell_creator_it_is_created", tell)

    assert await workspace_draft_tasks.create_confirmed_workspace(draft_id) == "workspace-1"

    # Created on the second pass, which did not rehearse; the operators hear that it broke.
    assert (len(created), len(rehearsed), faults, told) == (2, 1, ["workspace_flow_rehearsal_broke"], ["workspace-1"])
    db_session.expire_all()
    kept = await db_session.get(WorkspaceDraft, draft_id)
    assert draft_service.flow_rehearsal_skipped(kept.fields)
    assert "another operation is in progress" in kept.fields["_flow_proof"]["skipped"]
