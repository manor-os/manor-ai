"""A scheduled Job delivers each run's result to the destination its person named."""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from packages.core.models.base import generate_ulid


async def _person(client: AsyncClient, username: str) -> dict:
    registered = (await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@test.com",
            "password": "pass123",
            "entity_name": "Delivery Corp",
        },
    )).json()
    headers = {"Authorization": f"Bearer {registered['access_token']}"}
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    return {
        "headers": headers,
        "entity_id": me["entity_id"],
        "user_id": me.get("user_id") or me.get("id"),
    }


async def _create_from_chat(person: dict, *, conversation_id=None, workspace_id=None, **arguments):
    """Create a Job the way a chat turn does: scope comes from the runtime envelope."""
    from packages.core.ai.runtime.surfaces import ChatSurface
    from packages.core.ai.tools.cron_tools import _create_job_handler
    from packages.core.constants.agents import MANOR_AGENT_ID

    return json.loads(await _create_job_handler(
        entity_id=person["entity_id"],
        schedule_kind="cron",
        cron_expr="0 9 * * *",
        _runtime_envelope_from_context=SimpleNamespace(
            surface=(
                ChatSurface.WORKSPACE_CHAT if workspace_id else ChatSurface.GLOBAL_OWNER_CHAT
            ),
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            user_id=person["user_id"],
            agent_id=MANOR_AGENT_ID,
        ),
        **arguments,
    ))


async def _finish_run(db_session, job, *, response: str):
    """Settle one successful run of ``job`` and return its ScheduledJobRun."""
    from packages.core.models.scheduler import ScheduledJobRun
    from packages.core.services.task_service import create_task
    from packages.core.tasks import ai_tasks

    run = ScheduledJobRun(
        id=generate_ulid(),
        job_id=job.job_id,
        status="running",
        started_at=datetime.now(timezone.utc),
    )
    db_session.add(run)
    task = await create_task(
        db_session,
        job.entity_id,
        title=f"[Auto] {job.name}",
        task_type="ai_generated",
        workspace_id=job.workspace_id,
        details={"scheduled_job_id": job.job_id, "scheduled_run_id": run.id},
    )
    task.status = "in_progress"
    await db_session.commit()

    @asynccontextmanager
    async def session_context():
        yield db_session

    await ai_tasks._update_job_run_status_async(
        session_context, task.id, {"status": "completed", "response": response},
    )
    await db_session.refresh(run)
    return run, task


async def _job(db_session, job_id: str):
    from packages.core.models.scheduler import ScheduledJob

    return (await db_session.execute(
        select(ScheduledJob).where(ScheduledJob.job_id == job_id)
    )).scalar_one()


@pytest.mark.asyncio
async def test_post_it_here_in_workspace_chat_reaches_that_chat(
    client: AsyncClient, db_session, monkeypatch,
):
    """Workspace Chat: "summarise Gary's emails and post them here"."""
    from packages.core.models.task import Message
    from packages.core.workspace_chat import service as chat_service
    from tests.test_workspace_write_authz import _make_workspace

    person = await _person(client, "delivery_ws_here")
    workspace_id = await _make_workspace(person["entity_id"], "Inbox desk", person["user_id"])
    main = await chat_service.ensure_main_conversation(
        db_session, entity_id=person["entity_id"], workspace_id=workspace_id,
    )
    await db_session.commit()
    published = []

    async def publish(*_args, **kwargs):
        published.append(kwargs["message"].id)

    monkeypatch.setattr(chat_service, "publish_workspace_chat_message_event", publish)

    created = await _create_from_chat(
        person,
        workspace_id=workspace_id,
        conversation_id=main.id,
        name="Gary's requests",
        payload_message="Summarise Gary's new emails in Chinese",
        deliver_to="here",
    )

    assert created["created"] is True
    # The Workspace's own chat is recorded by kind, so the Job travels with a Blueprint.
    assert created["delivery"]["mode"] == "workspace_chat"
    assert "Workspace chat" in created["delivery"]["statement"]
    job = await _job(db_session, created["automation"]["job_id"])
    assert job.default_delivery_mode == "workspace_chat"

    run, _task = await _finish_run(db_session, job, response="Gary 要求周五前回复报价。")

    assert run.result["scheduled_result_projection"]["state"] == "delivered"
    posted = (await db_session.execute(
        select(Message).where(Message.conversation_id == main.id)
    )).scalars().all()
    assert [message.content for message in posted] == ["Gary 要求周五前回复报价。"]
    assert published == [posted[0].id]

    # Asked from a thread of the same Workspace, "here" is that thread, not the main chat.
    from packages.core.models.task import Conversation

    thread = Conversation(
        id=generate_ulid(), entity_id=person["entity_id"], workspace_id=workspace_id,
        scope="workspace_thread", thread_ref_kind="goal", thread_ref_id=generate_ulid(),
    )
    db_session.add(thread)
    await db_session.commit()
    in_thread = await _create_from_chat(
        person,
        workspace_id=workspace_id,
        conversation_id=thread.id,
        name="Thread follow-up",
        payload_message="Report what changed on this goal",
        deliver_to="here",
    )
    assert in_thread["delivery"]["mode"] == "conversation"
    thread_job = await _job(db_session, in_thread["automation"]["job_id"])

    await _finish_run(db_session, thread_job, response="Nothing changed.")

    assert [message.content for message in (await db_session.execute(
        select(Message).where(Message.conversation_id == thread.id)
    )).scalars().all()] == ["Nothing changed."]
    assert len((await db_session.execute(
        select(Message).where(Message.conversation_id == main.id)
    )).scalars().all()) == 1


