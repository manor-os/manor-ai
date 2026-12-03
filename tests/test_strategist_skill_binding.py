"""A Strategist task states the request; the Task's agent finds and runs the Skill.

2026-11-29: the Strategist named the Skill each task must run and a name the
owner service did not bind rejected the whole review. Skill choice belongs to
the Task's own loop (see test_task_owner_recovery for how it finds them).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from packages.core.ai.runtime import runtime_strategist_system_prompt
from packages.core.models.base import generate_ulid
from packages.core.models.task import Task
from packages.core.models.workspace import Agent, AgentSubscription, Workspace
from packages.core.strategist import service
from packages.core.strategist.proposal import Deliverable, EstimatedImpact, Proposal


def test_unlinked_estimated_impact_has_no_metric_delta() -> None:
    impact = EstimatedImpact(goal_id=None, metric_delta=10.0, rationale="Intake clarity")
    assert impact.metric_delta is None


@pytest.mark.asyncio
async def test_a_strategist_task_names_no_skill_and_is_never_rejected_for_one(db_session) -> None:
    workspace = Workspace(id=generate_ulid(), entity_id=generate_ulid(), name="Release", status="paused")
    agent = Agent(id=generate_ulid(), entity_id=workspace.entity_id, name="Coordinator", status="active")
    subscription = AgentSubscription(
        id=generate_ulid(), entity_id=workspace.entity_id, workspace_id=workspace.id,
        agent_id=agent.id, service_key="release_operations", status="active",
    )
    db_session.add_all([workspace, agent, subscription])
    await db_session.flush()

    proposal = Proposal.model_validate({
        "review_id": generate_ulid(), "summary": "Record one release state.",
        "tasks": [{
            "title": "Record release state", "owner_service_key": "release_operations",
            # A model-written Skill pick, bound nowhere: ignored, not a rejection.
            "required_skills": ["skill-bound-nowhere"],
            "deliverables": [Deliverable(
                name="release_state", kind="file", shape="DocumentResult",
                acceptance="Saved and read back", usage="Release intake",
            ).model_dump()],
        }],
    })
    task_ids = await service._persist_tasks(db_session, workspace, proposal)
    task = (await db_session.execute(select(Task).where(Task.id == task_ids[0]))).scalar_one()

    assert task.required_skills in (None, [])
    assert task.owner_subscription_id == subscription.id


def test_strategist_prompt_asks_for_no_skill_or_capability() -> None:
    agent = SimpleNamespace(id="agent", name="Coordinator")
    ctx = SimpleNamespace(
        workspace=SimpleNamespace(name="Release"),
        subscriptions=[SimpleNamespace(agent_id="agent", service_key="release_operations", config={"assignee_kind": "agent"})],
        agents_by_id={"agent": agent},
        allowed_service_keys=["release_operations"],
        strategist_template={},
    )

    for briefing_mode in (True, False):
        prompt = runtime_strategist_system_prompt(ctx, briefing_mode=briefing_mode)
        assert "release_operations" in prompt
        assert "depends_on_task_keys" in prompt
        assert "required_skills" not in prompt
        assert "required_capabilities" not in prompt
