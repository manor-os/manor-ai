"""Typed review triggers — a human's request is never silently skipped.

Before ``ReviewTriggerKind`` the Celery task carried one free-text
``trigger`` string and decided suppression with
``not trigger.startswith("user_feedback")``. The chat tool sent
``"user_request: <reason>"``, which failed that prefix test, so an
explicitly requested review was dropped without a review, a proposal or a
word back to the person who asked.

These tests pin the replacement: behavior comes from the enum, prose is
inert, and every path a person can be waiting on either runs or says why
it cannot.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
from types import SimpleNamespace

from tests.strategist_helpers import proposal_with_execution_review

import pytest

from tests.approval_settings_test_utils import (
    action_rule, initialize_test_approval_owners, set_workspace_test_approval,
)
from sqlalchemy import select

from packages.core.ledger import event_types as et
from packages.core.ledger import record_event
from packages.core.models.base import generate_ulid
from packages.core.models.feature_flag import FeatureFlag
from packages.core.models.goal import Goal
from packages.core.models.proposal import ProposalItemRecord, ProposalRecord
from packages.core.models.review_run import ReviewRun
from packages.core.models.task import Conversation, Message, Task
from packages.core.models.user import User, UserMembership
from packages.core.models.workspace import Agent, AgentSubscription, Workspace
from packages.core.proposals.constants import (
    LEARNING_EXCLUDED_REASON_CODES,
    REASON_CODES,
    USER_REASON_CODES,
)
from packages.core.services import feature_flags as feature_flags_service
from packages.core.strategist import service as strategist_service
from packages.core.strategist.triggers import (
    ReviewTrigger,
    ReviewTriggerKind,
    classify_legacy_trigger,
)
from packages.core.tasks import ai_tasks
from packages.core.tasks.ai_tasks import _execute_strategist_review_cycle

FLAG_KEY = "strategist_review_v2"

_seq = 0


# ── scaffolding ───────────────────────────────────────────────────────

async def _seed_workspace(db) -> Workspace:
    entity_id = generate_ulid()
    workspace = Workspace(
        id=generate_ulid(),
        entity_id=entity_id,
        name="Trigger Kind WS",
        status="active",
        settings={},
    )
    goal = Goal(
        entity_id=entity_id,
        workspace_id=workspace.id,
        title="Grow followers",
        metric_key="follower_count",
        target_value=1000,
        status="active",
    )
    agent = Agent(id=generate_ulid(), entity_id=entity_id, name="Ops Agent", status="active")
    subscription = AgentSubscription(
        id=generate_ulid(),
        entity_id=entity_id,
        workspace_id=workspace.id,
        agent_id=agent.id,
        service_key="ops",
        status="active",
    )
    db.add_all([
        User(id=entity_id, entity_id=entity_id, email=f"{entity_id}@approval.example",
             password_hash="test-only", role="owner", status="active"),
        UserMembership(user_id=entity_id, entity_id=entity_id, role="owner", status="active"),
        workspace, goal, agent, subscription,
    ])
    await db.flush()
    await initialize_test_approval_owners(db, workspace, user_id=entity_id)
    await db.commit()
    return workspace


async def _emit(db, workspace: Workspace) -> None:
    global _seq
    _seq += 1
    event = await record_event(
        db,
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        event_type=et.EXECUTION_COMPLETED,
        source_kind="task",
        source_id=f"task_{_seq}",
        idempotency_key=f"trigger-kind:{workspace.id}:{_seq}",
    )
    assert event is not None
    await db.commit()
    await asyncio.sleep(0.002)


async def _set_flag(db, enabled: bool) -> None:
    flag = (await db.execute(
        select(FeatureFlag).where(FeatureFlag.key == FLAG_KEY)
    )).scalar_one_or_none()
    if flag is None:
        db.add(FeatureFlag(key=FLAG_KEY, description="test", default_enabled=enabled))
    else:
        flag.default_enabled = enabled
    await db.commit()
    feature_flags_service._bump_cache()


_ONE_TASK = {
    "summary": "Ship the next thing.",
    "tasks": [{
        "task_key": "ship_it",
        "title": "Ship the next thing",
        "description": "Do the next obvious thing.",
        "owner_service_key": "ops",
        "priority": 3,
        "basis": {"report_refs": ["goal"], "evidence_refs": []},
        "deliverables": [{
            "name": "shipped",
            "kind": "value",
            "shape": "TextResult",
            "acceptance": "shipped",
            "usage": "operator review",
        }],
    }],
}


def _install_llm(monkeypatch, counter: list[int]):
    async def fake(system_prompt, user_prompt, **kwargs):
        counter.append(1)
        return SimpleNamespace(content=json.dumps(proposal_with_execution_review(_ONE_TASK, user_prompt)))

    monkeypatch.setattr(
        "packages.core.strategist.prompt.runtime_execute_strategist_completion", fake,
    )
    return counter


def _quiet_side_effects(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(strategist_service, "_post_proposal_chat", _noop)


async def _seed_open_proposal(db, workspace: Workspace, *, review_id: str) -> Task:
    task = Task(
        id=generate_ulid(),
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        title="Undecided proposal from the last review",
        description="Waiting on the operator.",
        status="proposed",
        details={"strategist_review_id": review_id},
    )
    db.add(task)
    await db.commit()
    return task


async def _seed_open_workflow_proposal(
    db,
    workspace: Workspace,
    *,
    review_id: str,
) -> ProposalItemRecord:
    record = ProposalRecord(
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        review_id=review_id,
        summary="Run the product video Flow",
        status="open",
    )
    db.add(record)
    await db.flush()
    item = ProposalItemRecord(
        proposal_id=record.id,
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        item_key="wr_product_video",
        kind="workflow_run",
        payload={
            "run_key": "product_video",
            "source_brief": "Create the approved product video.",
        },
        risk_level="medium",
        action_key="workspace.proposal.workflow_run",
        status="proposed",
    )
    db.add(item)
    await db.commit()
    return item


async def _chat_lines(db, workspace: Workspace) -> list[Message]:
    """Workspace chat messages other than the in-place Strategist progress row."""
    conv_id = (await db.execute(
        select(Conversation.id).where(Conversation.workspace_id == workspace.id)
    )).scalars().first()
    if conv_id is None:
        return []
    rows = (await db.execute(
        select(Message)
        .where(Message.conversation_id == conv_id)
        .order_by(Message.id.asc())
    )).scalars().all()
    return [m for m in rows if m.message_kind != "strategist_activity"]


# ── 1. every call site's kind mapping ─────────────────────────────────

@pytest.mark.parametrize(
    "legacy_trigger,expected_kind",
    [
        # scheduler_tasks.py — the workspace cadence tick
        ("scheduled", ReviewTriggerKind.SCHEDULED),
        # workspace_setup_service.py — first review after setup
        ("workspace_created", ReviewTriggerKind.EVENT),
        # workspace_operation_service.py — a work wave finished
        ("work_batch_completed:01JABCDEF0123456789ABCDEF", ReviewTriggerKind.EVENT),
        # monitor_tasks.py — readiness snapshot moved
        ("readiness_changed: agents: 1->2", ReviewTriggerKind.EVENT),
        # workspace_task_actions.py — the chat tool (the silent-skip bug)
        ("user_request: replan after the new lease priorities", ReviewTriggerKind.HUMAN_REQUESTED),
        # workspace_chat.py — "request changes" on a proposal card
        ("user_feedback: these are too expensive", ReviewTriggerKind.HUMAN_REQUESTED),
        # workspace_chat.py — retry button on the failure card
        ("manual_retry_after_failure: scheduled", ReviewTriggerKind.HUMAN_REQUESTED),
    ],
)
def test_every_call_site_trigger_maps_to_its_kind(legacy_trigger, expected_kind):
    # Asserted through the classifier, never by re-matching the string here.
    assert classify_legacy_trigger(legacy_trigger) is expected_kind
    assert ReviewTrigger.coerce(legacy_trigger).kind is expected_kind


def test_only_human_requested_is_human_initiated():
    assert ReviewTriggerKind.HUMAN_REQUESTED.is_human_initiated is True
    assert ReviewTriggerKind.SCHEDULED.is_human_initiated is False
    assert ReviewTriggerKind.EVENT.is_human_initiated is False
    # ``suppressible`` is the rule behavior branches on; it is the inverse.
    assert ReviewTriggerKind.SCHEDULED.suppressible is True
    assert ReviewTriggerKind.EVENT.suppressible is True
    assert ReviewTriggerKind.HUMAN_REQUESTED.suppressible is False


def test_detail_prose_never_changes_the_kind():
    # The exact prose that used to flip behavior is now inert.
    for detail in ("user_feedback: x", "scheduled", "", "anything at all"):
        trigger = ReviewTrigger(kind=ReviewTriggerKind.EVENT, detail=detail)
        assert trigger.kind is ReviewTriggerKind.EVENT
        assert trigger.is_human_initiated is False


# ── 2. HUMAN_REQUESTED + open proposals → structured conflict ─────────

async def test_human_requested_review_with_open_proposals_is_not_silently_skipped(
    db_session, monkeypatch,
):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    _quiet_side_effects(monkeypatch)
    blocking = await _seed_open_proposal(db_session, workspace, review_id="rv_prev")

    result = await _execute_strategist_review_cycle(
        db_session,
        workspace.id,
        ReviewTrigger(
            kind=ReviewTriggerKind.HUMAN_REQUESTED,
            detail="replan after the new lease priorities",
        ),
    )

    # It says what blocks it instead of evaporating.
    assert result["needs_decision"] is True
    assert result["reason"] == "open_proposals"
    conflict = result["conflict"]
    assert conflict["open_count"] == 1
    assert conflict["proposals"][0]["task_id"] == blocking.id
    assert conflict["proposals"][0]["title"] == blocking.title
    assert conflict["review_id"] == "rv_prev"
    assert conflict["proposals"][0]["proposed_at"]

    # No LLM call, no proposal, and no review marked succeeded.
    assert llm_calls == []
    runs = (await db_session.execute(
        select(ReviewRun).where(ReviewRun.workspace_id == workspace.id)
    )).scalars().all()
    assert runs and all(run.status != "succeeded" for run in runs)
    assert all(run.trigger_kind == ReviewTriggerKind.HUMAN_REQUESTED.value for run in runs)
    assert runs[0].trigger_detail == "replan after the new lease priorities"
    still_proposed = (await db_session.execute(
        select(Task).where(Task.workspace_id == workspace.id, Task.status == "proposed")
    )).scalars().all()
    assert [t.id for t in still_proposed] == [blocking.id]


async def test_workflow_only_proposal_blocks_duplicate_review(
    db_session,
    monkeypatch,
):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    _quiet_side_effects(monkeypatch)
    blocking = await _seed_open_workflow_proposal(
        db_session,
        workspace,
        review_id="rv_workflow_only",
    )

    result = await _execute_strategist_review_cycle(
        db_session,
        workspace.id,
        ReviewTrigger(
            kind=ReviewTriggerKind.HUMAN_REQUESTED,
            detail="review the latest workspace state",
        ),
    )

    assert result["needs_decision"] is True
    assert result["reason"] == "open_proposals"
    assert result["conflict"]["open_count"] == 1
    assert result["conflict"]["item_ids"] == [blocking.id]
    assert result["conflict"]["proposals"][0]["item_id"] == blocking.id
    assert result["conflict"]["review_id"] == "rv_workflow_only"
    assert llm_calls == []


# ── 3. supersede=true → cohort rejected, review runs ──────────────────


async def test_human_requested_review_is_enqueued_for_paused_workspace(
    db_session, monkeypatch,
):
    from packages.core import database
    from packages.core.ai.runtime.workspace_task_actions import (
        runtime_workspace_request_strategist_review_action,
    )

    workspace = await _seed_workspace(db_session)
    workspace.status = "paused"
    await db_session.commit()
    enqueued: list[dict] = []

    class _FakeTask:
        @staticmethod
        def apply_async(*args, **kwargs):
            enqueued.append({"args": args, "kwargs": kwargs})
            return SimpleNamespace(id="manual-paused-review")

    @asynccontextmanager
    async def _current_test_session():
        yield db_session

    monkeypatch.setattr(database, "async_session", _current_test_session)
    monkeypatch.setattr(ai_tasks, "run_strategist_review", _FakeTask)

    result = json.loads(await runtime_workspace_request_strategist_review_action(
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        user_id="test-operator",
        params={
            "reason": "What should we do next?",
            "_runtime_envelope_from_context": SimpleNamespace(profile="workspace_operator"),
        },
    ))

    assert result["requested"] is True
    assert result["trigger_kind"] == "human_requested"
    assert result["celery_task_id"] == "manual-paused-review"
    assert len(enqueued) == 1
    assert workspace.status == "paused"


@pytest.mark.parametrize("model_reason", [None, "New work was requested"])
async def test_chat_requested_review_preserves_current_release(
    db_session, monkeypatch, model_reason,
):
    from packages.core import database
    from packages.core.ai.runtime.workspace_task_actions import (
        runtime_workspace_request_strategist_review_action,
    )

    workspace = await _seed_workspace(db_session)
    await db_session.commit()
    enqueued: list[dict] = []

    class _FakeTask:
        @staticmethod
        def apply_async(*args, **kwargs):
            enqueued.append(kwargs)
            return SimpleNamespace(id="new-release-review")

    @asynccontextmanager
    async def _current_test_session():
        yield db_session

    monkeypatch.setattr(database, "async_session", _current_test_session)
    monkeypatch.setattr(ai_tasks, "run_strategist_review", _FakeTask)

    result = json.loads(await runtime_workspace_request_strategist_review_action(
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        user_id="test-operator",
        params={
            "reason": model_reason,
            "_active_user_message_from_context": (
                "Prepare another single, release_id=sim-far-shore-letter; "
                "do not reuse the first song's files."
            ),
            "_runtime_envelope_from_context": SimpleNamespace(profile="workspace_operator"),
        },
    ))

    assert result["requested"] is True
    assert "release_id=sim-far-shore-letter" in result["trigger_detail"]
    assert "release_id=sim-far-shore-letter" in enqueued[0]["kwargs"]["trigger_detail"]


@pytest.mark.parametrize("v2", [False, True])
async def test_paused_manual_review_creates_proposal_without_auto_execution(
    db_session, monkeypatch, v2,
):
    workspace = await _seed_workspace(db_session)
    workspace.status = "paused"
    workspace.heartbeat_enabled = False
    await db_session.commit()
    await set_workspace_test_approval(
        db_session, entity_id=workspace.entity_id, workspace_id=workspace.id,
        actor_id=workspace.entity_id, user_rules=[action_rule("workspace.proposal.task")],
    )
    await _emit(db_session, workspace)
    await _set_flag(db_session, v2)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    _quiet_side_effects(monkeypatch)

    result = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.HUMAN_REQUESTED,
    )

    assert not result.get("skipped")
    assert len(llm_calls) == 1
    assert result["auto_approved"] is False
    tasks = (await db_session.execute(
        select(Task).where(Task.workspace_id == workspace.id)
    )).scalars().all()
    assert len(tasks) == 1
    assert tasks[0].status == "proposed"
    assert workspace.status == "paused"


@pytest.mark.parametrize("kind", [ReviewTriggerKind.SCHEDULED, ReviewTriggerKind.EVENT])
async def test_paused_automatic_review_stops_before_model(db_session, monkeypatch, kind):
    workspace = await _seed_workspace(db_session)
    workspace.status = "paused"
    await db_session.commit()
    await _set_flag(db_session, True)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    result = await _execute_strategist_review_cycle(db_session, workspace.id, kind)
    assert result["skipped"] is True
    assert result["reason"] == "workspace_inactive"
    assert llm_calls == []


async def test_supersede_rejects_open_cohort_then_runs_the_review(
    db_session, monkeypatch,
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from packages.core import database
    from packages.core.ai.runtime.workspace_task_actions import (
        runtime_workspace_request_strategist_review_action,
    )

    # Keep independent committed reads without reusing connections from a
    # different test's event loop through the production module-level pool.
    monkeypatch.setattr(
        database, "async_session",
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    _quiet_side_effects(monkeypatch)
    blocking = await _seed_open_proposal(db_session, workspace, review_id="rv_prev")

    enqueued: list[dict] = []

    class _FakeTask:
        @staticmethod
        def apply_async(*args, **kwargs):
            enqueued.append(kwargs)
            return SimpleNamespace(id="celery-superseded")

    monkeypatch.setattr(ai_tasks, "run_strategist_review", _FakeTask)

    # First call: blocked, nothing enqueued, the model is handed the conflict.
    first = json.loads(await runtime_workspace_request_strategist_review_action(
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        user_id="test-operator",
        params={
            "reason": "New priorities from the owner.",
            "_runtime_envelope_from_context": SimpleNamespace(profile="workspace_operator"),
        },
    ))
    assert first["requested"] is False
    assert first["needs_decision"] is True
    assert first["conflict"]["open_count"] == 1
    assert "supersede=true" in first["next_step"]
    assert enqueued == []

    # Second call, after the user confirmed in chat.
    second = json.loads(await runtime_workspace_request_strategist_review_action(
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        user_id="test-operator",
        params={
            "reason": "New priorities from the owner.", "supersede": True,
            "_runtime_envelope_from_context": SimpleNamespace(profile="workspace_operator"),
        },
    ))
    assert second["requested"] is True
    assert second["trigger_kind"] == ReviewTriggerKind.HUMAN_REQUESTED.value
    assert second["superseded"]["rejected_task_ids"] == [blocking.id]
    assert second["superseded"]["reason_code"] == "SUPERSEDED"
    assert enqueued and enqueued[0]["kwargs"]["trigger_kind"] == (
        ReviewTriggerKind.HUMAN_REQUESTED.value
    )

    await db_session.refresh(blocking)
    assert blocking.status == "cancelled"

    # The rejection is recorded through the normal path with the new code.
    from packages.core.models.workspace_event import WorkspaceEvent
    events = (await db_session.execute(
        select(WorkspaceEvent).where(
            WorkspaceEvent.workspace_id == workspace.id,
            WorkspaceEvent.event_type == et.PROPOSAL_ITEM_REJECTED,
        )
    )).scalars().all()
    assert [e.payload.get("rejection_reason_code") for e in events] == ["SUPERSEDED"]

    # …and the review the tool asked for actually runs and proposes again.
    result = await _execute_strategist_review_cycle(
        db_session,
        workspace.id,
        ReviewTrigger(
            kind=ReviewTriggerKind.HUMAN_REQUESTED, detail="New priorities from the owner.",
        ),
    )
    assert not result.get("needs_decision")
    assert result["task_count"] == 1
    assert llm_calls == [1]
    new_proposals = (await db_session.execute(
        select(Task).where(Task.workspace_id == workspace.id, Task.status == "proposed")
    )).scalars().all()
    assert [t.title for t in new_proposals] == ["Ship the next thing"]


# ── 4. SCHEDULED still suppressed; nothing posted to chat ────────────

async def test_scheduled_review_with_open_proposals_is_suppressed_without_a_chat_notice(
    db_session, monkeypatch,
):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    _quiet_side_effects(monkeypatch)
    await _seed_open_proposal(db_session, workspace, review_id="rv_prev")
    before = [m.id for m in await _chat_lines(db_session, workspace)]

    first = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.SCHEDULED,
    )
    assert first["skipped"] is True
    assert first["reason"] == "open_proposals"
    assert first.get("needs_decision") is None
    assert llm_calls == []

    # An undecided card holds only its own decision: the skipped review
    # does not add a line to Workspace chat, on this tick or the next.
    second = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.SCHEDULED,
    )
    assert second["skipped"] is True
    assert second["reason"] == "open_proposals"
    assert [m.id for m in await _chat_lines(db_session, workspace)] == before


@pytest.mark.parametrize("kind,replies", [
    (ReviewTriggerKind.SCHEDULED, False),
    (ReviewTriggerKind.HUMAN_REQUESTED, True),
])
async def test_review_with_nothing_to_decide_only_answers_the_person_who_asked(
    db_session, monkeypatch, kind, replies,
):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)

    async def fake(system_prompt, user_prompt, **kwargs):
        return SimpleNamespace(content=json.dumps(proposal_with_execution_review({
            "summary": "Everything is on track, nothing needs you right now.",
            "notes": "Considered another recovery pass; the briefing does not justify it.",
            "tasks": [],
        }, user_prompt)))

    monkeypatch.setattr("packages.core.strategist.prompt.runtime_execute_strategist_completion", fake)
    posted = []

    async def capture(workspace, proposal, task_ids, **kwargs):
        posted.append(proposal)

    monkeypatch.setattr(strategist_service, "_post_proposal_chat", capture)

    result = await _execute_strategist_review_cycle(db_session, workspace.id, kind)

    assert result["task_count"] == 0
    assert bool(posted) is replies


# ── 5. legacy bare-string wire payload ───────────────────────────────

def test_legacy_bare_string_from_a_queued_task_is_classified_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="packages.core.strategist.triggers"):
        trigger = ReviewTrigger.from_wire(trigger="user_request: replan the quarter")

    assert trigger.kind is ReviewTriggerKind.HUMAN_REQUESTED
    assert trigger.detail == "user_request: replan the quarter"
    assert any("DEPRECATED" in record.message for record in caplog.records)


def test_new_wire_form_carries_kind_and_detail_without_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="packages.core.strategist.triggers"):
        trigger = ReviewTrigger.from_wire(
            trigger_kind="event", trigger_detail="work batch completed: 01J",
        )

    assert trigger.kind is ReviewTriggerKind.EVENT
    assert trigger.detail == "work batch completed: 01J"
    assert not [r for r in caplog.records if "DEPRECATED" in r.message]
    assert trigger.celery_kwargs() == {
        "trigger_kind": "event", "trigger_detail": "work batch completed: 01J",
    }


def test_unknown_legacy_prose_stays_suppressible():
    # Unrecognised text must never be promoted to "a human is waiting".
    assert classify_legacy_trigger("something nobody wrote down") is ReviewTriggerKind.EVENT


# ── 6/7. SUPERSEDED vocabulary placement ─────────────────────────────

def test_superseded_and_expired_are_valid_but_system_only_reason_codes():
    # Never offered on the operator's reject dialog — they are system
    # outcomes, not a human's stated reason, and no verdict on the proposal.
    for code in ("SUPERSEDED", "EXPIRED"):
        assert code in REASON_CODES
        assert code not in USER_REASON_CODES
    assert LEARNING_EXCLUDED_REASON_CODES == frozenset({"SUPERSEDED", "EXPIRED"})


async def test_superseded_is_excluded_from_the_learning_rejection_distribution(
    db_session,
):
    from packages.core.consolidators.base import SnapshotContext
    from packages.core.consolidators.learning_evidence import LearningEvidenceConsolidator
    from packages.core.review import begin_review, events_in_window

    workspace = await _seed_workspace(db_session)
    for idx, (reason, code) in enumerate((
        ("Too expensive for this quarter", "TOO_EXPENSIVE"),
        ("Wrong direction entirely", "WRONG_DIRECTION"),
        ("Superseded: a newer Strategist review was requested", "SUPERSEDED"),
    )):
        await record_event(
            db_session,
            entity_id=workspace.entity_id,
            workspace_id=workspace.id,
            event_type=et.PROPOSAL_ITEM_REJECTED,
            source_kind="proposal",
            source_id=f"task_{idx}",
            idempotency_key=f"trigger-kind-reject:{workspace.id}:{idx}",
            payload={"rejection_reason": reason, "rejection_reason_code": code},
        )
        await db_session.commit()
        await asyncio.sleep(0.002)

    review = await begin_review(
        db_session,
        entity_id=workspace.entity_id,
        workspace_id=workspace.id,
        trigger=ReviewTriggerKind.SCHEDULED,
    )
    await db_session.commit()
    ctx = SnapshotContext(
        review=review,
        workspace=workspace,
        events=await events_in_window(db_session, review),
    )
    report = await LearningEvidenceConsolidator().run(db_session, ctx)

    distribution = report.metrics["rejection_reason_distribution"]
    # Real feedback is counted…
    assert distribution["Too expensive for this quarter"] == 1
    assert distribution["Wrong direction entirely"] == 1
    # …a superseded cohort is not: it says nothing about the proposal.
    assert not any("Superseded" in key for key in distribution)
    assert "2 rejection(s)" in report.summary



# ── 5. an undecided cohort stops blocking autonomous reviews ─────────

async def _age(db, task: Task, hours: int) -> None:
    from datetime import datetime, timedelta, timezone

    task.created_at = datetime.now(timezone.utc) - timedelta(hours=hours)
    await db.commit()


async def test_stale_cohort_is_replaced_once_and_not_counted_as_rejected(db_session, monkeypatch):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    _quiet_side_effects(monkeypatch)
    stale = await _seed_open_proposal(db_session, workspace, review_id="rv_stale")
    await _age(db_session, stale, 80)

    result = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.SCHEDULED,
    )

    assert result["task_count"] == 1 and llm_calls == [1]
    await db_session.refresh(stale)
    assert stale.status == "cancelled"
    assert stale.details["rejection_reason_code"] == "SUPERSEDED"

    # The replacement is a fresh cohort: the next tick waits for a decision.
    again = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.SCHEDULED,
    )
    assert again["skipped"] is True and again["reason"] == "open_proposals"
    assert llm_calls == [1]


async def test_stale_cohort_kept_when_review_has_nothing_new_and_not_rereviewed(
    db_session, monkeypatch,
):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    llm_calls: list[int] = []

    async def empty(system_prompt, user_prompt, **kwargs):
        llm_calls.append(1)
        return SimpleNamespace(content=json.dumps(proposal_with_execution_review(
            {"summary": "Nothing new beyond the open proposal.", "tasks": []}, user_prompt,
        )))

    monkeypatch.setattr("packages.core.strategist.prompt.runtime_execute_strategist_completion", empty)
    _quiet_side_effects(monkeypatch)
    stale = await _seed_open_proposal(db_session, workspace, review_id="rv_stale")
    await _age(db_session, stale, 80)

    first = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.SCHEDULED,
    )
    assert first["skipped"] is True and first["stale_cohort_kept"] is True
    await db_session.refresh(stale)
    assert stale.status == "proposed"

    # One model call per window, however often the schedule ticks.
    second = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.SCHEDULED,
    )
    assert second["skipped"] is True and second["reason"] == "open_proposals"
    assert llm_calls == [1]


async def test_unanswered_cohort_expires_and_the_review_runs(db_session, monkeypatch):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    llm_calls: list[int] = []
    _install_llm(monkeypatch, llm_calls)
    _quiet_side_effects(monkeypatch)
    expired = await _seed_open_proposal(db_session, workspace, review_id="rv_old")
    await _age(db_session, expired, 130)

    result = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTriggerKind.SCHEDULED,
    )

    assert result["task_count"] == 1 and llm_calls == [1]
    await db_session.refresh(expired)
    assert expired.status == "cancelled"
    assert expired.details["rejection_reason_code"] == "EXPIRED"


# ── a watch finding ─────────────────────────────────────────────────────


async def _seed_watch(db, workspace: Workspace) -> str:
    from packages.core.attention.wake import FLAG
    from packages.core.models.attention import AttentionItem
    from packages.core.services import feature_flags

    await feature_flags.seed_known_flags(db)
    await feature_flags.set_override(
        db, key=FLAG, scope="tenant", scope_id=workspace.entity_id, enabled=True,
        set_by_admin_id=None, set_reason="test",
    )
    item_id = generate_ulid()
    db.add(AttentionItem(
        id=item_id, entity_id=workspace.entity_id, workspace_id=workspace.id, kind="work_overdue",
        source="work_overdue", subject_type="task", subject_id=generate_ulid(),
        fingerprint=f"work_overdue:{workspace.id}:{item_id}", urgency="act_today", title="Overdue: budget",
        opened_at=datetime.now(timezone.utc),
    ))
    await db.commit()
    return item_id


def _install_watch_llm(monkeypatch, item_id: str, seen: list[str]):
    async def fake(system_prompt, user_prompt, **kwargs):
        seen.append(user_prompt)
        payload = {**_ONE_TASK, "report": {"body": "The budget is a day late.", "attention_item_ids": [item_id]}}
        return SimpleNamespace(content=json.dumps(proposal_with_execution_review(payload, user_prompt)))

    monkeypatch.setattr("packages.core.strategist.prompt.runtime_execute_strategist_completion", fake)


async def test_a_watch_finding_is_told_while_a_decision_is_open_and_adds_no_work(db_session, monkeypatch):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    item_id = await _seed_watch(db_session, workspace)
    seen: list[str] = []
    _install_watch_llm(monkeypatch, item_id, seen)
    _quiet_side_effects(monkeypatch)
    blocking = await _seed_open_proposal(db_session, workspace, review_id="rv_prev")

    await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTrigger(kind=ReviewTriggerKind.WATCH, detail="Overdue: budget"),
    )

    assert len(seen) == 1 and "Overdue: budget" in seen[0]
    tasks = (await db_session.execute(select(Task).where(Task.workspace_id == workspace.id))).scalars().all()
    assert [task.id for task in tasks] == [blocking.id]
    assert blocking.status == "proposed"
    assert [line.content for line in await _chat_lines(db_session, workspace)] == ["The budget is a day late."]


async def test_a_scheduled_review_still_waits_for_an_open_decision(db_session, monkeypatch):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    item_id = await _seed_watch(db_session, workspace)
    seen: list[str] = []
    _install_watch_llm(monkeypatch, item_id, seen)
    _quiet_side_effects(monkeypatch)
    await _seed_open_proposal(db_session, workspace, review_id="rv_prev")

    result = await _execute_strategist_review_cycle(
        db_session, workspace.id, ReviewTrigger(kind=ReviewTriggerKind.SCHEDULED),
    )

    assert result["reason"] == "open_proposals"
    assert seen == []


@pytest.mark.parametrize("kind,shown", [
    (ReviewTriggerKind.HUMAN_REQUESTED, True),
    (ReviewTriggerKind.SCHEDULED, False),
    (ReviewTriggerKind.WATCH, False),
])
async def test_only_a_person_waiting_sees_review_progress(db_session, monkeypatch, kind, shown):
    workspace = await _seed_workspace(db_session)
    await _emit(db_session, workspace)
    await _set_flag(db_session, True)
    _install_llm(monkeypatch, [])
    _quiet_side_effects(monkeypatch)

    await _execute_strategist_review_cycle(db_session, workspace.id, ReviewTrigger(kind=kind))

    progress = (await db_session.execute(
        select(Message).join(Conversation, Conversation.id == Message.conversation_id).where(
            Conversation.workspace_id == workspace.id, Message.message_kind == "strategist_activity",
        )
    )).scalars().all()
    assert bool(progress) is shown
