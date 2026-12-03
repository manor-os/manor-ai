"""E2E tests: user account soft-delete / restore / sole-admin cascade /
hard-purge anonymization.

Stripe + OAuth revocation are integration concerns — covered by mocks
in unit tests at the service layer rather than re-asserting them here.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update as sa_update


async def _register(
    client: AsyncClient,
    *,
    username: str,
    entity_name: str = "Lifecycle Co",
    password: str = "pass123",
) -> tuple[str, dict, dict]:
    email = f"{username}@test.com"
    with patch("apps.api.routers.auth.send_verification_email", new_callable=AsyncMock) as mailbox:
        resp = await client.post(
            "/api/v1/auth/register",
            json={"username": username, "email": email, "password": password, "entity_name": entity_name},
        )
        if resp.status_code == 200 and resp.json().get("requires_verification"):
            recipient, code = mailbox.await_args.args
            assert recipient == email
            resp = await client.post("/api/v1/auth/verify-email", json={"email": email, "code": code})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body["access_token"], {"Authorization": f"Bearer {body['access_token']}"}, body


@pytest.mark.asyncio
async def test_self_delete_soft_deletes_user(client: AsyncClient, db_session):
    """DELETE /auth/me marks deleted_at; subsequent /auth/me with the
    old JWT returns 401 (user_not_found). Its push devices are removed in the
    same transaction, so no notification is sent to the deleted account."""
    _, headers, body = await _register(client, username="lifecycle_self")

    delete = await client.delete("/api/v1/auth/me", headers=headers)
    assert delete.status_code == 200, delete.text
    summary = delete.json()
    assert summary["user_id"] == body["user_id"]
    assert summary["grace_days"] >= 1

    # Old JWT should now be rejected (user_not_found because get_user_by_id
    # filters deleted_at)
    me_after = await client.get("/api/v1/auth/me", headers=headers)
    assert me_after.status_code == 401


@pytest.mark.asyncio
async def test_login_offers_restore_for_soft_deleted(client: AsyncClient):
    """A correct password on a soft-deleted account returns
    ``{requires_restore: true}`` instead of a JWT."""
    _, headers, _ = await _register(client, username="lifecycle_login_restore")
    await client.delete("/api/v1/auth/me", headers=headers)

    resp = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "lifecycle_login_restore@test.com",
            "password": "pass123",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("requires_restore") is True
    assert body["email"] == "lifecycle_login_restore@test.com"
    assert body["grace_days"] >= 1


@pytest.mark.asyncio
async def test_restore_endpoint_brings_account_back(client: AsyncClient):
    """POST /auth/me/restore with email + password un-deletes and
    issues a fresh JWT."""
    _, headers, _ = await _register(client, username="lifecycle_restore_user")
    await client.delete("/api/v1/auth/me", headers=headers)

    restore = await client.post(
        "/api/v1/auth/me/restore",
        json={
            "email": "lifecycle_restore_user@test.com",
            "password": "pass123",
        },
    )
    assert restore.status_code == 200, restore.text
    new_token = restore.json()["access_token"]
    assert new_token

    # /auth/me with the new token works
    me = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {new_token}"},
    )
    assert me.status_code == 200


@pytest.mark.asyncio
async def test_restore_404_when_not_deleted(client: AsyncClient):
    """Restoring an account that isn't in trash returns 404."""
    await _register(client, username="lifecycle_not_deleted")
    resp = await client.post(
        "/api/v1/auth/me/restore",
        json={
            "email": "lifecycle_not_deleted@test.com",
            "password": "pass123",
        },
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_restore_wrong_password_401(client: AsyncClient):
    _, headers, _ = await _register(client, username="lifecycle_wrong_pw")
    await client.delete("/api/v1/auth/me", headers=headers)

    resp = await client.post(
        "/api/v1/auth/me/restore",
        json={
            "email": "lifecycle_wrong_pw@test.com",
            "password": "wrongpassword",
        },
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_sole_admin_cascades_to_entity(client: AsyncClient, db_session):
    """When the deleted user is the sole owner/admin of their entity,
    soft-delete cascades to the entity + its workspaces."""
    from packages.core.models.user import Entity
    from packages.core.models.workspace import Workspace

    _, headers, body = await _register(client, username="lifecycle_sole_admin")

    # Create a workspace under this entity
    ws_resp = await client.post(
        "/api/v1/workspaces",
        headers=headers,
        json={"name": "OnlyOne"},
    )
    ws_id = ws_resp.json()["id"]

    delete = await client.delete("/api/v1/auth/me", headers=headers)
    assert delete.status_code == 200
    assert delete.json()["entity_cascaded"] is True

    # Entity + workspace should both have deleted_at set
    entity = (await db_session.execute(select(Entity).where(Entity.id == body["entity_id"]))).scalar_one()
    assert entity.deleted_at is not None

    ws = (await db_session.execute(select(Workspace).where(Workspace.id == ws_id))).scalar_one()
    assert ws.deleted_at is not None


@pytest.mark.asyncio
async def test_non_sole_admin_does_not_cascade(client: AsyncClient, db_session):
    """If the deleted user has an admin peer, the entity stays
    active."""
    from packages.core.models.user import Entity, User
    from packages.core.services.auth_service import hash_password

    _, headers, body = await _register(
        client,
        username="lifecycle_admin_a",
        entity_name="Multi Admin Co",
    )
    entity_id = body["entity_id"]

    # Add a second admin directly via DB (no admin invite flow set up
    # in the test harness).
    peer = User(
        entity_id=entity_id,
        email="lifecycle_peer@test.com",
        display_name="Peer Admin",
        password_hash=hash_password("pass123"),
        role="admin",
        status="active",
    )
    db_session.add(peer)
    # Commit so the API request below (which runs in a separate
    # session) sees the peer when computing sole-admin status.
    await db_session.commit()

    delete = await client.delete("/api/v1/auth/me", headers=headers)
    assert delete.status_code == 200
    assert delete.json()["entity_cascaded"] is False

    entity = (await db_session.execute(select(Entity).where(Entity.id == entity_id))).scalar_one()
    assert entity.deleted_at is None


@pytest.mark.asyncio
async def test_admin_in_another_active_entity_still_prevents_cascade(db_session):
    """The active-entity pointer must not hide an admin membership elsewhere."""
    from packages.core.models.base import generate_ulid
    from packages.core.models.staff import Staff, StaffRole
    from packages.core.models.user import Entity, User, UserMembership
    from packages.core.services.auth_service import hash_password
    from packages.core.services.user_lifecycle import soft_delete_user

    target_entity = Entity(id=generate_ulid(), name="Target Entity")
    active_entity = Entity(id=generate_ulid(), name="Active Entity")
    deleting_owner = User(
        entity_id=target_entity.id,
        email="lifecycle-target-owner@test.com",
        display_name="Deleting Owner",
        password_hash=hash_password("pass123"),
        role="owner",
        status="active",
    )
    peer = User(
        entity_id=active_entity.id,
        email="lifecycle-switched-admin@test.com",
        display_name="Switched Admin",
        password_hash=hash_password("pass123"),
        role="member",
        status="active",
    )
    admin_role = StaffRole(
        entity_id=target_entity.id,
        name="admin",
        permissions=[],
        status="active",
    )
    db_session.add_all(
        [target_entity, active_entity, deleting_owner, peer, admin_role]
    )
    await db_session.flush()
    peer_staff = Staff(
        entity_id=target_entity.id,
        kind="employee",
        name=peer.display_name,
        email=peer.email,
        user_id=peer.id,
        role_id=admin_role.id,
        status="active",
    )
    db_session.add(peer_staff)
    await db_session.flush()
    db_session.add(
        UserMembership(
            id=generate_ulid(),
            user_id=peer.id,
            entity_id=target_entity.id,
            role="admin",
            status="active",
            staff_id=peer_staff.id,
        )
    )
    await db_session.flush()

    result = await soft_delete_user(db_session, deleting_owner.id)

    assert result["entity_cascaded"] is False
    assert target_entity.deleted_at is None


@pytest.mark.asyncio
async def test_purge_after_grace_window_anonymizes(client: AsyncClient, db_session):
    """Hard-purge: the user row is gone, but their tasks remain
    with `created_by` rewritten to the deleted-user sentinel."""
    from packages.core.models.base import generate_ulid
    from packages.core.models.chat_feedback import ChatMessageFeedback
    from packages.core.models.runtime_learning import RuntimeEvidence
    from packages.core.models.task import Conversation, Message, Task
    from packages.core.models.user import User
    from packages.core.models.workspace import Workspace
    from packages.core.services.user_lifecycle import (
        list_users_due_for_purge,
        purge_user,
        soft_delete_user,
    )

    _, headers, body = await _register(client, username="lifecycle_purge")
    user_id = body["user_id"]
    entity_id = body["entity_id"]

    # Create a task attributed to this user via creator_id (the
    # actual FK-shaped column on Task; TaskLog has the String(100)
    # ``created_by`` field that the sentinel rewrite covers).
    workspace = Workspace(
        id=generate_ulid(),
        entity_id=entity_id,
        name="Feedback workspace",
    )
    task = Task(
        id=generate_ulid(),
        entity_id=entity_id,
        title="Audit task",
        workspace_id=workspace.id,
        status="completed",
        creator_id=user_id,
    )
    conversation = Conversation(
        id=generate_ulid(),
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace.id,
        channel="web",
        scope="workspace_main",
    )
    message = Message(
        id=generate_ulid(),
        conversation_id=conversation.id,
        role="assistant",
        content="Private feedback preview",
        author_kind="agent",
        message_kind="agent_update",
        refs=[{"type": "task", "id": task.id}],
        meta={"feedback_target_kind": "task_completion"},
    )
    db_session.add_all([workspace, task, conversation, message])
    await db_session.flush()
    feedback = ChatMessageFeedback(
        entity_id=entity_id,
        user_id=user_id,
        conversation_id=conversation.id,
        message_id=message.id,
        target_kind="task_completion",
        target_id=task.id,
        task_id=task.id,
        rating="down",
        content_preview="Private feedback preview",
        mutation_sequence=1,
    )
    feedback_evidence = RuntimeEvidence(
        entity_id=entity_id,
        workspace_id=workspace.id,
        user_id=user_id,
        conversation_id=conversation.id,
        message_id=message.id,
        task_id=task.id,
        evidence_type="task_completion_feedback",
        source="workspace_chat",
        status="succeeded",
        summary="Private task feedback evidence",
        details={
            "rating": "down",
            "target_kind": "task_completion",
            "target_id": task.id,
            "task_id": task.id,
            "plan_id": None,
        },
        metrics={"helpful": 0},
    )
    db_session.add_all([feedback, feedback_evidence])
    await db_session.commit()
    task_id = task.id
    feedback_id = feedback.id
    feedback_evidence_id = feedback_evidence.id
    message_id = message.id

    await soft_delete_user(db_session, user_id)
    # Backdate deleted_at past grace window
    await db_session.execute(
        sa_update(User).where(User.id == user_id).values(deleted_at=datetime.now(timezone.utc) - timedelta(days=45))
    )
    await db_session.flush()

    due = await list_users_due_for_purge(db_session, grace_days=30)
    assert any(u.id == user_id for u in due)

    purged = await purge_user(db_session, user_id)
    assert purged is True

    # User row gone
    after = (await db_session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    assert after is None

    # Task survives, FK-shaped attribution NULLed (creator_id is a
    # String(26) FK, so the anonymization path NULLs it rather than
    # rewriting to the sentinel).
    surviving = (await db_session.execute(select(Task).where(Task.id == task_id))).scalar_one()
    assert surviving.creator_id is None
    assert await db_session.get(ChatMessageFeedback, feedback_id) is None
    assert await db_session.get(RuntimeEvidence, feedback_evidence_id) is None
    surviving_message = await db_session.get(Message, message_id)
    assert surviving_message is not None
    assert surviving_message.meta["feedback_target_kind"] == "task_completion"


@pytest.mark.asyncio
async def test_purge_detaches_live_automation_owner_and_prevents_regrowth(
    client: AsyncClient,
    db_session,
):
    from packages.core.ledger.adapters import record_automation_run_finished
    from packages.core.models.base import generate_ulid
    from packages.core.models.product_growth import ProductGrowthEvent
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.user import User
    from packages.core.models.workspace import Workspace, WorkspaceActivity
    from packages.core.services.auth_service import hash_password
    from packages.core.services.scheduler_service import create_scheduled_job
    from packages.core.services.user_lifecycle import purge_user, soft_delete_user

    _, _, body = await _register(
        client,
        username="lifecycle_automation_owner",
        entity_name="Automation Privacy Co",
    )
    user_id = body["user_id"]
    entity_id = body["entity_id"]
    peer = User(
        entity_id=entity_id,
        email=f"automation-peer-{generate_ulid()}@test.com",
        display_name="Automation Peer",
        password_hash=hash_password("pass123"),
        role="admin",
        status="active",
    )
    workspace = Workspace(
        id=generate_ulid(),
        entity_id=entity_id,
        name="Automation privacy workspace",
    )
    db_session.add_all([peer, workspace])
    await db_session.flush()
    activity = WorkspaceActivity(
        workspace_id=workspace.id,
        entity_id=entity_id,
        event_type="automation_created",
        summary="Created by a soon-to-be deleted user",
        user_id=user_id,
    )
    db_session.add(activity)
    job = await create_scheduled_job(
        db_session,
        entity_id,
        f"privacy-owner:{generate_ulid()}",
        "Privacy owner",
        workspace_id=workspace.id,
        user_id=user_id,
    )
    await db_session.commit()
    job_id = job.id
    activity_id = activity.id
    assert (await db_session.execute(
        select(ProductGrowthEvent).where(ProductGrowthEvent.user_id == user_id)
    )).scalars().all()

    await soft_delete_user(db_session, user_id)
    await db_session.execute(
        sa_update(User)
        .where(User.id == user_id)
        .values(
            deleted_at=datetime.now(timezone.utc) - timedelta(days=45)
        )
    )
    await db_session.flush()
    assert await purge_user(db_session, user_id) is True
    await db_session.commit()

    db_session.expire_all()
    surviving_job = await db_session.get(ScheduledJob, job_id)
    surviving_activity = await db_session.get(WorkspaceActivity, activity_id)
    assert surviving_job is not None and surviving_job.user_id is None
    assert surviving_activity is not None and surviving_activity.user_id is None
    assert (await db_session.execute(
        select(ProductGrowthEvent).where(ProductGrowthEvent.user_id == user_id)
    )).scalars().all() == []

    await record_automation_run_finished(
        db_session,
        surviving_job,
        run_id=generate_ulid(),
        status="completed",
    )
    await db_session.commit()
    assert (await db_session.execute(
        select(ProductGrowthEvent).where(ProductGrowthEvent.user_id == user_id)
    )).scalars().all() == []


@pytest.mark.asyncio
async def test_restore_uncascades_entity_workspaces(client: AsyncClient, db_session):
    """Restoring a sole-admin's account also un-soft-deletes their
    cascaded entity + workspaces."""
    from packages.core.models.user import Entity
    from packages.core.models.workspace import Workspace

    _, headers, body = await _register(client, username="lifecycle_restore_cascade")
    entity_id = body["entity_id"]
    ws_resp = await client.post(
        "/api/v1/workspaces",
        headers=headers,
        json={"name": "Coming back"},
    )
    ws_id = ws_resp.json()["id"]

    await client.delete("/api/v1/auth/me", headers=headers)

    restore = await client.post(
        "/api/v1/auth/me/restore",
        json={
            "email": "lifecycle_restore_cascade@test.com",
            "password": "pass123",
        },
    )
    assert restore.status_code == 200

    entity = (await db_session.execute(select(Entity).where(Entity.id == entity_id))).scalar_one()
    ws = (await db_session.execute(select(Workspace).where(Workspace.id == ws_id))).scalar_one()
    assert entity.deleted_at is None
    assert ws.deleted_at is None


@pytest.mark.asyncio
async def test_purge_user_deletes_only_owned_twilio_voice_sessions(db_session):
    from packages.core.models.base import generate_ulid
    from packages.core.models.channel import TwilioVoiceCallSession
    from packages.core.models.user import Entity, User
    from packages.core.services.auth_service import hash_password
    from packages.core.services.user_lifecycle import purge_user
    from packages.core.services.voice.call_sessions import create_call_session

    entity = Entity(id=generate_ulid(), name="Voice user purge")
    deleting_user = User(
        entity_id=entity.id,
        email="voice-user-purge@test.com",
        password_hash=hash_password("pass123"),
        role="member",
        status="active",
        deleted_at=datetime.now(timezone.utc),
    )
    surviving_user = User(
        entity_id=entity.id,
        email="voice-user-survives@test.com",
        password_hash=hash_password("pass123"),
        role="member",
        status="active",
    )
    db_session.add_all([entity, deleting_user, surviving_user])
    await db_session.flush()
    deleted_session, _ = await create_call_session(
        db_session,
        entity_id=entity.id,
        owner_user_id=deleting_user.id,
        channel_config_id=generate_ulid(),
        direction="outbound",
        call_sid="CA-user-purge-deleted",
        from_number="+14155550110",
        to_number="+14155550111",
    )
    surviving_session, _ = await create_call_session(
        db_session,
        entity_id=entity.id,
        owner_user_id=surviving_user.id,
        channel_config_id=generate_ulid(),
        direction="outbound",
        call_sid="CA-user-purge-survives",
        from_number="+14155550110",
        to_number="+14155550112",
    )
    await db_session.commit()

    assert await purge_user(db_session, deleting_user.id) is True

    assert await db_session.get(TwilioVoiceCallSession, deleted_session.id) is None
    assert await db_session.get(TwilioVoiceCallSession, surviving_session.id) is not None


@pytest.mark.asyncio
async def test_purge_last_user_deletes_unowned_entity_voice_sessions(db_session):
    from packages.core.models.base import generate_ulid
    from packages.core.models.channel import TwilioVoiceCallSession
    from packages.core.models.user import Entity, User
    from packages.core.services.auth_service import hash_password
    from packages.core.services.user_lifecycle import purge_user
    from packages.core.services.voice.call_sessions import create_call_session

    deleted_at = datetime.now(timezone.utc)
    entity = Entity(
        id=generate_ulid(),
        name="Voice entity purge",
        deleted_at=deleted_at,
    )
    user = User(
        entity_id=entity.id,
        email="voice-entity-purge@test.com",
        password_hash=hash_password("pass123"),
        role="owner",
        status="active",
        deleted_at=deleted_at,
    )
    db_session.add_all([entity, user])
    await db_session.flush()
    legacy_session, _ = await create_call_session(
        db_session,
        entity_id=entity.id,
        owner_user_id=None,
        channel_config_id=generate_ulid(),
        direction="inbound",
        call_sid="CA-entity-purge-legacy",
        from_number="+14155550111",
        to_number="+14155550110",
    )
    await db_session.commit()

    assert await purge_user(db_session, user.id) is True

    assert await db_session.get(TwilioVoiceCallSession, legacy_session.id) is None
    assert await db_session.get(Entity, entity.id) is None


@pytest.mark.asyncio
async def test_confirmed_self_deletion_purges_owned_knowledge_only(client, db_session, monkeypatch):
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import Document, DocumentFolder
    from packages.core.models.document_version import DocumentVersion
    from packages.core.models.permission import ResourceGrant, ResourceType
    from packages.core.models.user import User
    from packages.core.services import user_lifecycle as lifecycle

    _, headers, body = await _register(client, username="leaving_author", password="leaving-author-test-pass")
    user_id, entity_id = body["user_id"], body["entity_id"]
    peer = User(id=generate_ulid(), entity_id=entity_id, role="owner",
                email="keeping_author@test.com", password_hash="unused")
    folder = DocumentFolder(id=generate_ulid(), entity_id=entity_id, owner_id=user_id,
                            name="Private records", classification="restricted")
    private = Document(id=generate_ulid(), entity_id=entity_id, name="Shared by me",
                       owner_id=user_id, fs_path="knowledge/shared.txt")
    retained = Document(entity_id=entity_id, name="Company record", folder_id=folder.id,
                        owner_id=None, created_by=user_id, visibility="entity", client_visible=True)
    nested = DocumentFolder(entity_id=entity_id, parent_id=folder.id, owner_id=peer.id,
                            name="Notes", visibility="entity")
    shared = DocumentFolder(id=generate_ulid(), entity_id=entity_id, owner_id=user_id,
                            name="Company shelf", visibility="entity", client_visible=True)
    company_note = Document(entity_id=entity_id, name="Team handbook", folder_id=shared.id,
                            owner_id=None, visibility="entity", client_visible=True)
    db_session.add_all([peer, folder, private, retained, nested, shared, company_note,
                        DocumentFolder(entity_id=entity_id, owner_id=peer.id, name="Notes"),
                        DocumentVersion(document_id=private.id, version_number=1, name="Draft"),
                        ResourceGrant(entity_id=entity_id, resource_type=ResourceType.DOCUMENT,
                                      resource_id=private.id, subject_type="user", subject_id=peer.id,
                                      capabilities=["view"], granted_at=datetime.now(timezone.utc))])
    await db_session.commit()
    delete = await client.delete("/api/v1/auth/me/including-owned-knowledge", headers=headers)
    assert delete.status_code == 200, delete.text
    user = await db_session.get(User, user_id, populate_existing=True)
    assert user.deleted_at
    assert not await lifecycle.purge_user(db_session, user_id)
    assert await db_session.get(Document, private.id)
    monkeypatch.setattr(lifecycle, "USER_PURGE_GRACE_DAYS", 0)
    assert await lifecycle.purge_user(db_session, user_id)
    await db_session.commit()
    assert not await lifecycle.purge_user(db_session, user_id)
    assert not await db_session.get(Document, private.id)
    assert not await db_session.get(DocumentFolder, folder.id)
    assert not await db_session.scalar(select(DocumentVersion.id).where(DocumentVersion.document_id == private.id))
    assert not await db_session.scalar(select(ResourceGrant.id).where(ResourceGrant.resource_id == private.id))
    await db_session.refresh(retained)
    await db_session.refresh(nested)
    assert (retained.owner_id, retained.folder_id, retained.visibility, retained.classification,
            retained.client_visible) == (None, None, "private", "restricted", False)
    assert nested.owner_id == peer.id and nested.parent_id is None and nested.name != "Notes"
    await db_session.refresh(company_note)
    assert (company_note.folder_id, company_note.visibility, company_note.client_visible) == (None, "entity", True)


@pytest.mark.asyncio
async def test_self_transfer_and_deletion_are_scoped_to_the_confirmed_action(client, db_session, monkeypatch):
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import Document, DocumentFolder
    from packages.core.models.user import Entity, User, UserMembership
    from packages.core.services import user_lifecycle as lifecycle

    password = "transferring-author-test-pass"
    _, headers, body = await _register(client, username="transferring_author", password=password)
    uid, eid = body["user_id"], body["entity_id"]
    other = Entity(id=generate_ulid(), name="Second company")
    peer = User(id=generate_ulid(), entity_id=eid, email="transferring_peer@test.com", password_hash="unused", role="owner")
    restricted = DocumentFolder(id=generate_ulid(), entity_id=eid, owner_id=peer.id, name="Restricted",
                                classification="restricted")
    company = Document(entity_id=eid, owner_id=uid, name="Hand over", created_by=uid,
                       folder_id=restricted.id, client_visible=True)
    personal = Document(entity_id=other.id, owner_id=uid, name="Do not hand over")
    db_session.add_all([other, peer, restricted, company, personal, UserMembership(
        entity_id=other.id, user_id=uid, role="member", status="active",
    )])
    await db_session.commit()
    route = "/api/v1/auth/me/transfer-knowledge"
    assert (await client.post(route, headers=headers, json={"entity_id": other.id})).status_code == 403
    response = await client.post(route, headers=headers, json={"entity_id": eid})
    assert response.status_code == 200, response.text
    assert response.json() == {"documents_transferred": 1, "folders_transferred": 0}
    await db_session.refresh(company)
    await db_session.refresh(personal)
    assert company.owner_id is None and company.created_by == uid
    assert company.folder_id is None and company.classification == "restricted" and not company.client_visible
    assert personal.owner_id == uid

    deletion = "/api/v1/auth/me/including-owned-knowledge"
    assert (await client.delete(deletion, headers=headers)).status_code == 200
    old_request = (await db_session.get(User, uid, populate_existing=True)).deleted_at
    async def restore():
        result = await client.post("/api/v1/auth/me/restore", json={
            "email": "transferring_author@test.com", "password": password,
        })
        assert result.status_code == 200, result.text
        return {"Authorization": f"Bearer {result.json()['access_token']}"}

    headers = await restore()
    assert not await lifecycle.purge_user(db_session, uid, expected_deleted_at=old_request)
    await db_session.rollback()  # worker releases its candidate row lock
    assert (await client.delete("/api/v1/auth/me", headers=headers)).status_code == 200
    monkeypatch.setattr(lifecycle, "USER_PURGE_GRACE_DAYS", 0)
    assert not await lifecycle.purge_user(db_session, uid)
    await db_session.rollback()
    headers = await restore()
    assert (await client.delete(deletion, headers=headers)).status_code == 200
    assert not await lifecycle.purge_user(db_session, uid, expected_deleted_at=old_request)
    assert await lifecycle.purge_user(db_session, uid)
    await db_session.commit()
    assert not await db_session.scalar(select(Document.id).where(Document.owner_id == uid))
    assert await db_session.scalar(select(Document.id).where(Document.entity_id == eid, Document.name == "Hand over"))


@pytest.mark.asyncio
async def test_purge_last_user_removes_all_entity_knowledge(db_session):
    """Terminal entity deletion owns every Knowledge projection, not just a Workspace."""
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import (
        Document,
        DocumentChunk,
        DocumentFolder,
        DocumentGroup,
        DocumentGroupMember,
    )
    from packages.core.models.document_version import DocumentVersion
    from packages.core.models.artifact_purge import WorkspaceArtifactPurgeJob
    from packages.core.models.permission import (
        ResourceGrant,
        ResourceGrantPending,
        ResourceType,
        Share,
    )
    from packages.core.models.user import Entity, User
    from packages.core.services.auth_service import hash_password
    from packages.core.services.user_lifecycle import purge_user

    deleted_at = datetime.now(timezone.utc)
    entity = Entity(
        id=generate_ulid(),
        name="Knowledge entity purge",
        deleted_at=deleted_at,
    )
    user = User(
        entity_id=entity.id,
        email="knowledge-entity-purge@test.com",
        password_hash=hash_password("pass123"),
        role="owner",
        status="active",
        deleted_at=deleted_at,
    )
    root_folder = DocumentFolder(
        entity_id=entity.id,
        name="Root knowledge",
        owner_id=user.id,
    )
    workspace_folder = DocumentFolder(
        entity_id=entity.id,
        name="Retained workspace folder",
        owner_id=user.id,
    )
    root_document = Document(
        entity_id=entity.id,
        name="Root document",
        owner_id=user.id,
        folder_id=root_folder.id,
        fs_path="knowledge/root.txt",
    )
    trashed_document = Document(
        entity_id=entity.id,
        name="Trashed document",
        owner_id=user.id,
        is_trashed=True,
        trashed_at=deleted_at,
        fs_path="knowledge/trashed.txt",
    )
    workspace_document = Document(
        entity_id=entity.id,
        name="Workspace document",
        owner_id=user.id,
        folder_id=workspace_folder.id,
        fs_path="artifacts/workspace-document.txt",
    )
    group = DocumentGroup(entity_id=entity.id, name="Knowledge group")
    db_session.add_all([
        entity,
        user,
        root_folder,
        workspace_folder,
        root_document,
        trashed_document,
        workspace_document,
        group,
    ])
    await db_session.flush()
    db_session.add_all([
        DocumentChunk(document_id=root_document.id, chunk_index=0, content="root"),
        DocumentVersion(
            document_id=trashed_document.id,
            version_number=1,
            name="Trashed document",
            fs_path=".versions/documents/trashed",
        ),
        DocumentGroupMember(document_id=workspace_document.id, group_id=group.id),
        ResourceGrant(
            entity_id=entity.id,
            resource_type=ResourceType.DOCUMENT,
            resource_id=root_document.id,
            subject_type="user",
            subject_id=user.id,
            capabilities=["view"],
            granted_at=deleted_at,
        ),
        ResourceGrantPending(
            entity_id=entity.id,
            resource_type=ResourceType.DOCUMENT_FOLDER,
            resource_id=root_folder.id,
            requester_user_id=user.id,
            requested_capabilities=["view"],
        ),
        Share(
            entity_id=entity.id,
            resource_type=ResourceType.DOCUMENT,
            resource_id=trashed_document.id,
            token_hash=f"knowledge-purge-{generate_ulid()}",
            created_by=user.id,
            created_at=deleted_at,
        ),
    ])
    await db_session.commit()

    assert await purge_user(db_session, user.id) is True
    await db_session.commit()

    document_ids = {
        root_document.id,
        trashed_document.id,
        workspace_document.id,
    }
    assert (await db_session.execute(select(Document).where(
        Document.entity_id == entity.id,
    ))).scalars().all() == []
    assert (await db_session.execute(select(DocumentFolder).where(
        DocumentFolder.entity_id == entity.id,
    ))).scalars().all() == []
    assert (await db_session.execute(select(DocumentGroup).where(
        DocumentGroup.entity_id == entity.id,
    ))).scalars().all() == []
    assert (await db_session.execute(select(DocumentChunk).where(
        DocumentChunk.document_id.in_(document_ids),
    ))).scalars().all() == []
    assert (await db_session.execute(select(DocumentVersion).where(
        DocumentVersion.document_id.in_(document_ids),
    ))).scalars().all() == []
    assert (await db_session.execute(select(DocumentGroupMember).where(
        DocumentGroupMember.document_id.in_(document_ids),
    ))).scalars().all() == []
    for model in (ResourceGrant, ResourceGrantPending, Share):
        assert (await db_session.execute(select(model).where(
            model.entity_id == entity.id,
        ))).scalars().all() == []
    assert await db_session.get(Entity, entity.id) is None
    cleanup_paths = set((await db_session.execute(
        select(WorkspaceArtifactPurgeJob.storage_base).where(
            WorkspaceArtifactPurgeJob.entity_id == entity.id,
            WorkspaceArtifactPurgeJob.target_kind == "file",
        )
    )).scalars())
    assert {
        "knowledge/root.txt", "knowledge/trashed.txt",
        "artifacts/workspace-document.txt", ".versions/documents/trashed",
    } <= cleanup_paths


@pytest.mark.asyncio
async def test_purge_user_rechecks_entity_after_concurrent_restore(
    db_session,
    monkeypatch,
):
    import asyncio

    import packages.core.database as database
    import packages.core.services.apify_collections as apify_collections
    import packages.core.services.user_lifecycle as user_lifecycle
    from packages.core.models.artifact_purge import WorkspaceArtifactPurgeJob
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import Document
    from packages.core.models.user import Entity, User
    from packages.core.services.auth_service import hash_password

    deleted_at = datetime.now(timezone.utc)
    entity = Entity(
        id=generate_ulid(),
        name="Concurrent Entity restore",
        deleted_at=deleted_at,
    )
    user = User(
        entity_id=entity.id,
        email="concurrent-entity-restore@test.com",
        password_hash=hash_password("pass123"),
        role="owner",
        status="active",
        deleted_at=deleted_at,
    )
    document = Document(
        entity_id=entity.id,
        name="Retained after restore",
        fs_path="knowledge/retained.txt",
    )
    db_session.add_all([entity, user, document])
    await db_session.commit()
    entity_id = entity.id
    user_id = user.id
    document_id = document.id

    guard_entered = asyncio.Event()
    continue_guard = asyncio.Event()
    original_guard = apify_collections.guard_collection_purge

    async def pause_before_entity_guard(
        db,
        *,
        entity_id,
        workspace_id=None,
        user_id=None,
    ):
        guard_entered.set()
        await continue_guard.wait()
        return await original_guard(
            db,
            entity_id=entity_id,
            workspace_id=workspace_id,
            user_id=user_id,
        )

    monkeypatch.setattr(
        apify_collections,
        "guard_collection_purge",
        pause_before_entity_guard,
    )
    purge_task = asyncio.create_task(user_lifecycle.purge_user(db_session, user_id))
    await asyncio.wait_for(guard_entered.wait(), timeout=5)

    async with database.async_session() as restoring_db:
        restored_entity = await restoring_db.get(Entity, entity_id)
        assert restored_entity is not None
        restored_entity.deleted_at = None
        await restoring_db.commit()

    continue_guard.set()
    assert await asyncio.wait_for(purge_task, timeout=5) is True
    await db_session.commit()

    db_session.expire_all()
    restored_entity = await db_session.get(Entity, entity_id)
    retained_document = await db_session.get(Document, document_id)
    assert restored_entity is not None
    assert restored_entity.deleted_at is None
    assert retained_document is not None
    assert (await db_session.execute(select(WorkspaceArtifactPurgeJob).where(
        WorkspaceArtifactPurgeJob.entity_id == entity_id,
    ))).scalars().all() == []
