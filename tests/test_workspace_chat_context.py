from __future__ import annotations

import pytest
from sqlalchemy import select, text

from packages.core.models.base import generate_ulid
from packages.core.models.workspace import Workspace
from packages.core.models.goal import Goal
from packages.core.models.task import Task
from packages.core.humans import open_commitment, resolve_commitment
from packages.core.workspace_chat.context import (
    _build_summary,
    _operating_rules_block,
    _query_matches,
    get_summary,
    workspace_search,
)


@pytest.mark.asyncio
async def test_optional_channel_summary_failure_does_not_poison_chat_session(
    db_session,
    monkeypatch,
) -> None:
    entity_id = generate_ulid()
    workspace_id = generate_ulid()
    workspace = Workspace(
        id=workspace_id,
        entity_id=entity_id,
        name="Transaction isolation test",
        kind="project",
        status="active",
    )
    db_session.add(workspace)
    await db_session.flush()

    async def fail_channel_read(db, _workspace):
        await db.execute(text("SELECT missing_prompt_column FROM channel_configs LIMIT 1"))

    monkeypatch.setattr(
        "packages.core.services.workspace_readiness.list_configured_workspace_channels",
        fail_channel_read,
    )

    summary = await _build_summary(db_session, workspace_id, entity_id)

    assert 'Workspace: "Transaction isolation test"' in summary
    assert (await db_session.execute(
        select(Workspace.id).where(Workspace.id == workspace_id)
    )).scalar_one() == workspace_id



def test_operating_rules_reach_the_chat_summary_as_bounded_instructions() -> None:
    """A rule's description is the operator's instruction; a bare count hid it."""
    block = _operating_rules_block([
        {"rule_key": "rule_1", "name": "English only", "description": "Write every deliverable in English."},
        {"rule_key": "rule_2", "name": "Watchlist edits", "description": "x" * 2500},
        {"rule_key": "rule_3", "name": "Second long", "description": "y" * 2500},
        {"rule_key": "rule_4", "name": "Dropped", "description": "z" * 2500},
    ])

    assert block.startswith("Operating rules (4)")
    assert "- English only (guidance): Write every deliverable in English." in block
    assert "x" * 2000 + " ..." in block and "x" * 2001 not in block
    assert "Dropped" not in block and "search rules with manor(action='workspace')" in block
    assert len(block) < 5600


def test_a_notice_rule_is_guidance_and_never_a_reason_to_refuse_work() -> None:
    # Live 2026-11-20: Manor AI took over a read-only LinkedIn review, then read
    # the Workspace's archive-only notice as a boundary and refused it.
    block = _operating_rules_block([
        {"rule_key": "internal_manual_records_only", "rule_type": "notice", "severity": "warn",
         "description": "Internal Manor records archive only."},
        {"rule_key": "no_publishing", "rule_type": "deny", "description": "Never publish externally."},
        {"rule_key": "ask_before_email", "rule_type": "approval_required", "description": "Ask before sending email."},
    ])

    assert "- internal_manual_records_only (guidance): Internal Manor records archive only." in block
    assert "never refuse or stop work a person asked for because of one" in block
    # Enforced rules read as rules: the runtime gates them before tools run.
    assert "- no_publishing: Never publish externally." in block
    assert "- ask_before_email: Ask before sending email." in block
    # Only enforced rules: no guidance note.
    assert "(guidance)" not in _operating_rules_block([block_rule := {"rule_type": "deny", "description": "No."}])
    assert block_rule["rule_type"] == "deny"


@pytest.mark.asyncio
async def test_rules_text_reads_the_live_rules_uncached(db_session) -> None:
    """A running Task is handed the rules in force now, not the cached summary's."""
    from packages.core.workspace_chat.context import rules_text

    entity_id = generate_ulid()
    workspace = Workspace(
        id=generate_ulid(), entity_id=entity_id, name="Rules test", kind="project", status="active",
        operating_model={"rules": [{"name": "English only", "description": "Write in English."}]},
    )
    db_session.add(workspace)
    await db_session.flush()
    assert "- English only (guidance): Write in English." in await rules_text(db_session, workspace.id, entity_id)

    workspace.operating_model = {"rules": []}
    await db_session.flush()
    assert (await rules_text(db_session, workspace.id, entity_id)).startswith("Operating rules: none.")


