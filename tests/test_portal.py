"""E2E tests: client portal — token auth, tickets, comments."""

import pytest
from httpx import AsyncClient


async def _auth(client: AsyncClient, username: str = "portaladmin") -> dict:
    """Register a user and return JWT auth headers."""
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@test.com",
            "password": "pass123",
            "entity_name": "Portal Corp",
        },
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _create_client_and_token(client: AsyncClient, headers: dict, name: str = "Acme Inc") -> tuple[str, str]:
    """Create a client and generate a portal token. Returns (client_id, token)."""
    resp = await client.post("/api/v1/clients", headers=headers, json={"name": name})
    client_id = resp.json()["id"]

    resp = await client.post(f"/api/v1/portal/tokens/{client_id}", headers=headers)
    assert resp.status_code == 200
    token = resp.json()["token"]
    return client_id, token


@pytest.mark.asyncio
async def test_generate_portal_token(client: AsyncClient):
    """Admin creates a portal token for a client."""
    headers = await _auth(client, "ptk1")
    resp = await client.post("/api/v1/clients", headers=headers, json={"name": "Token Client"})
    assert resp.status_code == 201
    client_id = resp.json()["id"]

    resp = await client.post(f"/api/v1/portal/tokens/{client_id}", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["client_id"] == client_id
    assert len(data["token"]) > 20


@pytest.mark.asyncio
async def test_submit_ticket(client: AsyncClient):
    """Client submits a ticket via portal token."""
    headers = await _auth(client, "ptk2")
    _, token = await _create_client_and_token(client, headers, "Ticket Client")

    portal_headers = {"X-Portal-Token": token}
    resp = await client.post(
        "/api/v1/portal/tickets",
        headers=portal_headers,
        json={
            "title": "My printer is broken",
            "description": "It keeps jamming on page 2",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["title"] == "My printer is broken"
    assert data["status"] == "pending"
    assert data["task_type"] == "client_ticket"
    assert data["details"]["source"] == "portal"


@pytest.mark.asyncio
async def test_list_client_tickets(client: AsyncClient):
    """Submit 2 tickets, list them, verify count."""
    headers = await _auth(client, "ptk3")
    _, token = await _create_client_and_token(client, headers, "List Client")

    portal_headers = {"X-Portal-Token": token}
    await client.post("/api/v1/portal/tickets", headers=portal_headers, json={"title": "Ticket A"})
    await client.post("/api/v1/portal/tickets", headers=portal_headers, json={"title": "Ticket B"})

    resp = await client.get("/api/v1/portal/tickets", headers=portal_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    titles = {t["title"] for t in data}
    assert titles == {"Ticket A", "Ticket B"}


@pytest.mark.asyncio
async def test_ticket_comment(client: AsyncClient):
    """Submit a ticket, add a comment, verify the comment."""
    headers = await _auth(client, "ptk4")
    _, token = await _create_client_and_token(client, headers, "Comment Client")

    portal_headers = {"X-Portal-Token": token}
    resp = await client.post(
        "/api/v1/portal/tickets",
        headers=portal_headers,
        json={
            "title": "Need help",
        },
    )
    ticket_id = resp.json()["id"]

    resp = await client.post(
        f"/api/v1/portal/tickets/{ticket_id}/comments",
        headers=portal_headers,
        json={"content": "Any update on this?"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["content"] == "Any update on this?"
    assert data["id"]


@pytest.mark.asyncio
async def test_invalid_portal_token(client: AsyncClient):
    """Using an invalid token returns 401."""
    portal_headers = {"X-Portal-Token": "totally-bogus-token"}

    resp = await client.get("/api/v1/portal/tickets", headers=portal_headers)
    assert resp.status_code == 401

    resp = await client.post(
        "/api/v1/portal/tickets",
        headers=portal_headers,
        json={
            "title": "Should fail",
        },
    )
    assert resp.status_code == 401

    resp = await client.get("/api/v1/portal/profile", headers=portal_headers)
    assert resp.status_code == 401


async def _teammate_headers(client: AsyncClient, owner_headers: dict, name: str, role: str) -> dict:
    """A same-entity teammate holding a system role (member, admin)."""
    from auth_helpers import set_password_from_link

    roles = (await client.get("/api/v1/staff/roles", headers=owner_headers)).json()
    member_role = next(row for row in roles if row["name"].lower() == role)
    staff = await client.post(
        "/api/v1/staff",
        headers=owner_headers,
        json={"name": name, "email": f"{name}@test.com", "role_id": member_role["id"]},
    )
    assert staff.status_code == 201, staff.text
    account = await client.post(f"/api/v1/staff/{staff.json()['id']}/create-account", headers=owner_headers)
    assert account.status_code == 201, account.text
    password = await set_password_from_link(client, account)
    login = await client.post("/api/v1/auth/login", json={"email": f"{name}@test.com", "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


@pytest.mark.asyncio
async def test_portal_token_issuance_requires_admin_settings(client: AsyncClient):
    # Catches: any signed-in teammate minting or revoking an outside party's
    # portal credential, and an admin reaching another entity's client.
    owner_headers = await _auth(client, "ptk_perm_owner")
    member_headers = await _teammate_headers(client, owner_headers, "ptk_perm_member", "member")
    admin_headers = await _teammate_headers(client, owner_headers, "ptk_perm_admin", "admin")
    client_id = (await client.post("/api/v1/clients", headers=owner_headers, json={"name": "Perm"})).json()["id"]

    assert (await client.post(f"/api/v1/portal/tokens/{client_id}", headers=member_headers)).status_code == 403
    assert (await client.delete(f"/api/v1/portal/tokens/{client_id}", headers=member_headers)).status_code == 403
    for headers in (admin_headers, owner_headers):
        issued = await client.post(f"/api/v1/portal/tokens/{client_id}", headers=headers)
        assert issued.status_code == 200, issued.text
        assert (await client.delete(f"/api/v1/portal/tokens/{client_id}", headers=headers)).status_code == 204

    other_headers = await _auth(client, "ptk_perm_other")
    assert (await client.post(f"/api/v1/portal/tokens/{client_id}", headers=other_headers)).status_code == 404
    assert (await client.delete(f"/api/v1/portal/tokens/{client_id}", headers=other_headers)).status_code == 404


@pytest.mark.asyncio
async def test_portal_tokens_are_hashed_expire_rotate_and_convert_legacy(client: AsyncClient, db_session):
    # Catches: a plaintext portal token at rest, a token that never expires,
    # rotation that leaves the old token working, and a pre-hashing plaintext
    # token that is neither accepted nor converted to a digest.
    import hashlib
    from datetime import datetime, timedelta, timezone

    from packages.core.models.people import Client

    headers = await _auth(client, "ptk_hash")
    client_id, token = await _create_client_and_token(client, headers, "Hashed Client")
    row = await db_session.get(Client, client_id)
    assert row.meta["portal_token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(row.meta)
    remaining = datetime.fromisoformat(row.meta["portal_token_expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(days=29, hours=23) < remaining <= timedelta(days=30)
    assert (await client.get("/api/v1/portal/profile", headers={"X-Portal-Token": token})).status_code == 200

    # The client rotates its own token: the new one works, the old one stops.
    rotated = await client.post("/api/v1/portal/token/rotate", headers={"X-Portal-Token": token})
    assert rotated.status_code == 200, rotated.text
    fresh = rotated.json()["token"]
    assert fresh != token and rotated.json()["expires_at"]
    assert (await client.get("/api/v1/portal/profile", headers={"X-Portal-Token": token})).status_code == 401
    assert (await client.get("/api/v1/portal/profile", headers={"X-Portal-Token": fresh})).status_code == 200

    # An expired token is refused.
    await db_session.refresh(row)
    expired_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    row.meta = {**row.meta, "portal_token_expires_at": expired_at}
    await db_session.commit()
    assert (await client.get("/api/v1/portal/profile", headers={"X-Portal-Token": fresh})).status_code == 401

    # A token stored before hashing works and is converted to a digest on first use.
    legacy_token = "legacy-plaintext-portal-token-0123456789"
    row.meta = {"portal_token": legacy_token}
    await db_session.commit()
    legacy_headers = {"X-Portal-Token": legacy_token}
    assert (await client.get("/api/v1/portal/profile", headers=legacy_headers)).status_code == 200
    await db_session.refresh(row)
    assert "portal_token" not in row.meta
    assert row.meta["portal_token_hash"] == hashlib.sha256(legacy_token.encode()).hexdigest()
    legacy_expiry = datetime.fromisoformat(row.meta["portal_token_expires_at"])
    assert legacy_expiry > datetime.now(timezone.utc) + timedelta(days=29)
    assert (await client.get("/api/v1/portal/profile", headers=legacy_headers)).status_code == 200
