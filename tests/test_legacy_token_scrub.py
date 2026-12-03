"""The one-time scrub of plaintext invite and portal secrets."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from packages.core.models.base import generate_ulid
from packages.core.models.notification import Notification
from packages.core.models.people import Client
from packages.core.models.staff import Staff
from packages.core.services.legacy_token_scrub import scrub_legacy_access_tokens
from packages.core.services.portal_service import authenticate_portal


@pytest.mark.asyncio
async def test_scrub_removes_plaintext_invite_and_portal_secrets_idempotently(client: AsyncClient, db_session):
    # Catches: a dry run that writes, plaintext invite tokens or invite URLs
    # left in Staff/notification rows, a received notification losing the
    # invite it names, a portal client locked out (or its plaintext kept), and
    # a second run that still finds work.
    register = await client.post("/api/v1/auth/register", json={
        "username": "scrub_owner", "email": "scrub_owner@test.com", "password": "pass123",
        "entity_name": "Scrub Corp",
    })
    assert register.status_code == 200, register.text
    entity_id, user_id = register.json()["entity_id"], register.json()["user_id"]

    invite_token = "legacy-invite-plaintext-0123456789"
    portal_token = "legacy-portal-plaintext-0123456789"
    staff = Staff(
        id=generate_ulid(), entity_id=entity_id, name="Legacy invitee", email="legacy-scrub@test.com",
        status="invited", meta={"invite_token": invite_token, "workspace_ids": []},
    )
    received = Notification(
        entity_id=entity_id, user_id=user_id, type="team_invite_received", title="Invite",
        meta={
            "invite_token": invite_token,
            "invite_url": f"https://app.test/login?invite_token={invite_token}",
            "link": f"/login?invite_token={invite_token}&next=%2Fteam",
            "entity_name": "Scrub Corp",
        },
    )
    sent = Notification(
        entity_id=entity_id, user_id=user_id, type="team_invite_sent", title="Invite sent",
        meta={"invite_url": f"https://app.test/login?invite_token={invite_token}", "link": "/team"},
    )
    portal_client = Client(entity_id=entity_id, name="Legacy portal", meta={"portal_token": portal_token, "x": 1})
    db_session.add_all([staff, received, sent, portal_client])
    await db_session.commit()

    dry = await scrub_legacy_access_tokens(db_session, apply=False)
    assert staff.id in dry.staff_ids
    assert {received.id, sent.id} <= set(dry.notification_ids)
    assert portal_client.id in dry.client_ids
    await db_session.rollback()
    await db_session.refresh(staff)
    assert staff.meta["invite_token"] == invite_token  # the dry run wrote nothing

    now = datetime.now(timezone.utc)
    applied = await scrub_legacy_access_tokens(db_session, apply=True, now=now)
    assert applied.counts() == dry.counts()
    await db_session.commit()

    for row in (staff, received, sent, portal_client):
        await db_session.refresh(row)
    assert "invite_token" not in staff.meta and staff.meta["workspace_ids"] == []
    for row in (received, sent):
        assert invite_token not in str(row.meta)
    assert received.meta["invite_id"] == staff.id
    assert received.meta["link"] == f"/account?team_invite_id={staff.id}"
    assert received.meta["entity_name"] == "Scrub Corp"
    assert sent.meta["link"] == "/team"
    assert portal_token not in str(portal_client.meta)
    assert portal_client.meta["portal_token_hash"] == hashlib.sha256(portal_token.encode()).hexdigest()
    assert portal_client.meta["x"] == 1
    expires = datetime.fromisoformat(portal_client.meta["portal_token_expires_at"])
    assert now + timedelta(days=29) < expires <= now + timedelta(days=30)
    assert (await authenticate_portal(db_session, portal_token)).id == portal_client.id

    again = await scrub_legacy_access_tokens(db_session, apply=False)
    assert not any(again.counts().values())