def test_query_matches_exact_substring_and_any_token() -> None:
    assert _query_matches("tour", "Lift lead-to-tour conversion to 40%")
    assert _query_matches(
        "rights distribution royalty campaign",
        "Rights clearance ready",
        "rights_clearance_ready",
    )
    assert _query_matches(
        "first-release goals tasks distribution package",
        "Write file-grounded first-release plan for all five goals",
    )
    assert not _query_matches("playlist pitching", "Rights clearance ready")
    assert _query_matches("", "anything")
    assert not _query_matches("the and", "Rights clearance ready")


@pytest.mark.asyncio
async def test_workspace_search_goals_and_tasks_match_keyword_bags(db_session) -> None:
    entity_id = generate_ulid()
    workspace_id = generate_ulid()
    workspace = Workspace(
        id=workspace_id,
        entity_id=entity_id,
        name="Search match test",
        kind="project",
        status="active",
    )
    goal = Goal(
        entity_id=entity_id,
        workspace_id=workspace_id,
        title="Rights clearance ready",
        metric_key="rights_clearance_ready",
        target_value=100,
        status="active",
    )
    task = Task(
        entity_id=entity_id,
        workspace_id=workspace_id,
        title="Write file-grounded first-release plan for all five goals",
        description="Draft the first-release plan",
        status="in_progress",
    )
    db_session.add_all([workspace, goal, task])
    await db_session.flush()

    goal_search = await workspace_search(
        db_session,
        workspace_id,
        entity_id,
        category="goals",
        query="rights distribution royalty campaign",
    )
    assert "Rights clearance ready" in goal_search
    assert f"goal_id={goal.id}" in goal_search
    assert f"goal_key={goal.goal_key}" in goal_search

    by_key = await workspace_search(
        db_session,
        workspace_id,
        entity_id,
        category="goals",
        query=goal.goal_key,
    )
    assert f"goal_id={goal.id}" in by_key

    task_search = await workspace_search(
        db_session,
        workspace_id,
        entity_id,
        category="tasks",
        query="first-release goals tasks distribution package",
    )
    assert "Write file-grounded first-release plan for all five goals" in task_search

    miss = await workspace_search(
        db_session,
        workspace_id,
        entity_id,
        category="goals",
        query="playlist pitching",
    )
    assert "Rights clearance ready" not in miss


