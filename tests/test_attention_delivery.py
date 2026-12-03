"""Attention delivery: told once per stage in Workspace chat, replacing the older senders."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from packages.core.attention import delivery
from packages.core.attention.reconcile import reconcile_watcher
from packages.core.attention.watchers.account_broken import AccountBrokenWatcher
from packages.core.attention.watchers.decision_pending import DecisionPendingWatcher
from packages.core.attention.watchers.needs_input import NeedsInputWatcher
from packages.core.attention.watchers.work import WorkBlockedWatcher, WorkOverdueWatcher
from packages.core.attention.watchers.workspace_state import AutomationPausedWatcher, GoalOffPaceWatcher
from packages.core.models.attention import AttentionItem
from packages.core.models.base import generate_ulid
from packages.core.models.document import Integration
from packages.core.models.goal import Goal
from packages.core.models.hitl_request import HitlRequest
from packages.core.models.notification import Notification
from packages.core.models.proposal import ProposalRecord
from packages.core.models.scheduler import ScheduledJob
from packages.core.models.task import Message, Task, TaskLog
from packages.core.models.user import User
from packages.core.models.workspace import Workspace
from packages.core.services import account_incident_delivery, feature_flags, hitl_reminders, scheduler_service
from packages.core.workspace_chat.service import ensure_main_conversation

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)


class _SessionContext:
    def __init__(self, db_session) -> None:
        self.db_session = db_session

    async def __aenter__(self):
        return self.db_session

    async def __aexit__(self, *_args):
        return False


@pytest.fixture(autouse=True)
def _shared_session(db_session, monkeypatch):
    for module in (delivery, hitl_reminders, account_incident_delivery):
        monkeypatch.setattr(module, "async_session", lambda: _SessionContext(db_session))


@pytest.fixture
def notices(monkeypatch):
    sent = AsyncMock()
    monkeypatch.setattr(delivery, "notify", sent)
    monkeypatch.setattr(hitl_reminders, "notify", sent)
    monkeypatch.setattr(account_incident_delivery, "notify", sent)
    return sent


async def _entity(db, *, delivery_on: bool, locale: str = "en") -> tuple[str, User]:
    entity_id = generate_ulid()
    user = User(id=generate_ulid(), entity_id=entity_id, email=f"{generate_ulid()}@example.test",
                password_hash="x", role="owner", status="active", locale=locale)
    db.add(user)
    await db.flush()
    if delivery_on:
        await feature_flags.seed_known_flags(db)
        await feature_flags.set_override(
            db, key=delivery.FLAG, scope="tenant", scope_id=entity_id, enabled=True,
            set_by_admin_id=None, set_reason="test",
        )
    return entity_id, user


async def _workspace(db, entity_id: str, user: User, name: str = "Support") -> Workspace:
    workspace = Workspace(id=generate_ulid(), entity_id=entity_id, name=name, status="active",
                          settings={"notification_policy": {"hitl_notify_user_ids": [user.id]}})
    db.add(workspace)
    await db.flush()
    return workspace


def _request(entity_id: str, workspace_id: str, **fields) -> HitlRequest:
    return HitlRequest(**{
        "id": generate_ulid(), "entity_id": entity_id, "workspace_id": workspace_id,
        "action_key": "workspace.automation.create", "risk_level": "medium", "origin_kind": "tool_call",
        "status": "pending", "hitl_type": "authorize", "dedup_key": f"delivery:{generate_ulid()}",
        "payload": {"question": "Create the weekly report automation?"}, "context": {},
        "created_at": T0, **fields,
    })


async def _chat(db, entity_id: str, workspace_id: str) -> list[str]:
    conversation = await ensure_main_conversation(db, entity_id=entity_id, workspace_id=workspace_id)
    return list((await db.execute(
        select(Message.content).where(
            Message.conversation_id == conversation.id, Message.meta["attention_item_ids"].is_not(None),
        ).order_by(Message.created_at)
    )).scalars().all())


async def _sweep(db, watcher, entity_id: str, now: datetime) -> dict[str, int]:
    await reconcile_watcher(db, watcher, now=now, entity_id=entity_id)
    return await delivery.deliver_attention(now=now)


@pytest.mark.asyncio
async def test_a_waiting_request_is_told_at_each_reminder_stage_once(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True, locale="zh")
    workspace = await _workspace(db_session, entity_id, user)
    request = _request(entity_id, workspace.id)
    db_session.add(request)
    await db_session.flush()
    watcher = NeedsInputWatcher()

    # The card is already in the chat when it opens: nothing more to say.
    await _sweep(db_session, watcher, entity_id, T0 + H)
    assert await _chat(db_session, entity_id, workspace.id) == []

    await _sweep(db_session, watcher, entity_id, T0 + 25 * H)
    await _sweep(db_session, watcher, entity_id, T0 + 26 * H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert "还在等你处理：Create the weekly report automation?（已等超过一天）" in told
    [call] = notices.await_args_list
    assert (call.kwargs["user_id"], call.kwargs["type"]) == (user.id, "task_hitl_reminder")
    # The reminder sweep's own state moves too, so turning the flag off
    # never repeats this stage.
    await db_session.refresh(request)
    assert request.context["reminders"]["sent"] == 1
    assert await hitl_reminders.run_hitl_reminder_sweep(now=T0 + 26 * H) == 0

    await _sweep(db_session, watcher, entity_id, T0 + 97 * H)
    assert len(await _chat(db_session, entity_id, workspace.id)) == 2
    first, final = await _chat(db_session, entity_id, workspace.id)
    assert "超过 4 天" in final
    # Only the last reminder says when an unanswered approval ends.
    assert "明天还没人处理的话，这一项会自动结束" in final and "自动结束" not in first
    assert await hitl_reminders.run_hitl_reminder_sweep(now=T0 + 98 * H) == 0
    assert notices.await_count == 2


@pytest.mark.asyncio
async def test_with_the_flag_off_nothing_is_told_and_the_reminders_run(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=False)
    workspace = await _workspace(db_session, entity_id, user)
    db_session.add(_request(entity_id, workspace.id))
    await db_session.flush()

    await _sweep(db_session, NeedsInputWatcher(), entity_id, T0 + 25 * H)
    assert await _chat(db_session, entity_id, workspace.id) == []
    assert notices.await_count == 0
    assert await hitl_reminders.run_hitl_reminder_sweep(now=T0 + 25 * H) == 1


@pytest.mark.asyncio
async def test_a_stage_the_reminders_already_sent_is_not_told_again(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    request = _request(entity_id, workspace.id, context={"reminders": {"sent": 1, "last_at": (T0 + 24 * H).isoformat()}})
    db_session.add(request)
    await db_session.flush()

    await _sweep(db_session, NeedsInputWatcher(), entity_id, T0 + 30 * H)
    assert await _chat(db_session, entity_id, workspace.id) == []
    [item] = (await db_session.execute(
        select(AttentionItem).where(AttentionItem.entity_id == entity_id)
    )).scalars().all()
    assert item.told_stage == 1


@pytest.mark.asyncio
async def test_a_broken_account_is_told_in_each_workspace_and_once_per_person(db_session, notices, monkeypatch):
    entity_id, user = await _entity(db_session, delivery_on=True)
    support = await _workspace(db_session, entity_id, user, "Support")
    content = await _workspace(db_session, entity_id, user, "Content")
    integration = Integration(
        id=generate_ulid(), entity_id=entity_id, provider="gmail", status="active", owner_user_id=user.id,
        config={"health_incident": {"opened_at": T0.isoformat(), "reason": "invalid_grant"}},
    )
    db_session.add(integration)
    await db_session.flush()

    async def scan(db, scanned_entity_id, now):
        if scanned_entity_id != entity_id:
            return []
        return [(support.id, "Support", [user.id], {"gmail"}), (content.id, "Content", [user.id], {"gmail"})]

    monkeypatch.setattr(account_incident_delivery, "scan_entity_workspaces", scan)
    # The incident notice is attention's to send now.
    assert await account_incident_delivery.deliver_account_incidents(now=T0) == 0

    await _sweep(db_session, AccountBrokenWatcher(), entity_id, T0 + H)
    for workspace in (support, content):
        [told] = await _chat(db_session, entity_id, workspace.id)
        assert "Gmail needs reconnecting" in told and "(/integrations)" in told
    [call] = notices.await_args_list
    assert (call.kwargs["type"], call.kwargs["title"]) == ("integration_account_issue", "Gmail needs reconnecting")
    await db_session.refresh(integration)
    assert integration.config["health_incident"]["notified_at"]


@pytest.mark.asyncio
async def test_only_the_worse_goal_pace_is_told_and_only_in_chat(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    goal = Goal(entity_id=entity_id, workspace_id=workspace.id, title="Grow followers", metric_key="followers",
                target_value=1000, current_value=120, status="active", pace_status="behind")
    db_session.add(goal)
    await db_session.flush()

    await _sweep(db_session, GoalOffPaceWatcher(), entity_id, T0)
    assert await _chat(db_session, entity_id, workspace.id) == []  # behind is fyi

    goal.pace_status = "at_risk"
    await db_session.flush()
    await _sweep(db_session, GoalOffPaceWatcher(), entity_id, T0 + H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert "Goal at risk: Grow followers (120 of 1000)" in told
    assert notices.await_count == 0


@pytest.mark.asyncio
async def test_a_paused_workflow_wait_is_told_with_a_link_to_its_run(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    run_id = generate_ulid()
    db_session.add(AttentionItem(
        entity_id=entity_id, workspace_id=workspace.id, kind="needs_input", source="needs_input",
        subject_type="workflow_run", subject_id=f"{run_id}:owner_approval",
        fingerprint=f"needs_input:{workspace.id}:workflow_run:{run_id}:owner_approval", stage=1,
        urgency="act_today", title="Approval needed: Weekly report · Approve the draft", state="open",
        opened_at=T0, evidence={"workflow_run_id": run_id, "step_id": "owner_approval", "wait_type": "approval"},
    ))
    await db_session.flush()

    await delivery.deliver_attention(now=T0 + 25 * H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert f"/workspaces/{workspace.id}/workflow-runs/{run_id}" in told
    [call] = notices.await_args_list
    assert (call.kwargs["user_id"], call.kwargs["type"]) == (user.id, "task_hitl_reminder")


@pytest.mark.asyncio
async def test_an_undecided_proposal_is_told_in_place_of_its_cards_reminders(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    record = ProposalRecord(entity_id=entity_id, workspace_id=workspace.id, review_id="rv_1",
                            summary="Two posts for the launch week", status="open")
    db_session.add(record)
    await db_session.flush()
    card = _request(entity_id, workspace.id, resource_kind="proposal", resource_id=record.id)
    db_session.add_all([card, Task(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, title="Draft the posts",
        status="proposed", details={"strategist_review_id": "rv_1"}, created_at=T0,
    )])
    await db_session.flush()

    await _sweep(db_session, DecisionPendingWatcher(), entity_id, T0 + H)
    assert await _chat(db_session, entity_id, workspace.id) == []  # the card is the telling
    # The card's reminders are attention's to send now.
    assert await hitl_reminders.run_hitl_reminder_sweep(now=T0 + 25 * H) == 0
    await _sweep(db_session, DecisionPendingWatcher(), entity_id, T0 + 25 * H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert "Still waiting for your decision: Two posts for the launch week (waiting over a day)" in told
    [call] = notices.await_args_list
    assert (call.kwargs["user_id"], call.kwargs["type"]) == (user.id, "proposal")
    await db_session.refresh(card)
    assert card.context["reminders"]["sent"] == 1


@pytest.mark.asyncio
async def test_a_paused_automation_is_told_once_whoever_told_it_first(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)

    def paused(name: str) -> ScheduledJob:
        return ScheduledJob(job_id=f"job-{generate_ulid()}", entity_id=entity_id, workspace_id=workspace.id,
                            user_id=user.id, name=name, enabled=False, consecutive_errors=3,
                            execution_type="workflow", last_run_at=T0)

    weekly, daily = paused("Weekly report"), paused("Daily sync")
    db_session.add_all([weekly, daily])
    await db_session.flush()
    # Daily was paused before the flag was on: its owner already has the notice.
    db_session.add(Notification(entity_id=entity_id, user_id=user.id, type="automation_paused",
                                idempotency_key=f"scheduled-job:auto-paused:{daily.id}:run_1",
                                created_at=T0 + H))
    await db_session.flush()
    # With the flag on, the scheduler leaves the notice to attention.
    await scheduler_service.notify_scheduled_job_auto_paused(db_session, weekly, failure_key="run_2")
    assert (await db_session.execute(
        select(Notification).where(Notification.idempotency_key.like(f"scheduled-job:auto-paused:{weekly.id}:%"))
    )).scalar_one_or_none() is None

    await _sweep(db_session, AutomationPausedWatcher(), entity_id, T0 + 2 * H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert "An automation needs you: Weekly report" in told
    assert f"(/jobs?job={weekly.job_id})" in told and "Daily sync" not in told
    [call] = notices.await_args_list
    assert (call.kwargs["user_id"], call.kwargs["type"]) == (user.id, "automation_paused")


@pytest.mark.asyncio
async def test_overdue_work_is_told_now_and_blocked_work_at_its_reminders(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    late = Task(id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, title="Send the proposal",
                status="in_progress", creator_id=user.id, deadline=T0 - H)
    stuck = Task(id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, title="Design the banner",
                 status="blocked", creator_id=user.id)
    db_session.add_all([late, stuck])
    await db_session.flush()
    db_session.add(TaskLog(task_id=stuck.id, log_type="ai_execution_failed", content="stopped", created_at=T0,
                           meta={"error": "agent_loop_reported_blocked", "coordinator_outcome": {"details": {
                               "blocked_by": "agent", "submission": {"blocked_reason": "Need the logo files"},
                           }}}))
    await db_session.flush()

    async def sweep(now):
        for watcher in (WorkOverdueWatcher(), WorkBlockedWatcher()):
            await reconcile_watcher(db_session, watcher, now=now, entity_id=entity_id)
        await delivery.deliver_attention(now=now)

    # The Task's own outcome said it is blocked; only the deadline is new.
    await sweep(T0 + H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert "Past its deadline: Send the proposal" in told and f"(/tasks/{late.id})" in told
    [call] = notices.await_args_list
    assert (call.kwargs["user_id"], call.kwargs["type"]) == (user.id, "task_overdue")

    # A day on, both are reminders: the late one is still late.
    await sweep(T0 + 25 * H)
    reminder = (await _chat(db_session, entity_id, workspace.id))[1]
    assert "Still blocked: Design the banner (waiting over a day)" in reminder
    assert f"Need the logo files. [Open the task](/tasks/{stuck.id})" in reminder
    assert "Still past its deadline: Send the proposal (over a day late)" in reminder
    assert {call.kwargs["type"] for call in notices.await_args_list[1:]} == {"task_hitl_reminder", "task_overdue"}
    await sweep(T0 + 26 * H)
    assert len(await _chat(db_session, entity_id, workspace.id)) == 2
    # Four days late: told once more, then never again.
    await sweep(T0 + 97 * H)
    await sweep(T0 + 200 * H)
    chat = await _chat(db_session, entity_id, workspace.id)
    assert len(chat) == 3 and "Still past its deadline: Send the proposal (over 4 days late)" in chat[2]


@pytest.mark.asyncio
async def test_work_long_overdue_when_first_seen_is_not_sent_and_stays_untold(db_session, notices):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    db_session.add(Task(id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id,
                        title="Day 1 drill", status="pending", creator_id=user.id, deadline=T0 - 30 * 24 * H))
    await db_session.flush()

    await _sweep(db_session, WorkOverdueWatcher(), entity_id, T0)
    await _sweep(db_session, WorkOverdueWatcher(), entity_id, T0 + H)

    assert await _chat(db_session, entity_id, workspace.id) == []
    assert notices.await_count == 0
    item = (await db_session.execute(select(AttentionItem).where(AttentionItem.workspace_id == workspace.id))).scalar_one()
    # Never sent, not even as a reminder, and a review still sees that nobody knows.
    assert (item.stage, item.told_stage, item.told_at) == (2, 2, None)
    assert not delivery.is_told(item)


@pytest.mark.asyncio
async def test_an_urgent_finding_is_told_now_and_a_routine_one_is_left_to_the_review(db_session, notices):
    from packages.core.attention.watchers.finding import FindingWatcher

    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user, name="Newsletter")
    db_session.add(Task(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, title="[Auto] Inbox check",
        status="completed", completed_at=T0, details={"scheduled_job_id": "inbox-check"},
        actual_output={"follow_up": [
            {"what": "Three subscribers asked to cancel after the price email", "urgent": True},
            {"what": "Bounce rate is up a little", "urgent": False},
        ]},
    ))
    await db_session.flush()

    await _sweep(db_session, FindingWatcher(), entity_id, T0 + H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert "Noticed today: Three subscribers asked to cancel after the price email" in told
    assert "Bounce rate" not in told
    [call] = notices.await_args_list
    assert (call.kwargs["user_id"], call.kwargs["type"]) == (user.id, "workspace_report")
    await _sweep(db_session, FindingWatcher(), entity_id, T0 + 2 * H)
    assert len(await _chat(db_session, entity_id, workspace.id)) == 1


@pytest.mark.parametrize("wakes_used_today,told_now", [(0, False), (6, True)])
@pytest.mark.asyncio
async def test_an_urgent_finding_a_woken_review_will_consider_is_left_to_that_review(
    db_session, notices, wakes_used_today, told_now,
):
    from packages.core.attention import wake
    from packages.core.attention.watchers.finding import FindingWatcher

    entity_id, user = await _entity(db_session, delivery_on=True)
    await feature_flags.set_override(
        db_session, key=wake.FLAG, scope="tenant", scope_id=entity_id, enabled=True,
        set_by_admin_id=None, set_reason="test",
    )
    workspace = await _workspace(db_session, entity_id, user, name="Newsletter")
    workspace.heartbeat_enabled = True
    for index in range(wakes_used_today):
        db_session.add(AttentionItem(
            id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, kind="work_overdue",
            source="work_overdue", subject_type="task", subject_id=f"earlier-{index}",
            fingerprint=f"earlier:{workspace.id}:{index}", stage=0, urgency="act_today", title="Earlier",
            state="resolved", opened_at=T0, last_changed_at=T0, considered_stage=0, considered_at=T0 + index * H,
        ))
    db_session.add(Task(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, title="[Auto] Inbox check",
        status="completed", completed_at=T0 + 6 * H, details={"scheduled_job_id": "inbox-check"},
        actual_output={"follow_up": [{"what": "Three subscribers asked to cancel", "urgent": True}]},
    ))
    await db_session.flush()

    await _sweep(db_session, FindingWatcher(), entity_id, T0 + 7 * H)

    told = await _chat(db_session, entity_id, workspace.id)
    item = (await db_session.execute(
        select(AttentionItem).where(AttentionItem.workspace_id == workspace.id, AttentionItem.kind == "finding")
    )).scalar_one()
    if told_now:
        # No review is coming today, so nobody would hear of it otherwise.
        assert len(told) == 1 and notices.await_count == 1
    else:
        assert told == [] and notices.await_count == 0
        # Still news to the review, which tells it with what it did about it.
        assert not delivery.is_told(item)
        await _sweep(db_session, FindingWatcher(), entity_id, T0 + 8 * H)
        assert await _chat(db_session, entity_id, workspace.id) == []

        # If the review never starts and wakes are disabled, urgent news must
        # fall back to ordinary delivery instead of being lost with the handoff.
        await feature_flags.set_override(
            db_session, key=wake.FLAG, scope="tenant", scope_id=entity_id, enabled=False,
            set_by_admin_id=None, set_reason="test",
        )
        await _sweep(db_session, FindingWatcher(), entity_id, T0 + 9 * H)
        assert len(await _chat(db_session, entity_id, workspace.id)) == 1
        assert notices.await_count == 1
        await _sweep(db_session, FindingWatcher(), entity_id, T0 + 10 * H)
        assert len(await _chat(db_session, entity_id, workspace.id)) == 1
        assert notices.await_count == 1


@pytest.mark.asyncio
async def test_a_deferred_finding_does_not_take_another_workspaces_delivery_slot(db_session, notices):
    from packages.core.attention import wake

    entity_id, user = await _entity(db_session, delivery_on=True)
    await feature_flags.set_override(
        db_session, key=wake.FLAG, scope="tenant", scope_id=entity_id, enabled=True,
        set_by_admin_id=None, set_reason="test",
    )
    reviewing = await _workspace(db_session, entity_id, user, name="Newsletter")
    reviewing.heartbeat_enabled = True
    finding = AttentionItem(
        entity_id=entity_id, workspace_id=reviewing.id, kind="finding", source="finding",
        subject_type="task", subject_id=generate_ulid(), fingerprint=f"finding:{reviewing.id}",
        stage=0, urgency="act_today", title="Three subscribers asked to cancel", state="open", opened_at=T0,
    )
    goals = await _workspace(db_session, entity_id, user, name="Support")
    db_session.add_all([finding, Goal(
        entity_id=entity_id, workspace_id=goals.id, title="Clear the support queue", metric_key="resolved",
        target_value=1000, current_value=120, status="active", pace_status="at_risk",
    )])
    await db_session.flush()
    await reconcile_watcher(db_session, GoalOffPaceWatcher(), now=T0 + H, entity_id=entity_id)

    result = await delivery.deliver_attention(now=T0 + H, limit=1)

    assert result["chat_messages"] == 1
    assert len(await _chat(db_session, entity_id, goals.id)) == 1
    assert await _chat(db_session, entity_id, reviewing.id) == []
    await db_session.refresh(finding)
    assert finding.told_stage is None and finding.told_at is None


@pytest.mark.asyncio
async def test_after_asking_for_quiet_a_reminder_is_not_sent_but_urgent_news_still_is(db_session, notices):
    from packages.core.attention.watchers.finding import FindingWatcher

    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    workspace.settings = {**workspace.settings, "strategist": {"proactivity": "low"}}
    db_session.add(_request(entity_id, workspace.id))
    db_session.add(Task(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, title="[Auto] Inbox check",
        status="completed", completed_at=T0, details={"scheduled_job_id": "inbox-check"},
        actual_output={"follow_up": [{"what": "Three subscribers asked to cancel", "urgent": True}]},
    ))
    await db_session.flush()

    await _sweep(db_session, FindingWatcher(), entity_id, T0 + H)
    await _sweep(db_session, NeedsInputWatcher(), entity_id, T0 + 25 * H)
    await _sweep(db_session, NeedsInputWatcher(), entity_id, T0 + 26 * H)
    [told] = await _chat(db_session, entity_id, workspace.id)
    assert "Three subscribers asked to cancel" in told
    assert notices.await_count == 1


@pytest.mark.asyncio
async def test_after_asking_for_quiet_the_same_matter_found_again_is_not_told_again(db_session, notices):
    from packages.core.attention.watchers.finding import FindingWatcher
    from packages.core.models.attention import AttentionItem

    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    workspace.settings = {**workspace.settings, "strategist": {"proactivity": "low"}}

    async def patrol(at: datetime) -> None:
        db_session.add(Task(
            id=generate_ulid(), entity_id=entity_id, workspace_id=workspace.id, title="[Auto] Stock check",
            status="completed", completed_at=at, details={"scheduled_job_id": "stock-check"},
            actual_output={"follow_up": [{"what": "Only 8 kg of beef left", "about": "inv-beef", "urgent": True}]},
        ))
        await db_session.flush()
        await _sweep(db_session, FindingWatcher(), entity_id, at + H)

    await patrol(T0)
    first = (await db_session.execute(select(AttentionItem).where(AttentionItem.workspace_id == workspace.id))).scalar_one()
    first.state = "resolved"
    await db_session.flush()
    await patrol(T0 + 24 * H)

    items = (await db_session.execute(select(AttentionItem).where(AttentionItem.workspace_id == workspace.id))).scalars().all()
    assert len(items) == 2
    assert len(await _chat(db_session, entity_id, workspace.id)) == 1


@pytest.mark.parametrize("hitl_type,expected", [
    ("input", "Reply here and I'll pass it on"),
    ("authorize", "Approve or decline it"),
])
def test_a_reminder_says_how_it_can_be_answered(hitl_type, expected):
    answer = "approve" if hitl_type == "authorize" else "reply"
    item = AttentionItem(kind="needs_input", title="t", stage=1)
    told = delivery._Told(item, 1, [], "/chat?workspace=w#m", {"label": "Is the demo ready?", "answer": answer})

    headline, action = delivery._lines(told, "en")

    assert "Is the demo ready?" in headline
    assert expected in action
    assert "/chat?workspace=w#m" in action


@pytest.mark.parametrize("subject_type,answer,waited,expected", [
    ("workflow_run", None, 97 * H, "If nobody answers by tomorrow, it ends"),
    ("workflow_run", None, 49 * H, "If nobody answers within 3 days, it ends"),
    ("hitl_request", "approve", 97 * H, "If nobody answers by tomorrow, it ends"),
    # An open question does not lapse at five days.
    ("hitl_request", "reply", 97 * H, None),
])
@pytest.mark.asyncio
async def test_the_last_reminder_says_when_an_unanswered_wait_ends(
    db_session, subject_type, answer, waited, expected,
):
    entity_id, user = await _entity(db_session, delivery_on=True)
    workspace = await _workspace(db_session, entity_id, user)
    request = _request(entity_id, workspace.id, hitl_type="authorize" if answer == "approve" else "input")
    db_session.add(request)
    await db_session.flush()
    subject_id = request.id if subject_type == "hitl_request" else f"{generate_ulid()}:approve"
    item = AttentionItem(
        entity_id=entity_id, workspace_id=workspace.id, kind="needs_input", subject_type=subject_type,
        subject_id=subject_id, stage=2, title="Approve the draft", opened_at=T0,
        evidence={"label": "Approve the draft", "hitl_request_id": request.id, "workflow_run_id": "r"},
    )

    told = await delivery.prepare_told(db_session, item, stage=2, now=T0 + waited)
    _, action = delivery._lines(told, "en")
    _, earlier = delivery._lines(delivery._Told(item, 1, [], told.link, told.params), "en")

    if expected:
        assert expected in action
    else:
        assert "it ends" not in action
    assert "it ends" not in earlier


def test_a_long_question_is_not_cut_mid_quote():
    question = "Is a track ready? If it is, attach it or provide a listening link here; otherwise, select “no” " * 5

    clipped = delivery._clip(question.strip())

    assert clipped.endswith("…")
    assert not clipped[:-1].endswith(("“", " ", ";"))
    assert delivery._clip("A short question?") == "A short question?"
