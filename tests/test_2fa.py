"""E2E tests: two-factor authentication (TOTP)."""

from types import SimpleNamespace

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from auth_helpers import register_user_and_get_token
from packages.core.services import totp_service
from packages.core.services.totp_service import generate_totp_code


class TotpClock:
    """Frozen TOTP time. ``code()`` moves one step forward, so each code is fresh."""

    def __init__(self) -> None:
        self.now = 1_900_000_005.0

    def time(self) -> float:
        return self.now

    def code(self, secret: str) -> str:
        self.now += totp_service.TOTP_PERIOD_SECONDS
        return generate_totp_code(secret, int(self.now) // totp_service.TOTP_PERIOD_SECONDS)


@pytest.fixture
def clock(monkeypatch) -> TotpClock:
    frozen = TotpClock()
    monkeypatch.setattr(totp_service, "time", SimpleNamespace(time=frozen.time))
    return frozen


async def _register_and_token(client: AsyncClient) -> str:
    """Register tfauser and return JWT token."""
    resp = await register_user_and_get_token(
        client,
        json={
            "username": "tfauser",
            "email": "tfa@example.com",
            "password": "TestPassword123!",
            "entity_name": "TFA Corp",
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _amr(token: str) -> list:
    return jwt.decode(token, options={"verify_signature": False, "verify_aud": False}).get("amr", [])


async def _enable(client: AsyncClient, token: str, clock: TotpClock) -> str:
    secret = (await client.post("/api/v1/auth/2fa/setup", headers=_auth(token))).json()["secret"]
    enabled = await client.post(
        "/api/v1/auth/2fa/verify", json={"code": clock.code(secret)}, headers=_auth(token),
    )
    assert enabled.status_code == 200, enabled.text
    return secret


async def _stored_secret(email: str = "tfa@example.com") -> str | None:
    from packages.core.database import async_session
    from packages.core.models.user import User

    async with async_session() as db:
        return await db.scalar(select(User.totp_secret).where(User.email == email))


async def _set_stored_secret(value: str, email: str = "tfa@example.com") -> None:
    from packages.core.database import async_session
    from packages.core.models.user import User

    async with async_session() as db:
        user = await db.scalar(select(User).where(User.email == email))
        user.totp_secret = value
        await db.commit()


@pytest.mark.asyncio
async def test_setup_2fa(client: AsyncClient):
    """Setup 2FA returns secret and URI."""
    token = await _register_and_token(client)

    resp = await client.post("/api/v1/auth/2fa/setup", headers=_auth(token))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "secret" in data
    assert "uri" in data
    assert data["uri"].startswith("otpauth://totp/")
    assert data["username"] == "tfauser"


@pytest.mark.asyncio
async def test_verify_and_enable(client: AsyncClient, clock: TotpClock):
    """Generate code from secret, verify, get backup codes."""
    token = await _register_and_token(client)

    # Setup
    setup_resp = await client.post("/api/v1/auth/2fa/setup", headers=_auth(token))
    secret = setup_resp.json()["secret"]

    # Generate a valid TOTP code and verify
    resp = await client.post(
        "/api/v1/auth/2fa/verify",
        json={"code": clock.code(secret)},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["enabled"] is True
    assert "backup_codes" in data
    assert len(data["backup_codes"]) == 8
    assert data["access_token"]
    assert _amr(data["access_token"]) == ["mfa"]


@pytest.mark.asyncio
async def test_login_requires_2fa(client: AsyncClient, clock: TotpClock):
    """Enable 2FA, login without code -> requires_2fa response."""
    token = await _register_and_token(client)
    await _enable(client, token, clock)

    # Login without totp_code
    resp = await client.post(
        "/api/v1/auth/login",
        json={
            "username": "tfauser",
            "password": "TestPassword123!",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["requires_2fa"] is True
    assert "user_id" in data
    # No access_token should be present
    assert "access_token" not in data


@pytest.mark.asyncio
async def test_login_with_2fa(client: AsyncClient, clock: TotpClock):
    """Enable 2FA, login with valid code -> get token."""
    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)

    # Login with totp_code
    resp = await client.post(
        "/api/v1/auth/login",
        json={
            "username": "tfauser",
            "password": "TestPassword123!",
            "totp_code": clock.code(secret),
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "access_token" in data
    assert data["role"] == "owner"
    assert _amr(data["access_token"]) == ["mfa"]


@pytest.mark.asyncio
async def test_secret_is_encrypted_at_rest_and_each_code_signs_in_once(client: AsyncClient, clock: TotpClock):
    token = await _register_and_token(client)
    secret = (await client.post("/api/v1/auth/2fa/setup", headers=_auth(token))).json()["secret"]
    stored = await _stored_secret()
    assert stored.startswith("enc:v1:") and secret not in stored

    enrolment_code = clock.code(secret)
    enabled = await client.post(
        "/api/v1/auth/2fa/verify", json={"code": enrolment_code}, headers=_auth(token),
    )
    assert enabled.status_code == 200, enabled.text
    assert await _stored_secret() == stored  # enabling keeps only the encrypted reference

    login = {"username": "tfauser", "password": "TestPassword123!"}
    replayed = await client.post("/api/v1/auth/login", json={**login, "totp_code": enrolment_code})
    assert replayed.status_code == 401, replayed.text

    code = clock.code(secret)
    first = await client.post("/api/v1/auth/login", json={**login, "totp_code": code})
    assert first.status_code == 200, first.text
    # The same code (or an older one still inside the window) never works twice.
    for path, body, headers in (
        ("/api/v1/auth/login", {**login, "totp_code": code}, {}),
        ("/api/v1/auth/mfa/step-up", {"totp_code": code}, _auth(token)),
        ("/api/v1/auth/2fa/disable", {"code": code}, _auth(token)),
    ):
        again = await client.post(path, json=body, headers=headers)
        assert again.status_code in (400, 401), (path, again.text)
    status = await client.get("/api/v1/auth/2fa/status", headers=_auth(token))
    assert status.json()["totp_enabled"] is True


@pytest.mark.asyncio
async def test_legacy_plaintext_secret_is_reencrypted_on_use(client: AsyncClient, clock: TotpClock):
    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)
    await _set_stored_secret(secret)  # as written before encryption

    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": "tfauser", "password": "TestPassword123!", "totp_code": clock.code(secret)},
    )
    assert resp.status_code == 200, resp.text
    stored = await _stored_secret()
    assert stored.startswith("enc:v1:") and secret not in stored


@pytest.mark.asyncio
async def test_backfill_encrypts_every_plaintext_secret_once(client: AsyncClient, clock: TotpClock):
    from packages.core.database import async_session

    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)
    await _set_stored_secret(secret)

    async with async_session() as db:
        first = await totp_service.encrypt_plaintext_totp_secrets(db, batch_size=1)
    async with async_session() as db:
        second = await totp_service.encrypt_plaintext_totp_secrets(db)
    assert first["encrypted"] >= 1 and first["plaintext_remaining"] == 0
    assert second == {"encrypted": 0, "plaintext_remaining": 0}
    assert (await _stored_secret()).startswith("enc:v1:")

    # The backfilled secret still verifies.
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": "tfauser", "password": "TestPassword123!", "totp_code": clock.code(secret)},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_codes_are_refused_when_replay_state_is_unavailable(client: AsyncClient, clock: TotpClock, monkeypatch):
    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)

    async def _no_store():
        return None

    monkeypatch.setattr(totp_service, "_get_redis", _no_store)
    resp = await client.post(
        "/api/v1/auth/login",
        json={"username": "tfauser", "password": "TestPassword123!", "totp_code": clock.code(secret)},
    )
    assert resp.status_code == 503, resp.text
    assert "access_token" not in resp.text


@pytest.mark.asyncio
async def test_restore_requires_the_second_factor(client: AsyncClient, clock: TotpClock):
    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)
    assert (await client.delete("/api/v1/auth/me", headers=_auth(token))).status_code == 200

    body = {"email": "tfa@example.com", "password": "TestPassword123!"}
    pending = await client.post("/api/v1/auth/me/restore", json=body)
    assert pending.status_code == 200, pending.text
    assert pending.json()["requires_2fa"] is True and "access_token" not in pending.json()
    wrong = await client.post("/api/v1/auth/me/restore", json={**body, "totp_code": "000000"})
    assert wrong.status_code == 401
    still_deleted = await client.post("/api/v1/auth/me/restore", json=body)
    assert still_deleted.json().get("requires_2fa") is True

    restored = await client.post("/api/v1/auth/me/restore", json={**body, "totp_code": clock.code(secret)})
    assert restored.status_code == 200, restored.text
    assert _amr(restored.json()["access_token"]) == ["mfa"]


@pytest.mark.asyncio
async def test_verify_email_with_2fa_completes_through_the_mfa_challenge(
    client: AsyncClient, clock: TotpClock, monkeypatch,
):
    from packages.core.database import async_session
    from packages.core.models.user import User
    from packages.core.services import email_verification_service as verification

    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)
    monkeypatch.setattr(verification, "_redis", lambda: None)
    monkeypatch.setattr(verification, "_fallback", {})
    async with async_session() as db:
        user = await db.scalar(select(User).where(User.email == "tfa@example.com"))
        user.status = "pending"
        await db.commit()
        code = await verification.create_verification(user.email, user.id, password_hash=user.password_hash)

    verified = await client.post("/api/v1/auth/verify-email", json={"email": "tfa@example.com", "code": code})
    assert verified.status_code == 200, verified.text
    challenge = verified.json()
    assert challenge["requires_2fa"] is True and challenge["mfa_token"]
    assert "access_token" not in challenge

    wrong = await client.post("/api/v1/auth/2fa/login", json={"mfa_token": challenge["mfa_token"], "code": "000000"})
    assert wrong.status_code == 401
    done = await client.post(
        "/api/v1/auth/2fa/login", json={"mfa_token": challenge["mfa_token"], "code": clock.code(secret)},
    )
    assert done.status_code == 200, done.text
    assert done.json()["user_id"] == challenge["user_id"]
    assert _amr(done.json()["access_token"]) == ["mfa"]
    reused = await client.post(
        "/api/v1/auth/2fa/login", json={"mfa_token": challenge["mfa_token"], "code": clock.code(secret)},
    )
    assert reused.status_code == 401


@pytest.mark.asyncio
async def test_mfa_challenge_is_discarded_after_repeated_wrong_codes(client: AsyncClient, clock: TotpClock):
    from packages.core.database import async_session
    from packages.core.models.user import User

    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)
    async with async_session() as db:
        user = await db.scalar(select(User).where(User.email == "tfa@example.com"))
        mfa_token = await totp_service.create_mfa_challenge(user, remember=False, source="test")

    for _ in range(totp_service.MFA_CHALLENGE_MAX_ATTEMPTS):
        wrong = await client.post("/api/v1/auth/2fa/login", json={"mfa_token": mfa_token, "code": "000000"})
        assert wrong.status_code == 401
    late = await client.post("/api/v1/auth/2fa/login", json={"mfa_token": mfa_token, "code": clock.code(secret)})
    assert late.status_code == 401
    assert "expired" in late.json()["detail"].lower()