@pytest.mark.asyncio
async def test_workspace_search_finds_the_records_workflows_keep(db_session, monkeypatch) -> None:
    """A dish added from the App must be findable by the Agent that makes the campaign."""
    from packages.core.models.workflow import WorkflowProject
    from packages.core.workspace_chat import context

    entity_id, workspace_id, other_workspace_id = generate_ulid(), generate_ulid(), generate_ulid()
    db_session.add_all([
        Workspace(id=workspace_id, entity_id=entity_id, name="Restaurant", kind="project", status="active"),
        Workspace(id=other_workspace_id, entity_id=entity_id, name="Other", kind="project", status="active"),
    ])
    dish = WorkflowProject(
        entity_id=entity_id, workspace_id=workspace_id, project_type="dish", current_stage="active",
        state={"name": "水煮鱼", "price": 28.95, "spice_level": "特辣"}, revision=1, created_by=generate_ulid(),
    )
    elsewhere = WorkflowProject(
        entity_id=entity_id, workspace_id=other_workspace_id, project_type="dish", current_stage="active",
        state={"name": "水煮鱼 elsewhere"}, created_by=generate_ulid(),
    )
    db_session.add_all([dish, elsewhere])
    await db_session.flush()

    by_name = await workspace_search(db_session, workspace_id, entity_id, category="records", query="水煮鱼")
    assert f"record_id={dish.id} type=dish stage=active" in by_name
    assert "28.95" in by_name
    assert "elsewhere" not in by_name
    # Agents usually search everything; records are part of that. These bare
    # Workspaces have no approval configuration, which the rules search needs.
    async def no_rules(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(context, "_search_rules", no_rules)
    assert f"record_id={dish.id}" in await workspace_search(db_session, workspace_id, entity_id, query="水煮鱼")
    assert "Workflow records" not in await workspace_search(
        db_session, workspace_id, entity_id, category="records", query="麻婆豆腐",
    )


@pytest.mark.asyncio
async def test_human_queue_answers_are_visible_in_summary_and_search(db_session) -> None:
    entity_id = generate_ulid()
    workspace_id = generate_ulid()
    workspace = Workspace(
        id=workspace_id,
        entity_id=entity_id,
        name="Human queue visibility",
        kind="project",
        status="active",
    )
    db_session.add(workspace)
    await db_session.flush()

    await open_commitment(
        db_session,
        entity_id=entity_id,
        workspace_id=workspace_id,
        request_kind="decision",
        source_kind="chat",
        source_id="msg_wait",
        expected_input="Which digital distributor should this first single use?",
    )
    cached = await get_summary(db_session, workspace_id, entity_id)
    assert "Which digital distributor should this first single use?" in cached
    assert "Alex Chen" not in cached

    answered = await open_commitment(
        db_session,
        entity_id=entity_id,
        workspace_id=workspace_id,
        request_kind="input",
        source_kind="chat",
        source_id="msg_answer",
        expected_input="Confirm the legal artist name and track title.",
    )
    await resolve_commitment(
        db_session,
        answered,
        status="fulfilled",
        response={
            "text": (
                "Legal/artist name: Alex Chen performing as Alex Chen. "
                "Track title: Tonight (digital single). "
                "Preferred distributor: DistroKid."
            )
        },
    )

    summary = await get_summary(db_session, workspace_id, entity_id)
    assert "Alex Chen" in summary
    assert "Tonight" in summary
    assert "DistroKid" in summary
    assert "Need Input" in summary
    assert "user-confirmed facts" in summary
    assert "Which digital distributor should this first single use?" in summary

    found = await workspace_search(
        db_session,
        workspace_id,
        entity_id,
        category="humans",
        query="Alex Tonight DistroKid",
    )
    assert "Alex Chen" in found
    assert "Tonight" in found
    assert "DistroKid" in found

    miss = await workspace_search(
        db_session,
        workspace_id,
        entity_id,
        category="humans",
        query="playlist pitching",
    )
    assert "Alex Chen" not in miss


@pytest.mark.asyncio
async def test_work_outside_the_chat_sees_what_people_last_asked_for(db_session) -> None:
    """A check running beside the chat paused a campaign the owner had just ordered."""
    from packages.core.ai.runtime.context_blocks import _owner_latest_words_block
    from packages.core.ai.runtime.requests import AIRuntimeRequest
    from packages.core.ai.runtime.surfaces import ChatSurface
    from packages.core.models.task import Conversation, Message

    entity_id = generate_ulid()
    workspace_id = generate_ulid()
    chat = Conversation(entity_id=entity_id, workspace_id=workspace_id, channel="workspace", scope="workspace_main")
    delegation = Conversation(entity_id=entity_id, workspace_id=workspace_id)
    db_session.add_all([chat, delegation])
    await db_session.flush()
    db_session.add_all([
        Message(conversation_id=chat.id, role="user", author_kind="user", content="Launch the 10% offer, just send it."),
        Message(conversation_id=chat.id, role="assistant", author_kind="agent", content="Scheduled."),
        Message(conversation_id=delegation.id, role="user", author_kind="user", content="Check marketing."),
    ])
    await db_session.flush()

    def request(surface, conversation_id):
        return AIRuntimeRequest(
            surface=surface, entity_id=entity_id, workspace_id=workspace_id, conversation_id=conversation_id,
        )

    block = await _owner_latest_words_block(db_session, request(ChatSurface.WORKSPACE_CHAT, delegation.id))
    assert block is not None
    assert "Launch the 10% offer, just send it." in block.content
    assert "Scheduled." not in block.content and "Check marketing." not in block.content
    assert "Do not pause, cancel or undo" in block.content
    # The chat already holds them; a customer never sees them.
    assert await _owner_latest_words_block(db_session, request(ChatSurface.WORKSPACE_CHAT, chat.id)) is None
    assert await _owner_latest_words_block(db_session, request(ChatSurface.PUBLIC_CUSTOMER_CHAT, None)) is None
