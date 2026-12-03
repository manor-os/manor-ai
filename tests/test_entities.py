"""E2E tests: entity management."""

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.oss_regression


async def _register(client: AsyncClient, username: str = "testuser") -> dict:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@test.com",
            "password": "pass123",
            "entity_name": "Test Corp",
        },
    )
    return resp.json()


@pytest.mark.asyncio
async def test_get_entity(client: AsyncClient):
    reg = await _register(client)
    resp = await client.get(
        "/api/v1/entities/me",
        headers={
            "Authorization": f"Bearer {reg['access_token']}",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == reg["entity_id"]
    assert data["name"] == "Test Corp"


@pytest.mark.asyncio
async def test_update_entity(client: AsyncClient):
    reg = await _register(client)
    headers = {"Authorization": f"Bearer {reg['access_token']}"}

    resp = await client.put(
        "/api/v1/entities/me",
        headers=headers,
        json={
            "name": "Updated Corp",
            "address": "123 Main St",
            "llm_model": "anthropic/claude-opus-4",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "Updated Corp"
    assert data["address"] == "123 Main St"
    assert data["llm_model"] == "anthropic/claude-opus-4"

    # Verify persisted
    resp2 = await client.get("/api/v1/entities/me", headers=headers)
    assert resp2.json()["name"] == "Updated Corp"


@pytest.mark.asyncio
async def test_get_entity_no_auth(client: AsyncClient):
    resp = await client.get("/api/v1/entities/me")
    assert resp.status_code == 401


def test_member_view_of_settings_has_no_model_keys_and_a_round_trip_keeps_them():
    """Every member reads company settings; the keys in them stay with their own routes."""
    from packages.core.services.byok_provider_keys import settings_without_model_keys, with_model_keys_kept

    stored = {
        "timezone": "UTC",
        "llm_provider_keys": {"openai": {"api_key": "sk-company-key", "updated_at": "2026-01-01"}},
        "llm_custom_endpoints": {"e1": {"name": "relay", "base_url": "https://r.example", "api_key": "relay-key"}},
        "llm_api_keys": {"primary": "sk-legacy-role-key"},
        "llm_api_key": "sk-legacy-key",
    }

    visible = settings_without_model_keys(stored)

    assert "key" not in str(visible).replace("llm_provider_keys", "").replace("api_keys", "")
    assert visible["timezone"] == "UTC"
    assert visible["llm_provider_keys"]["openai"] == {"updated_at": "2026-01-01"}

    # A client that edits what it read and sends it back neither erases nor sets a key.
    sent_back = {**visible, "timezone": "Asia/Shanghai", "llm_api_key": "sk-attacker"}
    saved = with_model_keys_kept(stored, sent_back)
    assert saved["timezone"] == "Asia/Shanghai"
    assert {k: saved[k] for k in stored if k != "timezone"} == {k: stored[k] for k in stored if k != "timezone"}