@pytest.mark.asyncio
async def test_post_it_here_in_a_private_chat_reaches_that_conversation(
    client: AsyncClient, db_session, monkeypatch,
):
    """A second, unrelated request: a daily exchange-rate note in a private chat."""
    from packages.core.constants.execution import ScheduledResultProjectionKind
    from packages.core.models.task import Conversation, Message
    from packages.core.services import realtime
    from packages.core.tasks import ai_tasks

    person = await _person(client, "delivery_private_here")
    stranger = await _person(client, "delivery_private_stranger")
    conversation = Conversation(
        id=generate_ulid(), entity_id=person["entity_id"], user_id=person["user_id"],
    )
    db_session.add(conversation)
    await db_session.commit()
    pushed = []

    async def push(user_id, message, *, entity_id):
        pushed.append((user_id, message["conversation_id"], message["message_id"]))

    monkeypatch.setattr(realtime, "push_conversation_message", push)

    created = await _create_from_chat(
        person,
        conversation_id=conversation.id,
        name="USD/SGD at nine",
        payload_message="Report today's USD/SGD rate",
        deliver_to="here",
    )

    assert created["delivery"]["mode"] == "conversation"
    assert "this conversation" in created["delivery"]["statement"]
    job = await _job(db_session, created["automation"]["job_id"])
    assert (job.default_delivery_mode, job.conversation_id) == ("conversation", conversation.id)

    run, task = await _finish_run(db_session, job, response="1 USD = 1.34 SGD")

    assert run.result["scheduled_result_projection"] == {
        "kind": "conversation", "state": "delivered", "task_id": task.id, "recovery_attempts": 0,
    }
    posted = (await db_session.execute(
        select(Message).where(Message.conversation_id == conversation.id)
    )).scalars().all()
    assert [(message.role, message.content) for message in posted] == [
        ("assistant", "1 USD = 1.34 SGD"),
    ]
    assert pushed == [(person["user_id"], conversation.id, posted[0].id)]

    async def deliver():
        return await ai_tasks._deliver_scheduled_agent_result(
            db_session, task=task, job=job, run_id=run.id,
            result={"response": "1 USD = 1.34 SGD"},
            kind=ScheduledResultProjectionKind.CONVERSATION,
        )

    # A retried projection of the same run does not post twice.
    assert (await deliver()).id == posted[0].id
    # A Job never posts into a conversation that is not its own person's.
    job.user_id = stranger["user_id"]
    assert await deliver() is None


@pytest.mark.asyncio
async def test_a_named_channel_receives_the_result_only_when_connected(
    client: AsyncClient, db_session,
):
    from packages.core.models.notification import Notification, NotificationOutboxEvent
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.task import Conversation

    person = await _person(client, "delivery_channel")
    conversation = Conversation(
        id=generate_ulid(), entity_id=person["entity_id"], user_id=person["user_id"],
    )
    db_session.add(conversation)
    await db_session.commit()

    refused = await _create_from_chat(
        person,
        conversation_id=conversation.id,
        name="Morning brief",
        payload_message="Write the morning brief",
        deliver_to="telegram",
    )

    assert refused["ok"] is False
    assert refused["error"] == "delivery_channel_not_connected"
    assert "Telegram is not connected" in refused["message"]
    assert (await db_session.execute(
        select(ScheduledJob).where(ScheduledJob.entity_id == person["entity_id"])
    )).scalars().all() == []

    # The person's account email is a channel routing can always reach.
    created = await _create_from_chat(
        person,
        conversation_id=conversation.id,
        name="Morning brief",
        payload_message="Write the morning brief",
        deliver_to="email",
    )

    assert created["delivery"]["mode"] == "email"
    assert "by email" in created["delivery"]["statement"]
    job = await _job(db_session, created["automation"]["job_id"])

    run, _task = await _finish_run(db_session, job, response="Three things today.")

    assert run.result["scheduled_result_projection"]["kind"] == "notification"
    assert run.result["scheduled_result_projection"]["state"] == "delivered"
    notification = (await db_session.execute(
        select(Notification).where(Notification.user_id == person["user_id"])
    )).scalar_one()
    assert (notification.title, notification.content) == ("Morning brief", "Three things today.")
    outbox = (await db_session.execute(
        select(NotificationOutboxEvent).where(
            NotificationOutboxEvent.notification_id == notification.id,
        )
    )).scalar_one()
    assert outbox.payload["channels"] == ["inapp", "email"]
    # Nothing was posted to the chat the request came from.
    from packages.core.models.task import Message

    assert (await db_session.execute(
        select(Message).where(Message.conversation_id == conversation.id)
    )).scalars().all() == []


