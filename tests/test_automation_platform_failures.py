"""A technical failure is Manor's to recover: only the customer's own problems reach them."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

import packages.core.database as db_module
from packages.core.models.base import generate_ulid
from packages.core.models.notification import Notification
from packages.core.models.scheduler import ScheduledJob, ScheduledJobRun
from packages.core.services import platform_faults
from packages.core.services.automation_failure_owner import (
    FAILURE_OWNER_KEY,
    FailureOwner,
    failure_owner_from_error,
    scheduled_run_failure_owner,
    workflow_run_failure_owner,
)

NOW = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("error,owner", [
    ("credits_exhausted: nothing left", FailureOwner.CUSTOMER),
    ("PERMISSION_DENIED from the connected app", FailureOwner.CUSTOMER),
    ("Your BYOK model provider returned an error. Check the model, API key", FailureOwner.CUSTOMER),
    # An outage on their provider clears without them.
    ("Your BYOK model provider stopped responding. Try again", FailureOwner.PLATFORM),
    ("The AI model provider stopped responding", FailureOwner.PLATFORM),
    ("database connection refused", FailureOwner.PLATFORM),
    # What we cannot recognise stays ours.
    ("something nobody has seen before", FailureOwner.PLATFORM),
    ("", FailureOwner.PLATFORM),
])
def test_only_known_customer_failures_belong_to_the_customer(error, owner):
    assert failure_owner_from_error(error) is owner


def _run(*, step_type="agent", **result):
    return SimpleNamespace(
        current_step_id="s1", error=result.get("error"),
        step_results={"s1": {"status": "failed", **result}},
        execution_snapshot={"steps": [{"id": "s1", "type": step_type}]},
    )


@pytest.mark.parametrize("run,owner", [
    (_run(error="anything", platform_failure={"kind": "platform_error"}), FailureOwner.PLATFORM),
    # The Workflow's author chose to stop here.
    (_run(step_type="stop", error="No rows to process"), FailureOwner.CUSTOMER),
    (_run(error="bad input", code="input_schema_validation_failed"), FailureOwner.CUSTOMER),
    (_run(error="credits_exhausted: nothing left"), FailureOwner.CUSTOMER),
    (_run(error="The tool timed out"), FailureOwner.PLATFORM),
])
def test_a_workflow_run_is_classified_from_the_step_that_stopped_it(run, owner):
    assert workflow_run_failure_owner(run) is owner


def test_what_settlement_recorded_wins_over_the_error_text():
    run = SimpleNamespace(result={FAILURE_OWNER_KEY: "customer"}, error="something unknown")
    assert scheduled_run_failure_owner(run) is FailureOwner.CUSTOMER


# ── pausing ────────────────────────────────────────────────────────────


@pytest.fixture
def worker_session(db_session, monkeypatch):
    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(db_module, "create_worker_session", lambda: session)


@pytest.fixture
def ops_reports(monkeypatch):
    report = AsyncMock(return_value=True)
    monkeypatch.setattr(platform_faults, "report_platform_fault", report)
    return report


async def _job_with_running_runs(db, count: int) -> tuple[ScheduledJob, list[ScheduledJobRun]]:
    now = datetime.now(timezone.utc)
    job = ScheduledJob(
        id=generate_ulid(), job_id=f"automation:{generate_ulid()}", entity_id=generate_ulid(),
        user_id=generate_ulid(), name="Daily report", execution_type="workflow", enabled=True,
    )
    runs = [
        ScheduledJobRun(
            id=generate_ulid(), job_id=job.job_id, status="running",
            started_at=now - timedelta(minutes=count - index),
        )
        for index in range(count)
    ]
    db.add_all([job, *runs])
    await db.commit()
    return job, runs


async def _finish(job, runs, errors) -> None:
    from packages.core.tasks.ai_tasks import _finalize_scheduled_run

    for run, error in zip(runs, errors):
        await _finalize_scheduled_run(run_id=run.id, job_id_str=job.job_id, error=error)


async def _pause_notices(db, job) -> int:
    return await db.scalar(
        select(func.count()).select_from(Notification).where(
            Notification.user_id == job.user_id, Notification.type == "automation_paused",
        )
    )


@pytest.mark.asyncio
async def test_repeated_platform_failures_never_pause_or_tell_the_customer(
    db_session, worker_session, ops_reports,
):
    job, runs = await _job_with_running_runs(db_session, 4)

    await _finish(job, runs, ["The AI model provider stopped responding"] * 4)

    await db_session.refresh(job)
    assert job.enabled is True
    assert job.consecutive_errors == 4
    assert await _pause_notices(db_session, job) == 0


@pytest.mark.asyncio
async def test_repeated_customer_failures_pause_and_say_what_is_needed(db_session, worker_session):
    job, runs = await _job_with_running_runs(db_session, 3)

    await _finish(job, runs, ["credits_exhausted: nothing left"] * 3)

    await db_session.refresh(job)
    assert job.enabled is False
    assert await _pause_notices(db_session, job) == 1


@pytest.mark.asyncio
async def test_a_platform_failure_breaks_the_customer_streak_for_pausing(
    db_session, worker_session, ops_reports,
):
    job, runs = await _job_with_running_runs(db_session, 3)

    await _finish(job, runs, [
        "credits_exhausted: nothing left", "credits_exhausted: nothing left", "provider unavailable",
    ])

    await db_session.refresh(job)
    assert job.enabled is True


@pytest.mark.asyncio
async def test_the_operators_hear_about_repeated_platform_failures(
    db_session, worker_session, ops_reports,
):
    import asyncio

    job, runs = await _job_with_running_runs(db_session, 3)

    await _finish(job, runs, ["The AI model provider stopped responding"] * 3)
    await asyncio.sleep(0)

    ops_reports.assert_awaited()
    assert ops_reports.await_args.kwargs["target"] == f"schedule:{job.job_id}"


# ── recovery ───────────────────────────────────────────────────────────


class _SessionContext:
    def __init__(self, db_session) -> None:
        self.db_session = db_session

    async def __aenter__(self):
        return self.db_session

    async def __aexit__(self, *_args):
        return False


@pytest.fixture
def recovery(db_session, monkeypatch):
    from packages.core.ai.workflow_runner import WorkflowRunner
    from packages.core.services import platform_recovery as module

    monkeypatch.setattr(module, "async_session", lambda: _SessionContext(db_session))
    enqueued = []
    monkeypatch.setattr(WorkflowRunner, "enqueue", staticmethod(lambda run_id, **_: enqueued.append(run_id) or True))
    monkeypatch.setattr(module, "enqueued", enqueued, raising=False)
    return module


async def _failed_automation(db, *, entity_id=None, step_results=None, finished=NOW - timedelta(minutes=20),
                             workspace_id=None, owner="platform", name="Daily report", step_type="transform"):
    from packages.core.models.workflow import WorkflowDefinition, WorkflowRun
    from packages.core.services.workflow_service import workflow_definition_fingerprint

    entity_id = entity_id or generate_ulid()
    steps = [
        {"id": "start", "type": "trigger", "name": "Start", "config": {}, "next": ["work"]},
        {"id": "work", "type": step_type, "name": "Work", "config": {"set": {"work": "done"}}, "next": ["end"]},
        {"id": "end", "type": "end", "name": "End", "config": {}},
    ]
    definition = WorkflowDefinition(
        id=generate_ulid(), entity_id=entity_id, created_by=generate_ulid(), name=name, steps=steps,
    )
    job = ScheduledJob(
        id=generate_ulid(), job_id=f"automation:{generate_ulid()}", entity_id=entity_id,
        user_id=definition.created_by, workspace_id=workspace_id, name=name, execution_type="workflow",
        enabled=True, last_status="error", consecutive_errors=1,
    )
    scheduled = ScheduledJobRun(
        id=generate_ulid(), job_id=job.job_id, status="error", error="The tool timed out",
        started_at=finished - timedelta(minutes=1), completed_at=finished,
    )
    workflow_run = WorkflowRun(
        id=generate_ulid(), workflow_id=definition.id, entity_id=entity_id, workspace_id=workspace_id,
        started_by=definition.created_by, status="failed", error="The tool timed out", current_step_id="work",
        trigger_source="schedule", trigger_data={"scheduled_job_id": job.job_id, "scheduled_run_id": scheduled.id},
        step_results=step_results or {"work": {"status": "failed", "error": "The tool timed out", "effect_state": "none"}},
        execution_snapshot={"steps": steps},
        definition_snapshot={"steps": steps, "fingerprint": workflow_definition_fingerprint(definition)},
        started_at=finished - timedelta(minutes=1), completed_at=finished,
    )
    scheduled.result = {"workflow_run_id": workflow_run.id, FAILURE_OWNER_KEY: owner}
    db.add_all([definition, job, scheduled, workflow_run])
    await db.commit()
    return job, scheduled, workflow_run


async def _attempts(db, workflow_run) -> list:
    from packages.core.models.workflow import WorkflowRun

    return list((await db.execute(
        select(WorkflowRun).where(WorkflowRun.workflow_id == workflow_run.workflow_id).order_by(WorkflowRun.id)
    )).scalars().all())


@pytest.mark.asyncio
async def test_recovery_scan_advances_past_a_full_page(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from packages.core.services import platform_recovery

    cache_values = {}

    async def save_cursor(key, value, **_kwargs):
        cache_values[key] = value

    monkeypatch.setattr(platform_recovery, "cache", SimpleNamespace(
        get=AsyncMock(side_effect=cache_values.get), set=AsyncMock(side_effect=save_cursor),
    ))

    async def query(statement):
        cursor = statement.compile().params.get("job_id_1", "")
        return SimpleNamespace(all=lambda: [job for job in ("job-a", "job-b", "job-c") if job > cursor][:2])

    db = SimpleNamespace(scalars=query)
    candidates = select(ScheduledJob.job_id)
    options = {"cursor_key": "test-automation-recovery", "limit": 2}
    pages = [await platform_recovery._recovery_page(db, candidates, ScheduledJob.job_id, str, **options)
             for _ in range(3)]
    assert pages == [["job-a", "job-b"], ["job-c"], ["job-a", "job-b"]]


@pytest.mark.asyncio
async def test_a_platform_failure_is_retried_from_its_step_when_due(db_session, recovery):
    job, scheduled, workflow_run = await _failed_automation(db_session)

    # Not due yet: the first retry waits 15 minutes.
    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(minutes=5))
    assert len(await _attempts(db_session, workflow_run)) == 1

    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(minutes=16))

    attempts = await _attempts(db_session, workflow_run)
    assert len(attempts) == 2
    retry = next(run for run in attempts if run.id != workflow_run.id)
    assert retry.retry_of_run_id == workflow_run.id
    assert retry.started_by == workflow_run.started_by
    assert retry.id in recovery.enqueued
    await db_session.refresh(scheduled)
    assert scheduled.result["platform_retry"]["attempts"] == 1


@pytest.mark.asyncio
async def test_a_step_that_may_have_acted_is_never_retried_automatically(db_session, recovery, ops_reports):
    _job, scheduled, workflow_run = await _failed_automation(db_session, step_type="agent", step_results={
        "work": {"status": "failed", "error": "The tool timed out", "effect_state": "unknown"},
    })

    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(hours=1))

    assert len(await _attempts(db_session, workflow_run)) == 1
    await db_session.refresh(scheduled)
    assert scheduled.result["platform_retry"]["done"] is True
    # Nobody on the customer's side hears about it; the operators do, once.
    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(hours=2))
    targets = [call.kwargs["target"] for call in ops_reports.await_args_list]
    assert targets.count(f"schedule:{_job.job_id}") == 1


@pytest.mark.asyncio
async def test_a_customer_failure_is_left_alone(db_session, recovery):
    _job, _scheduled, workflow_run = await _failed_automation(db_session, owner="customer")

    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(hours=1))

    assert len(await _attempts(db_session, workflow_run)) == 1


@pytest.mark.asyncio
async def test_a_newer_occurrence_ends_the_retries(db_session, recovery):
    job, _scheduled, workflow_run = await _failed_automation(db_session)
    db_session.add(ScheduledJobRun(
        id=generate_ulid(), job_id=job.job_id, status="completed",
        started_at=workflow_run.completed_at + timedelta(minutes=10),
    ))
    await db_session.commit()

    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(minutes=30))

    assert len(await _attempts(db_session, workflow_run)) == 1


@pytest.mark.asyncio
async def test_a_finished_retry_means_the_occurrence_did_not_fail(db_session, recovery):
    from packages.core.ai.workflow_runner import WorkflowRunner
    from packages.core.models.workflow import WorkflowRun

    job, scheduled, workflow_run = await _failed_automation(db_session)
    failed_at = workflow_run.completed_at
    await recovery.run_platform_recovery(now=failed_at + timedelta(minutes=16))
    retry = next(run for run in await _attempts(db_session, workflow_run) if run.id != workflow_run.id)
    retry_id = retry.id
    await db_session.commit()

    # The attempt really runs: it picks up at the failed step and finishes.
    await WorkflowRunner().run(retry_id)
    db_session.expire_all()
    assert (await db_session.get(WorkflowRun, retry_id)).status == "completed"

    await recovery.run_platform_recovery(now=failed_at + timedelta(minutes=25))

    await db_session.refresh(scheduled)
    await db_session.refresh(job)
    assert scheduled.status == "completed"
    assert scheduled.result["workflow_run_id"] == retry_id
    assert job.consecutive_errors == 0
    assert job.last_status == "completed"


# ── telling ────────────────────────────────────────────────────────────


async def _workspace_messages(db, workspace_id) -> list[str]:
    from packages.core.models.task import Conversation, Message

    return list((await db.execute(
        select(Message.content)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Conversation.workspace_id == workspace_id, Message.message_kind == "agent_update")
    )).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_failures", [0, 3])
async def test_a_result_late_by_a_day_is_mentioned_once_in_plain_words(db_session, recovery, monkeypatch, extra_failures):
    from packages.core.models.workspace import Workspace
    from packages.core.services import platform_recovery as module

    monkeypatch.setattr(module, "AUTOMATION_RETRY_DELAYS", ())
    monkeypatch.setattr(module, "_LATE_STREAK_RUNS", 2)
    entity_id = generate_ulid()
    workspace = Workspace(id=generate_ulid(), entity_id=entity_id, name="W", status="active")
    db_session.add(workspace)
    await db_session.commit()
    job, _scheduled, workflow_run = await _failed_automation(db_session, entity_id=entity_id, workspace_id=workspace.id)
    for hour in range(1, extra_failures + 1):
        occurred = workflow_run.completed_at + timedelta(hours=hour)
        db_session.add(ScheduledJobRun(
            job_id=job.job_id, status="error", error="The tool timed out",
            result={FAILURE_OWNER_KEY: "platform"}, started_at=occurred, completed_at=occurred,
        ))
    await db_session.commit()

    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(hours=23))
    assert await _workspace_messages(db_session, workspace.id) == []

    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(hours=25))
    await recovery.run_platform_recovery(now=workflow_run.completed_at + timedelta(hours=30))

    messages = await _workspace_messages(db_session, workspace.id)
    assert len(messages) == 1
    assert "Daily report" in messages[0]
    assert "nothing is needed from you" in messages[0]


# ── Tasks ──────────────────────────────────────────────────────────────


async def _blocked_task(db, *, blocked_by: str, age: timedelta, status="active"):
    from packages.core.models.task import Task, TaskLog
    from packages.core.models.workspace import Workspace

    workspace = Workspace(id=generate_ulid(), entity_id=generate_ulid(), name="W", status=status)
    task = Task(
        id=generate_ulid(), entity_id=workspace.entity_id, workspace_id=workspace.id,
        title="Write the brief", status="blocked",
    )
    db.add_all([workspace, task])
    await db.flush()
    db.add(TaskLog(
        task_id=task.id, log_type="ai_execution_failed", content="stopped",
        created_at=NOW - age,
        meta={"error": "platform_fault", "coordinator_outcome": {"details": {"blocked_by": blocked_by}}},
    ))
    await db.commit()
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_by,age,status,retried", [
    ("platform", timedelta(minutes=20), "active", True),
    ("platform", timedelta(minutes=5), "active", False),
    # A technical stop the agent reported is the platform's to retry too
    # (2026-11-11 prod: ENOSPC clone waited a day for the Strategist).
    ("system", timedelta(minutes=20), "active", True),
    ("agent", timedelta(hours=2), "active", False),
    ("platform", timedelta(hours=2), "paused", False),
])
async def test_only_a_task_the_platform_stopped_is_retried_when_due(
    db_session, recovery, monkeypatch, blocked_by, age, status, retried,
):
    from packages.core.strategist import service as strategist_service

    calls = []

    async def retry(_db, _workspace, task_ids):
        calls.extend(task_ids)
        return []

    monkeypatch.setattr(strategist_service, "_retry_blocked_original_tasks", retry)
    task = await _blocked_task(db_session, blocked_by=blocked_by, age=age, status=status)

    await recovery.run_platform_recovery(now=NOW)

    assert (task.id in calls) is retried


@pytest.mark.asyncio
async def test_a_technical_stop_its_retries_did_not_fix_is_reported_once(db_session, recovery, ops_reports):
    task = await _blocked_task(db_session, blocked_by="system", age=timedelta(hours=3))
    task.details = {"_automatic_retry_count": 2}
    await db_session.commit()

    await recovery.run_platform_recovery(now=NOW)
    await recovery.run_platform_recovery(now=NOW + timedelta(minutes=5))

    assert ops_reports.await_count == 1
    assert ops_reports.await_args.kwargs["code"] == "agent_reported_system_block"
    await db_session.refresh(task)
    assert task.status == "blocked" and task.details["system_block_reported_at"]