@pytest.mark.asyncio
async def test_disable_2fa(client: AsyncClient, clock: TotpClock):
    """Enable then disable 2FA with valid code."""
    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)

    # Verify 2FA is enabled
    status_resp = await client.get("/api/v1/auth/2fa/status", headers=_auth(token))
    assert status_resp.json()["totp_enabled"] is True

    # Disable with valid code
    resp = await client.post(
        "/api/v1/auth/2fa/disable",
        json={"code": clock.code(secret)},
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["disabled"] is True

    # Verify 2FA is now disabled
    status_resp = await client.get("/api/v1/auth/2fa/status", headers=_auth(token))
    assert status_resp.json()["totp_enabled"] is False

    # Login should work without totp_code now
    resp = await client.post(
        "/api/v1/auth/login",
        json={
            "username": "tfauser",
            "password": "TestPassword123!",
        },
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()


@pytest.mark.asyncio
async def test_enrolled_authenticator_cannot_be_replaced_without_a_code(client: AsyncClient, clock: TotpClock):
    """A first-factor session must not swap the authenticator of an enrolled account."""
    token = await _register_and_token(client)
    secret = await _enable(client, token, clock)

    again = await client.post("/api/v1/auth/2fa/setup", headers=_auth(token))

    assert again.status_code == 400
    # The original authenticator still works.
    disabled = await client.post(
        "/api/v1/auth/2fa/disable", json={"code": clock.code(secret)}, headers=_auth(token),
    )
    assert disabled.status_code == 200, disabled.text