@pytest.mark.asyncio
async def test_no_named_destination_is_stated_and_delivers_nowhere(
    client: AsyncClient, db_session,
):
    from packages.core.models.task import Conversation, Message

    person = await _person(client, "delivery_none")
    conversation = Conversation(
        id=generate_ulid(), entity_id=person["entity_id"], user_id=person["user_id"],
    )
    db_session.add(conversation)
    await db_session.commit()

    created = await _create_from_chat(
        person,
        conversation_id=conversation.id,
        name="Tidy the drafts folder",
        payload_message="Archive drafts older than a week",
    )

    assert created["delivery"]["mode"] is None
    assert "nobody is messaged" in created["delivery"]["statement"]
    job = await _job(db_session, created["automation"]["job_id"])

    run, _task = await _finish_run(db_session, job, response="Archived 4 drafts.")

    assert run.status == "success"
    assert "scheduled_result_projection" not in (run.result or {})
    assert (await db_session.execute(
        select(Message).where(Message.conversation_id == conversation.id)
    )).scalars().all() == []

    # "here" needs the conversation the runtime vouches for.
    refused = await _create_from_chat(
        person,
        name="Tidy the drafts folder",
        payload_message="Archive drafts older than a week",
        deliver_to="here",
    )
    assert refused["error"] == "delivery_conversation_unavailable"


@pytest.mark.asyncio
async def test_a_blueprint_copy_that_reports_in_its_conversation_uses_the_workspace_chat(
    client: AsyncClient, db_session, monkeypatch,
):
    """An installed Job carries the mode but no conversation of its own."""
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.task import Conversation, Message
    from packages.core.workspace_chat import service as chat_service
    from tests.test_workspace_write_authz import _make_workspace

    person = await _person(client, "delivery_blueprint_copy")
    workspace_id = await _make_workspace(person["entity_id"], "Installed desk", person["user_id"])

    async def publish(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_service, "publish_workspace_chat_message_event", publish)
    job = ScheduledJob(
        id=generate_ulid(),
        job_id=f"installed-report-{generate_ulid()}",
        entity_id=person["entity_id"],
        workspace_id=workspace_id,
        user_id=person["user_id"],
        name="Installed report",
        execution_type="agent",
        default_delivery_mode="conversation",
        enabled=True,
    )
    db_session.add(job)
    await db_session.commit()

    run, _task = await _finish_run(db_session, job, response="Weekly numbers are in.")

    assert run.result["scheduled_result_projection"]["state"] == "delivered"
    main = (await db_session.execute(
        select(Conversation).where(
            Conversation.workspace_id == workspace_id,
            Conversation.scope == "workspace_main",
        )
    )).scalar_one()
    assert [message.content for message in (await db_session.execute(
        select(Message).where(Message.conversation_id == main.id)
    )).scalars().all()] == ["Weekly numbers are in."]


@pytest.mark.asyncio
async def test_rest_refuses_a_channel_the_job_owner_has_not_connected(client: AsyncClient):
    person = await _person(client, "delivery_rest")
    body = {
        "job_id": f"rest-delivery-{generate_ulid()}",
        "name": "Weekly digest",
        "schedule_kind": "cron",
        "cron_expr": "0 9 * * 1",
        "payload_message": "Write the weekly digest",
    }

    refused = await client.post(
        "/api/v1/jobs", headers=person["headers"],
        json={**body, "default_delivery_mode": "slack"},
    )
    assert refused.status_code == 400, refused.text
    assert "Slack is not connected" in refused.text

    created = await client.post(
        "/api/v1/jobs", headers=person["headers"],
        json={**body, "default_delivery_mode": "inapp"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["default_delivery_mode"] == "inapp"

    changed = await client.put(
        f"/api/v1/jobs/{body['job_id']}", headers=person["headers"],
        json={"default_delivery_mode": "discord"},
    )
    assert changed.status_code == 400, changed.text
    # A Job with no Workspace has no Workspace chat to post to.
    no_chat = await client.put(
        f"/api/v1/jobs/{body['job_id']}", headers=person["headers"],
        json={"default_delivery_mode": "workspace_chat"},
    )
    assert no_chat.status_code == 400, no_chat.text
