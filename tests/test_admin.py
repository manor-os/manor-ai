"""E2E tests: audit logs, entity settings, user preferences."""

import asyncio

import pytest
from httpx import AsyncClient

from packages.core.constants.plans import DEFAULT_PLAN_ID


async def _auth(client: AsyncClient, username: str = "adminuser") -> dict:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@test.com",
            "password": "pass123-long",
            "entity_name": f"{username} Corp",
        },
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ── Audit logs ──


@pytest.mark.asyncio
async def test_audit_log_created(client: AsyncClient):
    headers = await _auth(client)
    resp = await client.post(
        "/api/v1/admin/audit-logs",
        headers=headers,
        json={
            "action": "task.create",
            "resource_type": "task",
            "resource_id": "01ABC",
            "details": {"name": "My Task"},
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["action"] == "task.create"
    assert data["resource_type"] == "task"
    assert data["resource_id"] == "01ABC"
    assert data["details"] == {"name": "My Task"}
    assert data["id"]  # ULID present


@pytest.mark.asyncio
async def test_list_audit_logs_filtered(client: AsyncClient):
    headers = await _auth(client)
    # Create several entries
    await client.post(
        "/api/v1/admin/audit-logs",
        headers=headers,
        json={
            "action": "task.create",
            "resource_type": "task",
        },
    )
    await client.post(
        "/api/v1/admin/audit-logs",
        headers=headers,
        json={
            "action": "agent.update",
            "resource_type": "agent",
        },
    )
    await client.post(
        "/api/v1/admin/audit-logs",
        headers=headers,
        json={
            "action": "task.delete",
            "resource_type": "task",
        },
    )

    # No filter — all 3
    resp = await client.get("/api/v1/admin/audit-logs", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["total"] == 3

    # Filter by resource_type
    resp = await client.get(
        "/api/v1/admin/audit-logs",
        headers=headers,
        params={
            "resource_type": "task",
        },
    )
    assert resp.json()["total"] == 2

    # Filter by action
    resp = await client.get(
        "/api/v1/admin/audit-logs",
        headers=headers,
        params={
            "action": "agent.update",
        },
    )
    assert resp.json()["total"] == 1
    assert resp.json()["items"][0]["action"] == "agent.update"


# ── Entity settings ──


@pytest.mark.asyncio
async def test_entity_settings_crud(client: AsyncClient):
    headers = await _auth(client)

    # New entities carry the default OSS/free plan setting.
    resp = await client.get("/api/v1/admin/settings", headers=headers)
    assert resp.status_code == 200
    initial = resp.json()["settings"]
    assert initial == {"plan": DEFAULT_PLAN_ID, "approval_defaults": {
        "revision": 1, "policy": {"mode": "risk_based", "rules": []},
    }}

    # Set some values
    resp = await client.put(
        "/api/v1/admin/settings",
        headers=headers,
        json={
            "theme": "dark",
            "language": "en",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["settings"] == {**initial, "theme": "dark", "language": "en"}

    # Read back
    resp = await client.get("/api/v1/admin/settings", headers=headers)
    assert resp.json()["settings"]["theme"] == "dark"


@pytest.mark.asyncio
async def test_settings_merge(client: AsyncClient):
    """Update preserves existing keys (partial merge)."""
    headers = await _auth(client)

    # First update
    await client.put(
        "/api/v1/admin/settings",
        headers=headers,
        json={
            "theme": "dark",
            "language": "en",
        },
    )

    # Second update — adds new key, keeps existing
    resp = await client.put(
        "/api/v1/admin/settings",
        headers=headers,
        json={
            "notifications": True,
            "theme": "light",
        },
    )
    settings = resp.json()["settings"]
    assert settings["language"] == "en"  # preserved
    assert settings["notifications"] is True  # added
    assert settings["theme"] == "light"  # overwritten




@pytest.mark.asyncio
async def test_entity_settings_are_read_from_the_transaction_not_cache(
    db_session,
    monkeypatch,
):
    from packages.core.models.base import generate_ulid
    from packages.core.models.user import Entity
    from packages.core.services import settings_service

    entity = Entity(
        id=generate_ulid(),
        name="Transaction-local Settings Org",
        settings={"fresh": "database"},
    )
    db_session.add(entity)
    await db_session.commit()

    async def _cache_must_not_be_read(*_args, **_kwargs):
        raise AssertionError("entity settings must not read the shared cache")

    async def _cache_must_not_be_written(*_args, **_kwargs):
        raise AssertionError("entity settings must not write the shared cache")

    monkeypatch.setattr(settings_service.cache, "get", _cache_must_not_be_read)
    monkeypatch.setattr(settings_service.cache, "set", _cache_must_not_be_written)

    settings = await settings_service.get_entity_settings(
        db_session,
        entity.id,
    )

    assert settings == {"fresh": "database"}


# ── User preferences ──


@pytest.mark.asyncio
async def test_user_preferences_crud(client: AsyncClient):
    headers = await _auth(client)

    # Creation provisions one inherited personal approval branch.
    resp = await client.get("/api/v1/admin/preferences", headers=headers)
    assert resp.status_code == 200
    initial = resp.json()["preferences"]
    assert set(initial) == {"approval_policy"}
    branches = initial["approval_policy"]
    assert len(branches) == 1
    entity_id, binding = next(iter(branches.items()))
    assert binding == {"root_entity_id": entity_id, "revision": 1, "policy": {"mode": None, "rules": []}}

    # Set preferences
    resp = await client.put(
        "/api/v1/admin/preferences",
        headers=headers,
        json={
            "sidebar_collapsed": True,
            "font_size": 14,
        },
    )
    assert resp.status_code == 200
    prefs = resp.json()["preferences"]
    assert prefs["approval_policy"] == initial["approval_policy"]
    assert prefs["sidebar_collapsed"] is True
    assert prefs["font_size"] == 14

    # Merge — preserves existing
    resp = await client.put(
        "/api/v1/admin/preferences",
        headers=headers,
        json={
            "font_size": 16,
            "color": "blue",
        },
    )
    prefs = resp.json()["preferences"]
    assert prefs["sidebar_collapsed"] is True  # preserved
    assert prefs["font_size"] == 16  # overwritten
    assert prefs["color"] == "blue"  # added


@pytest.mark.asyncio
async def test_developer_view_turns_on_once_and_respects_a_person_who_switched_it_off(
    client: AsyncClient, db_session,
):
    from packages.core.services.developer_view import turn_on_developer_view_once

    headers = await _auth(client, "devviewuser")
    user_id = (await client.get("/api/v1/auth/me", headers=headers)).json()["id"]
    before = (await client.get("/api/v1/admin/preferences", headers=headers)).json()["preferences"]
    assert "developer_view" not in before

    assert await turn_on_developer_view_once(db_session, user_id) is True
    await db_session.commit()
    prefs = (await client.get("/api/v1/admin/preferences", headers=headers)).json()["preferences"]
    assert prefs["developer_view"] is True
    assert prefs["approval_policy"] == before["approval_policy"]  # nothing else is touched

    # The person switches it off; connecting another tool must not switch it back on.
    await client.put("/api/v1/admin/preferences", headers=headers, json={"developer_view": False})
    assert await turn_on_developer_view_once(db_session, user_id) is False
    await db_session.commit()
    prefs = (await client.get("/api/v1/admin/preferences", headers=headers)).json()["preferences"]
    assert prefs["developer_view"] is False


# ── Isolation ──


@pytest.mark.asyncio
async def test_admin_isolation(client: AsyncClient):
    """Audit logs are scoped to entity — user B cannot see user A's logs."""
    headers_a = await _auth(client, "user_a")
    headers_b = await _auth(client, "user_b")

    # User A creates an audit entry
    await client.post(
        "/api/v1/admin/audit-logs",
        headers=headers_a,
        json={
            "action": "secret.action",
            "resource_type": "secret",
        },
    )

    # User A sees it
    resp = await client.get("/api/v1/admin/audit-logs", headers=headers_a)
    assert resp.json()["total"] == 1

    # User B sees nothing (different entity)
    resp = await client.get("/api/v1/admin/audit-logs", headers=headers_b)
    assert resp.json()["total"] == 0
