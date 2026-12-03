"""M1 wave 3 — ledger adapters wiring existing execution paths into workspace_events.

Covers:
* task status transitions through the unified state machine entry point
  (root/causation correlation, workspace-only scope, idempotent replay)
* approval lifecycle events (requested / granted / denied / consumed)
* goal measurement events (measured / pace change / achieved)
* strategist proposal item decisions (approved / rejected)
* adapter failure safety — a broken ledger never breaks the host flow
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from packages.core.ledger import event_types as et
from packages.core.models.base import generate_ulid
from packages.core.models.product_growth import ProductGrowthEvent
from packages.core.models.task import Task
from packages.core.models.user import User
from packages.core.models.workspace import Agent, AgentSubscription, Workspace
from packages.core.models.workspace_event import WorkspaceEvent
from packages.core.ledger.adapters import record_workflow_run_status
from packages.core.services.task_state_machine import apply_task_status_transition


def _mk_workspace(db, *, entity_id: str | None = None) -> Workspace:
    ws = Workspace(
        id=generate_ulid(),
        entity_id=entity_id or generate_ulid(),
        name="Ledger Adapter WS",
        status="active",
    )
    db.add(ws)
    return ws


def _mk_task(db, ws: Workspace | None, *, entity_id: str | None = None,
             status: str = "pending", details: dict | None = None) -> Task:
    task = Task(
        id=generate_ulid(),
        entity_id=(ws.entity_id if ws else entity_id) or generate_ulid(),
        workspace_id=ws.id if ws else None,
        title="ledger adapter task",
        status=status,
        details=details or {},
    )
    db.add(task)
    return task


async def _events(db, *, entity_id: str, event_type: str | None = None) -> list[WorkspaceEvent]:
    stmt = select(WorkspaceEvent).where(WorkspaceEvent.entity_id == entity_id)
    if event_type:
        stmt = stmt.where(WorkspaceEvent.event_type == event_type)
    stmt = stmt.order_by(WorkspaceEvent.id.asc())
    return list((await db.execute(stmt)).scalars().all())


# ── Task transitions ───────────────────────────────────────────────

async def test_task_transition_emits_started_and_completed_with_batch_root(db_session):
    ws = _mk_workspace(db_session)
    task = _mk_task(
        db_session, ws,
        details={"workspace_work_batch_id": "batch_1", "strategist_review_id": "rv_1"},
    )
    await db_session.flush()

    await apply_task_status_transition(task, "in_progress", db=db_session)
    await apply_task_status_transition(task, "completed", db=db_session)

    started = await _events(db_session, entity_id=ws.entity_id, event_type=et.EXECUTION_STARTED)
    completed = await _events(db_session, entity_id=ws.entity_id, event_type=et.EXECUTION_COMPLETED)
    assert len(started) == 1 and len(completed) == 1

    for row in (started[0], completed[0]):
        assert row.workspace_id == ws.id
        assert row.source_kind == "task"
        assert row.source_id == task.id
        assert row.root_execution_id == "batch_1"     # cohort batch honored
        assert row.causation_id == "rv_1"             # strategist review
        assert row.actor_kind == "system"
    assert started[0].status == "in_progress"
    assert completed[0].status == "completed"


async def test_task_transition_self_root_fallback_and_actor_threading(db_session):
    ws = _mk_workspace(db_session)
    task = _mk_task(db_session, ws)  # no batch / review details
    await db_session.flush()

    await apply_task_status_transition(
        task, "in_progress", db=db_session, actor_kind="user", actor_id="user_9",
    )

    [row] = await _events(db_session, entity_id=ws.entity_id, event_type=et.EXECUTION_STARTED)
    assert row.root_execution_id == task.id          # self-root fallback
    assert row.causation_id is None
    assert row.actor_kind == "user"
    assert row.actor_id == "user_9"


async def test_entity_level_task_without_workspace_writes_nothing(db_session):
    entity_id = generate_ulid()
    task = _mk_task(db_session, None, entity_id=entity_id)
    await db_session.flush()

    await apply_task_status_transition(task, "in_progress", db=db_session)
    await apply_task_status_transition(task, "completed", db=db_session)

    assert task.status == "completed"
    assert await _events(db_session, entity_id=entity_id) == []


@pytest.mark.parametrize(
    ("trigger_source", "trigger_data", "started_by", "expected_causation"),
    [
        ("manual", {}, "user_1", None),
        ("workspace_chat", {}, "user_1", None),
        ("schedule", {"scheduled_job_id": "job_1"}, None, "job_1"),
        ("workspace_event", {}, "user_1", "synthetic"),
        ("webhook", {}, "user_1", "synthetic"),
        ("manual", {"parent_run_id": "parent_1"}, "user_1", "parent_1"),
    ],
)
async def test_workflow_completion_marks_every_automated_origin_as_caused(
    db_session,
    trigger_source,
    trigger_data,
    started_by,
    expected_causation,
):
    ws = _mk_workspace(db_session)
    run = SimpleNamespace(
        id=generate_ulid(),
        entity_id=ws.entity_id,
        workspace_id=ws.id,
        binding_id="binding_1",
        workflow_id="workflow_1",
        trigger_source=trigger_source,
        trigger_data=trigger_data,
        started_by=started_by,
        status="completed",
        error=None,
    )

    await record_workflow_run_status(db_session, run)

    [event] = await _events(
        db_session,
        entity_id=ws.entity_id,
        event_type=et.WORKFLOW_RUN_COMPLETED,
    )
    if expected_causation == "synthetic":
        assert event.causation_id is not None
        assert trigger_source in event.causation_id
    else:
        assert event.causation_id == expected_causation


async def test_reapplied_terminal_transition_is_idempotent(db_session):
    ws = _mk_workspace(db_session)
    task = _mk_task(db_session, ws)
    await db_session.flush()

    await apply_task_status_transition(task, "in_progress", db=db_session)
    await apply_task_status_transition(task, "completed", db=db_session)
    # Reopen + re-run + re-complete (manual retry path).
    await apply_task_status_transition(task, "pending", db=db_session)
    await apply_task_status_transition(task, "in_progress", db=db_session)
    await apply_task_status_transition(task, "completed", db=db_session)

    assert len(await _events(db_session, entity_id=ws.entity_id, event_type=et.EXECUTION_COMPLETED)) == 1
    # execution_started is attempt-free by design: first start wins.
    assert len(await _events(db_session, entity_id=ws.entity_id, event_type=et.EXECUTION_STARTED)) == 1


async def test_proposed_status_transition_emits_no_execution_event(db_session):
    ws = _mk_workspace(db_session)
    task = _mk_task(db_session, ws, status="created")
    await db_session.flush()

    await apply_task_status_transition(task, "proposed", db=db_session)

    assert await _events(db_session, entity_id=ws.entity_id) == []


# ── Approvals ──────────────────────────────────────────────────────

async def test_approval_lifecycle_events(db_session):
    from packages.core.governance.approvals import (
        ApprovalOrigin, ApprovalSubject, consume_approval,
        deny_approval, grant_approval, mint_approval_request,
    )

    ws = _mk_workspace(db_session)
    await db_session.flush()
    db_session.add_all([
        User(
            id="user_1",
            entity_id=ws.entity_id,
            email="ledger-user-1@example.com",
            password_hash="x",
            role="owner",
        ),
        User(
            id="user_2",
            entity_id=ws.entity_id,
            email="ledger-user-2@example.com",
            password_hash="x",
            role="owner",
        ),
    ])
    await db_session.flush()
    step_id = generate_ulid()
    subject = ApprovalSubject(
        entity_id=ws.entity_id, action_key="email.send", workspace_id=ws.id,
    )
    req = await mint_approval_request(
        db_session, subject=subject,
        origin=ApprovalOrigin(kind="step", step_id=step_id),
    )

    [requested] = await _events(db_session, entity_id=ws.entity_id, event_type=et.APPROVAL_REQUESTED)
    assert requested.source_kind == "approval"
    assert requested.source_id == req.id
    assert requested.causation_id == step_id
    assert requested.actor_kind == "system"

    await grant_approval(db_session, req, by_user_id="user_1", via="chat_card")
    [granted] = await _events(db_session, entity_id=ws.entity_id, event_type=et.APPROVAL_GRANTED)
    assert granted.actor_kind == "user"
    assert granted.actor_id == "user_1"
    assert granted.status == "granted"

    await consume_approval(db_session, req)
    [consumed] = await _events(db_session, entity_id=ws.entity_id, event_type=et.APPROVAL_CONSUMED)
    assert consumed.status == "consumed"

    # A second request on another step gets denied.
    req2 = await mint_approval_request(
        db_session, subject=subject,
        origin=ApprovalOrigin(kind="step", step_id=generate_ulid()),
    )
    await deny_approval(db_session, req2, by_user_id="user_2", via="chat_card", reason="too risky")
    [denied] = await _events(db_session, entity_id=ws.entity_id, event_type=et.APPROVAL_DENIED)
    assert denied.source_id == req2.id
    assert denied.actor_id == "user_2"


async def test_entity_only_approval_writes_no_event(db_session):
    from packages.core.governance.approvals import (
        ApprovalOrigin, ApprovalSubject, mint_approval_request,
    )

    entity_id = generate_ulid()
    await mint_approval_request(
        db_session,
        subject=ApprovalSubject(entity_id=entity_id, action_key="email.send"),
        origin=ApprovalOrigin(kind="step", step_id=generate_ulid()),
    )
    assert await _events(db_session, entity_id=entity_id) == []


# ── Goals ──────────────────────────────────────────────────────────

async def test_goal_measurement_and_achievement_events(db_session):
    from packages.core.models.goal import Goal
    from packages.core.goals.service import record_measurement

    ws = _mk_workspace(db_session)
    goal = Goal(
        id=generate_ulid(),
        entity_id=ws.entity_id,
        workspace_id=ws.id,
        title="Followers",
        metric_key="followers",
        target_value=Decimal("10"),
        baseline_value=Decimal("0"),
        status="active",
    )
    db_session.add(goal)
    await db_session.flush()

    t1 = datetime(2026, 7, 20, 8, 0, tzinfo=timezone.utc)
    await record_measurement(db_session, goal, value=5, source="manual", measured_at=t1)

    measured = await _events(db_session, entity_id=ws.entity_id, event_type=et.GOAL_MEASURED)
    assert len(measured) == 1
    assert measured[0].source_kind == "goal"
    assert measured[0].source_id == goal.id
    assert measured[0].goal_refs == [goal.id]
    assert measured[0].payload == {"value": 5, "source": "manual"}
    assert measured[0].status is None
    assert await _events(db_session, entity_id=ws.entity_id, event_type=et.GOAL_ACHIEVED) == []

    t2 = datetime(2026, 7, 21, 8, 0, tzinfo=timezone.utc)
    await record_measurement(db_session, goal, value=10, source="manual", measured_at=t2)

    assert len(await _events(db_session, entity_id=ws.entity_id, event_type=et.GOAL_MEASURED)) == 2
    [achieved] = await _events(db_session, entity_id=ws.entity_id, event_type=et.GOAL_ACHIEVED)
    assert achieved.payload == {"value": 10}
    pace_changes = await _events(db_session, entity_id=ws.entity_id, event_type=et.GOAL_PACE_CHANGED)
    assert pace_changes and pace_changes[-1].payload["new_pace"] == "achieved"


async def test_goal_measurement_event_preserves_exact_decimal_value(db_session):
    from packages.core.goals.service import record_measurement
    from packages.core.models.goal import Goal

    ws = _mk_workspace(db_session)
    goal = Goal(
        id=generate_ulid(),
        entity_id=ws.entity_id,
        workspace_id=ws.id,
        title="Exact revenue units",
        metric_key="revenue_units",
        target_value=Decimal("9999999999999999.9999"),
        baseline_value=Decimal("0"),
        status="active",
    )
    db_session.add(goal)
    await db_session.flush()

    measured_at = datetime(2026, 7, 22, 8, 0, tzinfo=timezone.utc)
    value = Decimal("9007199254740992.0001")
    await record_measurement(
        db_session,
        goal,
        value=value,
        source="manual",
        measured_at=measured_at,
    )

    [event] = await _events(
        db_session,
        entity_id=ws.entity_id,
        event_type=et.GOAL_MEASURED,
    )
    assert event.payload == {"value": "9007199254740992.0001", "source": "manual"}


# ── Strategist proposals ───────────────────────────────────────────

async def test_approve_proposal_emits_item_approved_with_batch_root(db_session):
    from packages.core.strategist import service as strategist_service

    ws = _mk_workspace(db_session)
    review_id = "rv_ledger_approve"
    agent = Agent(
        id=generate_ulid(), entity_id=ws.entity_id, name="Ledger Agent", status="active",
    )
    subscription = AgentSubscription(
        id=generate_ulid(), entity_id=ws.entity_id, workspace_id=ws.id,
        agent_id=agent.id, service_key="ops", status="active",
    )
    db_session.add_all([agent, subscription])
    tasks = [
        _mk_task(db_session, ws, status="proposed", details={"strategist_review_id": review_id})
        for _ in range(2)
    ]
    for task in tasks:
        task.owner_service_key = subscription.service_key
        task.owner_subscription_id = subscription.id
    await db_session.commit()

    from tests.approval_settings_test_utils import initialize_test_task_proposal

    await initialize_test_task_proposal(db_session, ws, review_id=review_id, actor_id="user_1")
    moved = await strategist_service.approve_proposal(
        db_session, entity_id=ws.entity_id, review_id=review_id, actor_id="user_1",
    )
    assert set(moved) == {t.id for t in tasks}

    approved = await _events(db_session, entity_id=ws.entity_id, event_type=et.PROPOSAL_ITEM_APPROVED)
    assert {row.source_id for row in approved} == {t.id for t in tasks}
    batch_id = tasks[0].details.get("workspace_work_batch_id")
    assert batch_id
    for row in approved:
        assert row.causation_id == review_id
        assert row.root_execution_id == batch_id
        assert row.actor_kind == "user"
        assert row.actor_id == "user_1"

    # The status flip to in_progress also produced execution_started facts
    # rooted at the SAME work batch (details applied before the transition).
    started = await _events(db_session, entity_id=ws.entity_id, event_type=et.EXECUTION_STARTED)
    assert {row.source_id for row in started} == {t.id for t in tasks}
    for row in started:
        assert row.root_execution_id == batch_id
        assert row.causation_id == review_id


async def test_reject_proposal_emits_item_rejected_with_reason(db_session):
    from packages.core.strategist import service as strategist_service

    ws = _mk_workspace(db_session)
    review_id = "rv_ledger_reject"
    task = _mk_task(db_session, ws, status="proposed", details={"strategist_review_id": review_id})
    await db_session.commit()

    cancelled = await strategist_service.reject_proposal(
        db_session, entity_id=ws.entity_id, review_id=review_id,
        reason="not now", actor_id="user_2",
    )
    assert cancelled == [task.id]

    [rejected] = await _events(db_session, entity_id=ws.entity_id, event_type=et.PROPOSAL_ITEM_REJECTED)
    assert rejected.source_id == task.id
    assert rejected.causation_id == review_id
    assert rejected.payload["rejection_reason"] == "not now"
    assert rejected.actor_id == "user_2"
    # proposed → cancelled is also an execution fact.
    [cancelled_event] = await _events(db_session, entity_id=ws.entity_id, event_type=et.EXECUTION_CANCELLED)
    assert cancelled_event.source_id == task.id


# ── Automation milestone activity ──────────────────────────────────

async def test_automation_growth_milestones_survive_job_delete(db_session):
    from packages.core.constants.analytics import ProductGrowthMilestone
    from packages.core.ledger.adapters import record_automation_run_finished
    from packages.core.services.scheduler_service import (
        create_scheduled_job,
        delete_scheduled_job,
    )

    ws = _mk_workspace(db_session)
    user = User(
        id=generate_ulid(),
        entity_id=ws.entity_id,
        email=f"automation-growth-{generate_ulid()}@example.com",
        password_hash="not-used",
        role="owner",
    )
    db_session.add(user)
    await db_session.flush()

    job = await create_scheduled_job(
        db_session,
        ws.entity_id,
        f"growth-history:{generate_ulid()}",
        "Growth history",
        workspace_id=ws.id,
        user_id=user.id,
    )
    run_id = generate_ulid()
    await record_automation_run_finished(
        db_session,
        job,
        run_id=run_id,
        status="completed",
    )
    await record_automation_run_finished(
        db_session,
        job,
        run_id=run_id,
        status="completed",
    )

    events = list((await db_session.execute(
        select(ProductGrowthEvent)
        .where(ProductGrowthEvent.user_id == user.id)
        .order_by(ProductGrowthEvent.occurred_at)
    )).scalars().all())
    assert [event.milestone for event in events] == [
        ProductGrowthMilestone.AUTOMATION_CREATED.value,
        ProductGrowthMilestone.AUTOMATION_SUCCEEDED.value,
    ]
    assert [(event.source_kind, event.source_id) for event in events] == [
        ("scheduled_job", job.id),
        ("scheduled_job_run", run_id),
    ]

    assert await delete_scheduled_job(db_session, job.id, ws.entity_id) is True
    remaining = list((await db_session.execute(
        select(ProductGrowthEvent).where(ProductGrowthEvent.user_id == user.id)
    )).scalars().all())
    assert len(remaining) == 2


async def test_product_growth_failure_rolls_back_only_its_savepoint(
    db_session,
    monkeypatch,
):
    from packages.core.ledger.adapters import record_automation_run_finished
    from packages.core.services import product_growth

    ws = _mk_workspace(db_session)
    await db_session.flush()
    job = SimpleNamespace(
        id=generate_ulid(),
        job_id=f"savepoint-growth:{generate_ulid()}",
        entity_id=ws.entity_id,
        workspace_id=ws.id,
        user_id=generate_ulid(),
        execution_target={},
    )

    async def abort_statement(db, **_kwargs):
        await db.execute(text("SELECT * FROM missing_product_growth_relation"))

    monkeypatch.setattr(
        product_growth,
        "record_product_growth_milestone",
        abort_statement,
    )
    run_id = generate_ulid()
    await record_automation_run_finished(
        db_session,
        job,
        run_id=run_id,
        status="completed",
    )

    # The host transaction remains usable and the canonical Workspace ledger
    # fact still records even though optional product analytics failed.
    await db_session.flush()
    [event] = await _events(
        db_session,
        entity_id=ws.entity_id,
        event_type=et.AUTOMATION_RUN_COMPLETED,
    )
    assert event.run_id == run_id


# ── Automation period key (pure mapping) ───────────────────────────

def test_automation_period_key_daily_vs_hourly():
    from packages.core.ledger.adapters import automation_period_key

    now = datetime(2026, 7, 24, 15, 30, tzinfo=timezone.utc)
    hourly_job = SimpleNamespace(schedule_kind="every", every_seconds=3600)
    daily_job = SimpleNamespace(schedule_kind="every", every_seconds=86400)
    cron_job = SimpleNamespace(schedule_kind="cron", every_seconds=None)

    assert automation_period_key(hourly_job, now) == "2026-07-24T15"
    assert automation_period_key(daily_job, now) == "2026-07-24"
    assert automation_period_key(cron_job, now) == "2026-07-24"


# ── Failure safety ─────────────────────────────────────────────────

async def test_ledger_failure_never_breaks_the_transition(db_session, monkeypatch):
    ws = _mk_workspace(db_session)
    task = _mk_task(db_session, ws)
    await db_session.flush()

    async def _boom(*args, **kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr("packages.core.ledger.adapters.record_event", _boom)

    transition = await apply_task_status_transition(task, "in_progress", db=db_session)

    assert transition.new_status == "in_progress"
    assert task.status == "in_progress"
    assert task.started_at is not None
    assert await _events(db_session, entity_id=ws.entity_id) == []
    # The session is still usable after the swallowed failure.
    await db_session.flush()


# ── Workflow run lifecycle ─────────────────────────────────────────

def _wf_run(ws, **fields):
    base = dict(
        id=generate_ulid(), entity_id=ws.entity_id, workspace_id=ws.id, binding_id="binding_1",
        workflow_id="workflow_1", trigger_source="manual", trigger_data={}, started_by="user_1",
        status="running", error=None, execution_mode="live", test_run_id=None, execution_trace=[],
        current_step_id=None,
    )
    return SimpleNamespace(**{**base, **fields})


async def test_a_run_is_recorded_started_once_and_cancelled(db_session):
    # Catches: automation-health counting 0 dispatched runs, or a cancelled run leaving no event.
    from packages.core.ledger.adapters import record_workflow_run_started

    ws = _mk_workspace(db_session)
    run = _wf_run(ws)
    first = await record_workflow_run_started(db_session, run)
    again = await record_workflow_run_started(db_session, run)
    run.status = "cancelled"
    cancelled = await record_workflow_run_status(db_session, run)

    assert first is not None and again is None and cancelled is not None
    assert [e.event_type for e in await _events(db_session, entity_id=ws.entity_id)] == [
        et.WORKFLOW_RUN_STARTED, et.WORKFLOW_RUN_CANCELLED,
    ]


async def test_each_pause_of_a_run_is_its_own_event_and_a_repeat_is_not(db_session):
    # Catches: a run's second wait (or a manual pause after a wait) leaving no paused event.
    ws = _mk_workspace(db_session)
    run = _wf_run(ws, status="paused", execution_trace=[{"node_id": "review", "status": "paused"}])
    assert await record_workflow_run_status(db_session, run) is not None
    assert await record_workflow_run_status(db_session, run) is None
    run.execution_trace = [*run.execution_trace, {"node_id": "review", "status": "running"},
                           {"node_id": "approve", "status": "paused"}]
    assert await record_workflow_run_status(db_session, run) is not None
    run.trigger_data = {"_workflow_run_control": {"state": "manual_paused", "paused_at": "2026-11-24T10:00:00"}}
    assert await record_workflow_run_status(db_session, run) is not None
    assert await record_workflow_run_status(db_session, run) is None
    assert len(await _events(db_session, entity_id=ws.entity_id, event_type=et.WORKFLOW_RUN_PAUSED)) == 3


async def test_a_wait_rechecked_on_a_timer_is_one_pause_until_the_step_moves_on(db_session):
    # Catches: a media/foreach/sub-workflow wait recording (and later webhooking) a pause per recheck,
    # or a later pause of the same step after it moved on being taken for that wait.
    ws = _mk_workspace(db_session)
    trace = [{"node_id": "clip", "status": "running"}, {"node_id": "clip", "status": "paused"}]
    run = _wf_run(ws, status="paused", current_step_id="clip", execution_trace=list(trace))
    assert await record_workflow_run_status(db_session, run) is not None
    for _check in range(3):
        trace += [{"node_id": "clip", "status": "running"}, {"node_id": "clip", "status": "paused"}]
        run.execution_trace = list(trace)
        assert await record_workflow_run_status(db_session, run) is None
    # The clip finished, the run went on and came back to the same step (a loop).
    trace += [{"node_id": "clip", "status": "completed"}, {"node_id": "check", "status": "completed"},
              {"node_id": "clip", "status": "running"}, {"node_id": "clip", "status": "paused"}]
    run.execution_trace = list(trace)
    assert await record_workflow_run_status(db_session, run) is not None
    assert len(await _events(db_session, entity_id=ws.entity_id, event_type=et.WORKFLOW_RUN_PAUSED)) == 2


async def test_test_runs_and_test_workspaces_are_not_recorded(db_session):
    # Catches: test runs counted by automation-health and the run health the rollout gates on.
    from packages.core.ledger.adapters import record_workflow_run_started

    ws = _mk_workspace(db_session)
    test_ws = _mk_workspace(db_session)
    test_ws.kind = "test"
    await db_session.flush()
    assert await record_workflow_run_started(db_session, _wf_run(ws, execution_mode="test")) is None
    assert await record_workflow_run_status(db_session, _wf_run(ws, status="failed", test_run_id="tr_1")) is None
    assert await record_workflow_run_status(db_session, _wf_run(test_ws, status="completed")) is None
    assert await _events(db_session, entity_id=ws.entity_id) == []
    assert await _events(db_session, entity_id=test_ws.entity_id) == []


async def _hook(db, ws, events):
    from packages.core.models.webhook import WebhookEndpoint

    db.add(WebhookEndpoint(
        id=generate_ulid(), entity_id=ws.entity_id, url="https://hooks.example.com/x", secret="s",
        events=events, workspace_ids=[ws.id], enabled=True, consecutive_failures=0,
    ))
    await db.flush()


async def _facts(db, entity_id):
    from packages.core.models.event import EventLog

    return (await db.execute(select(EventLog).where(
        EventLog.entity_id == entity_id, EventLog.source == "webhook_fact",
    ).order_by(EventLog.created_at, EventLog.id))).scalars().all()


async def test_run_events_reach_a_subscribed_endpoint_once_per_fact(db_session):
    # Catches: a terminal redelivery sending the same webhook twice, a second pause not sent,
    # facts written for nobody (EventLog growth), or test runs announced.
    ws = _mk_workspace(db_session)
    assert await record_workflow_run_status(db_session, _wf_run(ws, status="failed", error="boom")) is not None
    assert await _facts(db_session, ws.entity_id) == []

    await _hook(db_session, ws, ["workflow_run.completed", "workflow_run.paused"])
    run = _wf_run(ws, status="completed", completed_at=None, started_at=None)
    await record_workflow_run_status(db_session, run)
    await record_workflow_run_status(db_session, run)
    paused = _wf_run(ws, status="paused", execution_trace=[{"node_id": "a", "status": "paused"}])
    await record_workflow_run_status(db_session, paused)
    paused.execution_trace += [{"node_id": "a", "status": "completed"}, {"node_id": "b", "status": "paused"}]
    await record_workflow_run_status(db_session, paused)
    await record_workflow_run_status(db_session, _wf_run(ws, status="completed", execution_mode="test"))

    facts = await _facts(db_session, ws.entity_id)
    assert [fact.event_type for fact in facts] == ["workflow_run.completed", "workflow_run.paused", "workflow_run.paused"]
    assert facts[0].payload["run_id"] == run.id and "cost_usd" not in facts[0].payload
    assert facts[0].external_delivery_status == "pending" and facts[0].workspace_id == ws.id


async def test_approval_events_are_sent_as_requested_and_resolved(db_session):
    # Catches: a decision sent without its outcome, or a test Workspace's approval announced.
    from packages.core.ledger.adapters import record_approval_event

    ws = _mk_workspace(db_session)
    test_ws = _mk_workspace(db_session, entity_id=ws.entity_id)
    test_ws.kind = "test"
    await _hook(db_session, ws, ["approval.requested", "approval.resolved"])
    await _hook(db_session, test_ws, ["approval.requested"])

    def _request(workspace):
        return SimpleNamespace(
            id=generate_ulid(), entity_id=ws.entity_id, workspace_id=workspace.id, status="pending",
            action_key="publish", capability_id=None, matched_rule=None, origin_kind="workflow",
            origin_step_id=None, origin_task_id=None, decided_by_user_id=None, hitl_type="approval", context={},
        )

    request = _request(ws)
    await record_approval_event(db_session, request, et.APPROVAL_REQUESTED)
    request.status = "approved"
    await record_approval_event(db_session, request, et.APPROVAL_GRANTED, actor_id="user_1")
    await record_approval_event(db_session, _request(test_ws), et.APPROVAL_REQUESTED)

    facts = await _facts(db_session, ws.entity_id)
    assert [(f.event_type, f.payload.get("decision")) for f in facts] == [
        ("approval.requested", None), ("approval.resolved", "approved"),
    ]
    assert facts[1].payload["request_id"] == request.id and "action_key" not in facts[1].payload


async def test_a_test_approval_decided_later_outside_the_test_is_never_sent(db_session):
    # Catches: approval.resolved sent for test work when a person decides after the test scope
    # ended (approval.requested was suppressed by the scope, so the receiver saw half a story, S3):
    # a test chat in a normal Workspace, a test run named by the approval, a test run behind its Task.
    from packages.core.ledger.adapters import record_approval_event
    from packages.core.models.task import Conversation
    from packages.core.models.workflow import WorkflowRun

    ws = _mk_workspace(db_session)
    await _hook(db_session, ws, ["approval.requested", "approval.resolved"])
    chat = Conversation(id=generate_ulid(), entity_id=ws.entity_id, workspace_id=ws.id,
                        meta={"test_attempt_id": "att_1", "test_run_id": "tr_1"})
    test_run = WorkflowRun(id=generate_ulid(), entity_id=ws.entity_id, workspace_id=ws.id, workflow_id=generate_ulid(),
                           status="paused", execution_mode="test", test_run_id="tr_1")
    task = _mk_task(db_session, ws, details={"workflow_run_id": test_run.id})
    db_session.add_all([chat, test_run])
    await db_session.flush()

    def _request(**origin):
        return SimpleNamespace(**{
            "id": generate_ulid(), "entity_id": ws.entity_id, "workspace_id": ws.id, "status": "approved",
            "action_key": "publish", "capability_id": None, "matched_rule": None, "origin_kind": "chat",
            "origin_step_id": None, "origin_task_id": None, "origin_conversation_id": None,
            "decided_by_user_id": None, "hitl_type": "approval", "context": {}, **origin,
        })

    for request in (
        _request(origin_conversation_id=chat.id),
        _request(origin_kind="workflow", context={"operation_id": f"runtime:workflow:{test_run.id}:call:c1"}),
        _request(origin_kind="task", origin_task_id=task.id),
    ):
        await record_approval_event(db_session, request, et.APPROVAL_GRANTED, actor_id="user_1")
    assert await _facts(db_session, ws.entity_id) == []

    live = _request(origin_kind="task", origin_task_id=_mk_task(db_session, ws).id)
    await db_session.flush()
    await record_approval_event(db_session, live, et.APPROVAL_GRANTED, actor_id="user_1")
    assert [f.payload["request_id"] for f in await _facts(db_session, ws.entity_id)] == [live.id]


async def test_a_run_event_goes_out_without_credits_when_they_are_unknown(db_session, monkeypatch):
    # Catches: OSS (credits not tracked) reporting 0 credits, or a failing usage summary
    # dropping the event or leaving the caller's transaction aborted.
    from packages.core.models.workflow import WorkflowRun
    from packages.core.services import workflow_run_usage

    ws = _mk_workspace(db_session)
    await _hook(db_session, ws, ["workflow_run.completed", "workflow_run.failed"])
    summaries = []

    async def broken_summary(db, run):
        summaries.append(run.id)
        await db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(workflow_run_usage, "compute_run_usage_summary", broken_summary)

    def _run(status):
        return WorkflowRun(id=generate_ulid(), entity_id=ws.entity_id, workspace_id=ws.id,
                           workflow_id=generate_ulid(), status=status)

    monkeypatch.setenv("DEPLOYMENT_MODE", "selfhost")
    oss = _run("completed")
    assert await record_workflow_run_status(db_session, oss) is not None
    assert summaries == []

    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    cloud = _run("failed")
    assert await record_workflow_run_status(db_session, cloud) is not None
    assert summaries == [cloud.id]

    assert (await db_session.execute(text("SELECT 1"))).scalar() == 1
    facts = await _facts(db_session, ws.entity_id)
    assert [(f.payload["run_id"], f.payload["credits_total"]) for f in facts] == [(oss.id, None), (cloud.id, None)]
