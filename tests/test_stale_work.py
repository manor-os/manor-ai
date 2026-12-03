"""The stale-work sweep closes work nothing will move again, and only that.

Prod 2026-11-18: 84 waiting_on_customer Tasks without a card, 14 blocked
without one, 7 pending dependents and 2 runless in_progress Tasks had sat open
since June-August (plan_dag leftovers, spent retries), plus 35 months-old
asks still "act today".
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from packages.core.models.base import generate_ulid
from packages.core.models.hitl_request import HitlRequest
from packages.core.models.participant import HumanCommitment
from packages.core.models.task import Task, TaskLog
from packages.core.models.task_coordinator import TaskCoordinatorRun
from packages.core.models.workspace import Workspace

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=60)


class _SessionContext:
    def __init__(self, db_session) -> None:
        self.db_session = db_session

    async def __aenter__(self):
        return self.db_session

    async def __aexit__(self, *_args):
        return False


@pytest.fixture
def sweep(db_session, monkeypatch):
    from packages.core.services import stale_work

    monkeypatch.setattr(stale_work, "async_session", lambda: _SessionContext(db_session))
    return stale_work


def _task(entity_id: str, workspace_id: str, title: str, status: str, **fields) -> Task:
    return Task(**{
        "id": generate_ulid(), "entity_id": entity_id, "workspace_id": workspace_id, "title": title,
        "status": status, "task_type": "ai_generated", "owner_service_key": "ops",
        "created_at": OLD, "updated_at": OLD, "status_changed_at": OLD, **fields,
    })


@pytest.mark.asyncio
async def test_only_work_nothing_will_move_is_closed_with_its_quiet_dependents(sweep, db_session, monkeypatch):
    from packages.core.models.workspace import WorkspaceWorkBatch
    from packages.core.tasks import ai_tasks

    reviews = []
    monkeypatch.setattr(ai_tasks.run_strategist_review, "apply_async", lambda *a, **k: reviews.append(a))
    entity_id, workspace_id = generate_ulid(), generate_ulid()
    db_session.add(Workspace(id=workspace_id, entity_id=entity_id, name="W", status="paused"))
    batch_id = generate_ulid()

    # Nothing moves these: no run, no card, no activity for 60 days.
    no_card = _task(entity_id, workspace_id, "Triage stale steps", "waiting_on_customer",
                    details={"workspace_work_batch_id": batch_id})
    spent_retries = _task(entity_id, workspace_id, "Blocked after its retries", "blocked")
    runless = _task(entity_id, workspace_id, "Draft applications", "in_progress", task_type="general",
                    creator_id=None, owner_service_key=None)
    dependent = _task(entity_id, workspace_id, "Measure goals", "pending",
                      details={"depends_on_task_ids": [no_card.id], "workspace_work_batch_id": batch_id})
    second_hop = _task(entity_id, workspace_id, "Report goals", "pending", details={"depends_on_task_ids": [dependent.id]})
    released_late = _task(entity_id, workspace_id, "Welcome emails", "pending",
                          details={"depends_on_task_ids": [generate_ulid()]})
    newly_asked_parent = _task(entity_id, workspace_id, "Close the abandoned parent", "blocked")
    stale = [no_card, spent_retries, runless, dependent, second_hop, released_late, newly_asked_parent]

    # Each has something that will move it, or a person owns it.
    live_run = _task(entity_id, workspace_id, "Running now", "in_progress")
    open_card = _task(entity_id, workspace_id, "Waiting on an answer", "waiting_on_customer")
    commented = _task(entity_id, workspace_id, "Discussed this week", "blocked")
    assigned = _task(entity_id, workspace_id, "Simon fixes the bug", "in_progress", assignee_id=generate_ulid())
    personal = _task(entity_id, workspace_id, "My own to-do", "in_progress", task_type="general",
                     creator_id=generate_ulid(), owner_service_key=None)
    backlog = _task(entity_id, workspace_id, "Not started yet", "pending")
    behind_live = _task(entity_id, workspace_id, "After the running one", "pending",
                        details={"depends_on_task_ids": [live_run.id]})
    touched_dependent = _task(entity_id, workspace_id, "Edited last week", "pending",
                              details={"depends_on_task_ids": [no_card.id]}, updated_at=NOW - timedelta(days=5))
    on_hold = _task(entity_id, workspace_id, "Owner paused this work", "on_hold")
    held_dependent = _task(entity_id, workspace_id, "Owner paused the follow-up", "on_hold",
                           details={"depends_on_task_ids": [no_card.id]})
    newly_asked = _task(entity_id, workspace_id, "A new question arrived", "pending",
                        details={"depends_on_task_ids": [newly_asked_parent.id]})
    kept = [live_run, open_card, commented, assigned, personal, backlog, behind_live, touched_dependent,
            on_hold, held_dependent, newly_asked]

    discover = sweep._quiet_dependents
    new_card_id = generate_ulid()

    async def ask_after_discovery(db, task, cutoff):
        rows = await discover(db, task, cutoff)
        if task.id == newly_asked_parent.id:
            # A live request appears after the dependent snapshot, before
            # its cancellation boundary. It must not be expired as stale.
            db.add(HitlRequest(
                id=new_card_id, entity_id=entity_id, workspace_id=workspace_id, origin_task_id=newly_asked.id,
                action_key="workspace.task.input", risk_level="low", origin_kind="tool_call", status="pending",
                hitl_type="input", dedup_key=f"stale:{new_card_id}", payload={"question": "Which report?"},
                context={}, created_at=NOW,
            ))
            await db.flush()
        return rows

    monkeypatch.setattr(sweep, "_quiet_dependents", ask_after_discovery)

    db_session.add_all([*stale, *kept])
    db_session.add(TaskLog(task_id=no_card.id, log_type="comment", content="old note", created_at=OLD))
    db_session.add(TaskLog(task_id=commented.id, log_type="comment", content="Let's wait for the client.",
                           created_at=NOW - timedelta(days=3)))
    db_session.add(TaskCoordinatorRun(
        id=generate_ulid(), task_id=live_run.id, entity_id=entity_id, workspace_id=workspace_id,
        root_subscription_id=generate_ulid(), root_agent_id=generate_ulid(),
        selection_fingerprint="stale-work", lifecycle_generation="1", phase="running",
    ))
    db_session.add(HitlRequest(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id, origin_task_id=open_card.id,
        action_key="workspace.task.input", risk_level="low", origin_kind="tool_call", status="pending",
        hitl_type="input", dedup_key=f"stale:{generate_ulid()}", payload={"question": "Which logo?"},
        context={}, created_at=OLD,
    ))
    db_session.add(WorkspaceWorkBatch(
        id=batch_id, entity_id=entity_id, workspace_id=workspace_id, source_kind="strategist_proposal",
        status="active", task_ids=[no_card.id, dependent.id], details={},
    ))
    await db_session.flush()

    assert await sweep.close_stale_tasks(now=NOW) == len(stale)

    rows = {row.id: row for row in (await db_session.execute(
        select(Task).where(Task.entity_id == entity_id)
    )).scalars()}
    assert {task.id for task in stale} == {i for i, row in rows.items() if row.status == "cancelled"}
    assert all(rows[task.id].status != "cancelled" for task in kept)
    # A quiet dependent goes with its predecessor; one a person touched waits
    # for them instead (blocked, on the attention list).
    assert rows[dependent.id].details["stale_closed"]["closed_with"] == no_card.id
    assert rows[second_hop.id].details["stale_closed"]["closed_with"] == dependent.id
    assert rows[touched_dependent.id].status == "blocked"
    assert (await db_session.get(HitlRequest, new_card_id)).status == "pending"
    comments = {log.task_id: log.content for log in (await db_session.execute(
        select(TaskLog).where(TaskLog.task_id.in_([no_card.id, dependent.id]), TaskLog.log_type == "comment",
                              TaskLog.meta["stale_closed"].astext == "true")
    )).scalars()}
    assert comments[no_card.id].startswith("Closed: nothing moved this Task for 30 days.")
    assert comments[dependent.id].startswith("Closed together with an earlier Task")
    # The wave finished by closing stale work does not wake the Strategist.
    batch = await db_session.get(WorkspaceWorkBatch, batch_id)
    assert batch.status == "completed" and reviews == []

    # Idempotent: a second pass finds nothing.
    assert await sweep.close_stale_tasks(now=NOW) == 0


@pytest.mark.asyncio
async def test_asks_expire_when_their_source_ended_or_they_are_long_late(sweep, db_session, monkeypatch):
    from packages.core.humans import service as humans

    entity_id, workspace_id = generate_ulid(), generate_ulid()
    db_session.add(Workspace(id=workspace_id, entity_id=entity_id, name="W", status="active"))

    def ask(source_kind: str, *, requested_at: datetime, expected_by: datetime | None = None) -> HumanCommitment:
        return HumanCommitment(
            id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id, request_kind="decision",
            source_kind=source_kind, source_id=generate_ulid(), expected_input="Decide the launch date",
            status="waiting", requested_at=requested_at, expected_by=expected_by,
        )

    recent = NOW - timedelta(days=2)
    gone_proposal = ask("proposal_item", requested_at=recent)   # its proposal item no longer exists
    gone_step = ask("execution_step", requested_at=recent)      # the retired step is gone
    long_late = ask("chat", requested_at=OLD, expected_by=NOW - timedelta(days=40))
    undated_old = ask("chat", requested_at=OLD)
    still_due = ask("chat", requested_at=OLD, expected_by=NOW - timedelta(days=5))
    fresh = ask("chat", requested_at=recent)
    postponed = ask("chat", requested_at=OLD + timedelta(days=1))
    db_session.add_all([gone_proposal, gone_step, long_late, undated_old, still_due, fresh, postponed])
    await db_session.flush()

    resolve = humans.resolve_commitment

    async def postpone_before_its_turn(db, commitment, **kwargs):
        # The candidate list is already selected. An earlier row's commit
        # persists this new deadline before the later candidate is locked.
        postponed.expected_by = NOW + timedelta(days=5)
        return await resolve(db, commitment, **kwargs)

    monkeypatch.setattr(humans, "resolve_commitment", postpone_before_its_turn)
    assert await sweep.expire_stale_commitments(now=NOW) == 4
    statuses = {row.id: row.status for row in (await db_session.execute(
        select(HumanCommitment).where(HumanCommitment.entity_id == entity_id)
    )).scalars()}
    assert {statuses[c.id] for c in (gone_proposal, gone_step, long_late, undated_old)} == {"expired"}
    assert statuses[still_due.id] == statuses[fresh.id] == statuses[postponed.id] == "waiting"
