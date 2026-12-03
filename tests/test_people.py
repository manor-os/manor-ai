"""E2E tests: clients and staff members CRUD."""

import pytest
from httpx import AsyncClient


async def _auth(client: AsyncClient, username: str = "peopleuser") -> dict:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@test.com",
            "password": "pass123",
            "entity_name": "People Corp",
        },
    )
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ── Clients ──


@pytest.mark.asyncio
async def test_create_client(client: AsyncClient):
    headers = await _auth(client, "cc1")
    resp = await client.post(
        "/api/v1/clients",
        headers=headers,
        json={
            "name": "Acme Inc",
            "email": "contact@acme.com",
            "phone": "+1-555-0100",
            "address": "123 Main St",
            "metadata": {"industry": "tech"},
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "Acme Inc"
    assert data["email"] == "contact@acme.com"
    assert data["metadata"] == {"industry": "tech"}
    assert data["id"]


@pytest.mark.asyncio
async def test_list_clients(client: AsyncClient):
    headers = await _auth(client, "cc2")
    for name in ["Alpha Co", "Beta Co", "Gamma Co"]:
        await client.post("/api/v1/clients", headers=headers, json={"name": name})

    resp = await client.get("/api/v1/clients", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3
    assert len(data["items"]) == 3


@pytest.mark.asyncio
async def test_search_clients(client: AsyncClient):
    headers = await _auth(client, "cc3")
    await client.post("/api/v1/clients", headers=headers, json={"name": "Searchable Corp"})
    await client.post("/api/v1/clients", headers=headers, json={"name": "Hidden LLC"})

    resp = await client.get("/api/v1/clients", headers=headers, params={"search": "Searchable"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["name"] == "Searchable Corp"


@pytest.mark.asyncio
async def test_update_client(client: AsyncClient):
    headers = await _auth(client, "cc4")
    create_resp = await client.post("/api/v1/clients", headers=headers, json={"name": "Old Name"})
    cid = create_resp.json()["id"]

    resp = await client.put(
        f"/api/v1/clients/{cid}",
        headers=headers,
        json={
            "name": "New Name",
            "phone": "+1-555-9999",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "New Name"
    assert resp.json()["phone"] == "+1-555-9999"


@pytest.mark.asyncio
async def test_delete_client(client: AsyncClient):
    headers = await _auth(client, "cc5")
    create_resp = await client.post("/api/v1/clients", headers=headers, json={"name": "ToDelete"})
    cid = create_resp.json()["id"]

    # Soft delete
    resp = await client.delete(f"/api/v1/clients/{cid}", headers=headers)
    assert resp.status_code == 204

    # Not visible in list
    list_resp = await client.get("/api/v1/clients", headers=headers)
    assert list_resp.json()["total"] == 0

    # Not accessible by ID
    get_resp = await client.get(f"/api/v1/clients/{cid}", headers=headers)
    assert get_resp.status_code == 404


# ── Staff ──


@pytest.mark.asyncio
async def test_create_staff(client: AsyncClient):
    headers = await _auth(client, "ss1")
    resp = await client.post(
        "/api/v1/staff",
        headers=headers,
        json={
            "name": "Jane Smith",
            "email": "jane@corp.com",
            "title": "Engineer",
            "department": "Engineering",
            "skills": ["python", "sql"],
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "Jane Smith"
    assert data["department"] == "Engineering"
    assert data["skills"] == ["python", "sql"]
    assert data["id"]


@pytest.mark.asyncio
async def test_list_staff_by_department(client: AsyncClient):
    headers = await _auth(client, "ss2")
    await client.post("/api/v1/staff", headers=headers, json={"name": "A", "department": "Eng"})
    await client.post("/api/v1/staff", headers=headers, json={"name": "B", "department": "Eng"})
    await client.post("/api/v1/staff", headers=headers, json={"name": "C", "department": "Sales"})

    resp = await client.get("/api/v1/staff", headers=headers, params={"department": "Eng"})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    assert all(s["department"] == "Eng" for s in data)


@pytest.mark.asyncio
async def test_update_staff(client: AsyncClient):
    headers = await _auth(client, "ss3")
    create_resp = await client.post("/api/v1/staff", headers=headers, json={"name": "Old Staff"})
    sid = create_resp.json()["id"]

    resp = await client.put(
        f"/api/v1/staff/{sid}",
        headers=headers,
        json={
            "name": "Updated Staff",
            "title": "Senior Engineer",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "Updated Staff"
    assert resp.json()["title"] == "Senior Engineer"


@pytest.mark.asyncio
async def test_delete_staff(client: AsyncClient):
    headers = await _auth(client, "ss4")
    create_resp = await client.post("/api/v1/staff", headers=headers, json={"name": "ToRemove"})
    sid = create_resp.json()["id"]

    resp = await client.delete(f"/api/v1/staff/{sid}", headers=headers)
    assert resp.status_code == 204
    repeat = await client.delete(f"/api/v1/staff/{sid}", headers=headers)
    assert repeat.status_code == 204

    # Hard deleted — gone
    get_resp = await client.get(f"/api/v1/staff/{sid}", headers=headers)
    assert get_resp.status_code == 404


# ── Isolation ──


@pytest.mark.asyncio
async def test_people_isolation(client: AsyncClient):
    """User A's clients and staff are invisible to User B."""
    headers_a = await _auth(client, "iso_a")
    headers_b = await _auth(client, "iso_b")

    # A creates a client and a staff member
    c_resp = await client.post("/api/v1/clients", headers=headers_a, json={"name": "A Client"})
    s_resp = await client.post("/api/v1/staff", headers=headers_a, json={"name": "A Staff"})
    cid = c_resp.json()["id"]
    sid = s_resp.json()["id"]

    # B can't see them
    assert (await client.get(f"/api/v1/clients/{cid}", headers=headers_b)).status_code == 404
    assert (await client.get(f"/api/v1/staff/{sid}", headers=headers_b)).status_code == 404

    # B's lists are empty
    cl = await client.get("/api/v1/clients", headers=headers_b)
    assert cl.json()["total"] == 0
    sl = await client.get("/api/v1/staff", headers=headers_b)
    assert len(sl.json()) == 0


@pytest.mark.asyncio
async def test_invited_existing_unlinked_staff_waits_for_invite_acceptance(client: AsyncClient):
    headers = await _auth(client, "staff_existing_user")

    invited_user = await client.post(
        "/api/v1/auth/users/invite",
        headers=headers,
        json={
            "email": "existing.staff.user@test.com",
            "role": "member",
        },
    )
    assert invited_user.status_code == 200, invited_user.text

    create_staff = await client.post(
        "/api/v1/staff",
        headers=headers,
        json={
            "name": "Existing User Staff",
            "email": "existing.staff.user@test.com",
        },
    )
    assert create_staff.status_code == 201, create_staff.text
    staff = create_staff.json()
    assert staff["user_id"] is None
    assert staff["has_unlinked_user_account"] is True

    create_account = await client.post(
        f"/api/v1/staff/{staff['id']}/create-account",
        headers=headers,
    )
    assert create_account.status_code == 409

    listed = await client.get("/api/v1/staff", headers=headers)
    target = next(s for s in listed.json() if s.get("email") == "existing.staff.user@test.com")
    assert target["user_id"] is None
    assert target["has_unlinked_user_account"] is True


@pytest.mark.asyncio
async def test_resend_staff_invite_generates_accept_link_without_linking(client: AsyncClient):
    headers = await _auth(client, "staff_resend_invite")

    invited_user = await client.post(
        "/api/v1/auth/users/invite",
        headers=headers,
        json={
            "email": "resend.staff.user@test.com",
            "role": "member",
        },
    )
    assert invited_user.status_code == 200, invited_user.text

    create_staff = await client.post(
        "/api/v1/staff",
        headers=headers,
        json={
            "name": "Resend Staff",
            "email": "resend.staff.user@test.com",
        },
    )
    assert create_staff.status_code == 201, create_staff.text
    staff_id = create_staff.json()["id"]

    resend = await client.post(
        f"/api/v1/staff/{staff_id}/resend-invite",
        headers=headers,
    )
    assert resend.status_code == 200, resend.text
    body = resend.json()
    assert body["staff_id"] == staff_id
    assert body["email"] == "resend.staff.user@test.com"
    assert body["status"] == "invited"
    assert len(body["invite_token"]) > 20
    assert body["invite_token"] in body["invite_url"]
    assert body["expires_at"]
    assert "/login?invite_token=" in body["invite_url"]
    assert body["email_sent"] is True

    before_accept = await client.get(f"/api/v1/staff/{staff_id}", headers=headers)
    assert before_accept.status_code == 200
    assert before_accept.json()["user_id"] is None
    assert before_accept.json()["has_unlinked_user_account"] is True

    listed = await client.get("/api/v1/staff", headers=headers)
    target = next(s for s in listed.json() if s["id"] == staff_id)
    assert target["user_id"] is None
    assert target["has_unlinked_user_account"] is True


def _link_token(account: dict) -> str:
    from urllib.parse import parse_qs, urlsplit

    return parse_qs(urlsplit(account["set_password_url"]).query)["token"][0]


async def _login(client: AsyncClient, email: str, password: str):
    return await client.post("/api/v1/auth/login", json={"email": email, "password": password})


@pytest.mark.asyncio
async def test_admin_created_and_reset_accounts_get_one_time_set_password_links(
    client: AsyncClient, db_session, monkeypatch: pytest.MonkeyPatch,
):
    # Catches: create-account / reset-password minting a password the admin
    # learns (ADA 1.1.2), a link that outlives 48 hours, a link that can be
    # replayed or survives a newer reset, and a chosen password that skips
    # the password policy.
    from datetime import datetime, timedelta, timezone

    from packages.core.models.user import User
    from packages.core.services.auth_service import verify_password

    headers = await _auth(client, "reset_staff")
    monkeypatch.setenv("PASSWORD_POLICY_ENFORCED", "true")
    email = "reset.staff@test.com"
    create_staff = await client.post(
        "/api/v1/staff", headers=headers, json={"name": "Reset Staff", "email": email},
    )
    sid = create_staff.json()["id"]

    created = await client.post(f"/api/v1/staff/{sid}/create-account", headers=headers)
    assert created.status_code == 201, created.text
    account = created.json()
    assert "password" not in account
    assert account["email"] == email
    assert account["set_password_url"].startswith("http")
    assert "/reset-password?token=" in account["set_password_url"]
    assert len(_link_token(account)) >= 43
    expires = datetime.fromisoformat(account["expires_at"])
    remaining = expires - datetime.now(timezone.utc)
    assert timedelta(hours=47, minutes=55) < remaining <= timedelta(hours=48)

    # Until the holder chooses a password, no password signs in.
    user = await db_session.get(User, account["user_id"])
    assert not verify_password("", user.password_hash)
    assert not user.password_hash.startswith("$2")

    # The policy applies to the chosen password.
    weak = await client.post(
        "/api/v1/auth/reset-password", json={"token": _link_token(account), "new_password": "short"},
    )
    assert weak.status_code == 400
    first_password = "First-chosen-password-1"
    redeemed = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": _link_token(account), "new_password": first_password},
    )
    assert redeemed.status_code == 200, redeemed.text
    replay = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": _link_token(account), "new_password": "Another-password-123"},
    )
    assert replay.status_code == 400
    assert (await _login(client, email, first_password)).status_code == 200

    first_reset = await client.post(f"/api/v1/staff/{sid}/reset-password", headers=headers)
    assert first_reset.status_code == 200, first_reset.text
    assert "password" not in first_reset.json()
    # The old password stops working at once; no replacement password exists.
    assert (await _login(client, email, first_password)).status_code == 401

    second_reset = await client.post(f"/api/v1/staff/{sid}/reset-password", headers=headers)
    assert second_reset.status_code == 200, second_reset.text
    data = second_reset.json()
    assert data["staff_id"] == sid
    assert data["email"] == email
    stale = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": _link_token(first_reset.json()), "new_password": "Stale-link-password-1"},
    )
    assert stale.status_code == 400

    new_password = "Second-chosen-password-2"
    assert (await client.post(
        "/api/v1/auth/reset-password",
        json={"token": _link_token(data), "new_password": new_password},
    )).status_code == 200
    assert (await _login(client, email, new_password)).status_code == 200


@pytest.mark.asyncio
async def test_reset_staff_account_password_requires_account(client: AsyncClient):
    headers = await _auth(client, "reset_no_account")
    create_staff = await client.post(
        "/api/v1/staff",
        headers=headers,
        json={
            "name": "No Account Staff",
            "email": "no.account.staff@test.com",
        },
    )
    sid = create_staff.json()["id"]

    reset = await client.post(f"/api/v1/staff/{sid}/reset-password", headers=headers)
    assert reset.status_code == 409


@pytest.mark.asyncio
async def test_staff_with_existing_unlinked_user_waits_for_invite_acceptance(client: AsyncClient):
    headers = await _auth(client, "unlinked_user")
    user_resp = await client.post(
        "/api/v1/auth/users/invite",
        headers=headers,
        json={"email": "existing.unlinked.staff@test.com", "role": "member"},
    )
    assert user_resp.status_code == 200, user_resp.text

    staff_resp = await client.post(
        "/api/v1/staff",
        headers=headers,
        json={
            "name": "Existing Unlinked Staff",
            "email": "existing.unlinked.staff@test.com",
            "status": "invited",
        },
    )
    assert staff_resp.status_code == 201, staff_resp.text
    staff = staff_resp.json()
    assert staff["user_id"] is None
    assert staff["has_unlinked_user_account"] is True

    account = await client.post(f"/api/v1/staff/{staff['id']}/create-account", headers=headers)
    assert account.status_code == 409

    listed = await client.get("/api/v1/staff", headers=headers)
    assert listed.status_code == 200, listed.text
    target = next(s for s in listed.json() if s["id"] == staff["id"])
    assert target["user_id"] is None
    assert target["has_unlinked_user_account"] is True


@pytest.mark.asyncio
async def test_resend_existing_unlinked_staff_invite_generates_accept_link_without_linking(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    sent: list[dict] = []

    async def fake_send_staff_invite_email(**kwargs):
        sent.append(kwargs)
        return True

    monkeypatch.setattr(
        "packages.core.services.email_service.send_staff_invite_email",
        fake_send_staff_invite_email,
    )
    monkeypatch.setenv("APP_URL", "https://invite.test")

    headers = await _auth(client, "resend_staff_invite")
    user_resp = await client.post(
        "/api/v1/auth/users/invite",
        headers=headers,
        json={"email": "resend.existing.staff@test.com", "role": "member"},
    )
    assert user_resp.status_code == 200, user_resp.text

    staff_resp = await client.post(
        "/api/v1/staff",
        headers=headers,
        json={
            "name": "Resend Existing Staff",
            "email": "resend.existing.staff@test.com",
            "status": "invited",
        },
    )
    assert staff_resp.status_code == 201, staff_resp.text
    staff_id = staff_resp.json()["id"]

    resend = await client.post(f"/api/v1/staff/{staff_id}/resend-invite", headers=headers)
    assert resend.status_code == 200, resend.text
    data = resend.json()
    assert data["staff_id"] == staff_id
    assert data["email"] == "resend.existing.staff@test.com"
    assert data["status"] == "invited"
    assert data["email_sent"] is True
    assert len(data["invite_token"]) > 20
    assert data["invite_url"].startswith("https://invite.test/login?")
    assert f"invite_token={data['invite_token']}" in data["invite_url"]
    assert "email=resend.existing.staff%40test.com" in data["invite_url"]
    assert sent and sent[0]["to"] == "resend.existing.staff@test.com"
    assert sent[0]["invite_url"] == data["invite_url"]

    info = await client.get("/api/v1/auth/invite-info", params={"token": data["invite_token"]})
    assert info.status_code == 200, info.text
    assert info.json()["email"] == "resend.existing.staff@test.com"

    listed = await client.get("/api/v1/staff", headers=headers)
    target = next(s for s in listed.json() if s["id"] == staff_id)
    assert target["user_id"] is None
    assert target["has_unlinked_user_account"] is True


@pytest.mark.asyncio
async def test_reset_staff_account_password_is_entity_scoped(client: AsyncClient):
    headers_a = await _auth(client, "reset_iso_a")
    headers_b = await _auth(client, "reset_iso_b")
    create_staff = await client.post(
        "/api/v1/staff",
        headers=headers_a,
        json={
            "name": "Entity A Staff",
            "email": "entity.a.staff@test.com",
        },
    )
    sid = create_staff.json()["id"]
    await client.post(f"/api/v1/staff/{sid}/create-account", headers=headers_a)

    reset = await client.post(f"/api/v1/staff/{sid}/reset-password", headers=headers_b)
    assert reset.status_code == 404


@pytest.mark.asyncio
async def test_company_switch_and_invite_accept_keep_the_sessions_second_factor(client: AsyncClient):
    # Catches: a company switch or invite accept minting a replacement token
    # without amr=["mfa"] (an MFA session silently downgraded), and a non-MFA
    # session gaining an MFA claim it never earned.
    from auth_helpers import enable_test_mfa_session
    from packages.core.services.auth_service import create_access_token, decode_token

    owner_b = await client.post("/api/v1/auth/register", json={
        "username": "amr_owner_b", "email": "amr_owner_b@test.com", "password": "pass123",
        "entity_name": "AMR B",
    })
    member = await client.post("/api/v1/auth/register", json={
        "username": "amr_member", "email": "amr_member@test.com", "password": "pass123",
        "entity_name": "AMR A",
    })
    assert owner_b.status_code == 200 and member.status_code == 200
    home_entity = member.json()["entity_id"]
    invite = await client.post(
        "/api/v1/staff/invite",
        headers={"Authorization": f"Bearer {owner_b.json()['access_token']}"},
        json={"email": "amr_member@test.com"},
    )
    assert invite.status_code == 201, invite.text

    mfa = await enable_test_mfa_session(member.json())
    accepted = await client.post(
        f"/api/v1/people/invites/{invite.json()['staff_id']}/accept",
        headers={"Authorization": f"Bearer {mfa['access_token']}"},
    )
    assert accepted.status_code == 200, accepted.text
    after_accept = decode_token(accepted.json()["access_token"])
    assert after_accept["amr"] == ["mfa"]
    assert after_accept["entity_id"] == owner_b.json()["entity_id"]

    switched = await client.post(
        f"/api/v1/people/memberships/{home_entity}/switch",
        headers={"Authorization": f"Bearer {accepted.json()['access_token']}"},
    )
    assert switched.status_code == 200, switched.text
    after_switch = decode_token(switched.json()["access_token"])
    assert after_switch["amr"] == ["mfa"] and after_switch["entity_id"] == home_entity

    plain = create_access_token(
        after_switch["sub"], home_entity, "owner", token_version=after_switch["token_version"],
    )
    back = await client.post(
        f"/api/v1/people/memberships/{owner_b.json()['entity_id']}/switch",
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert back.status_code == 200, back.text
    assert decode_token(back.json()["access_token"])["amr"] == []
