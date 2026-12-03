"""Google web sign-in: redirect URI allowlist, browser-bound state, and the second factor.

Covers POST /api/v1/auth/oauth/google/start and the ``code`` step of
POST /api/v1/auth/oauth/google with a mocked Google token/userinfo endpoint.
"""
from __future__ import annotations

from types import SimpleNamespace
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient
from sqlalchemy import delete, select

from auth_helpers import start_google_sign_in
from test_2fa import TotpClock
from test_role_management import _mock_google_oauth
from packages.core.services import totp_service

PROFILE = {
    "sub": "google-sign-in-security",
    "email": "google.signin@test.com",
    "email_verified": True,
    "name": "Google Signin",
    "given_name": "Google",
    "family_name": "Signin",
    "picture": "https://example.com/avatar.png",
}


def _exchange(**fields) -> dict:
    return {"code": "fake-google-code", **fields}


@pytest.mark.asyncio
async def test_code_exchange_requires_allowlisted_redirect_and_this_browsers_state(
    client: AsyncClient, monkeypatch,
):
    _mock_google_oauth(monkeypatch, PROFILE)
    started = await start_google_sign_in(client, monkeypatch)

    foreign = await client.post(
        "/api/v1/auth/oauth/google/start", json={"redirect_uri": "https://evil.example/oauth/callback"},
    )
    assert foreign.status_code == 400

    # The authorization URL carries exactly the validated redirect URI and state.
    again = await client.post("/api/v1/auth/oauth/google/start", json={"redirect_uri": started["redirect_uri"]})
    assert again.status_code == 200
    assert "redirect_uri=http%3A%2F%2Ftest%2Foauth%2Fcallback" in again.json()["authorization_url"]
    assert f"state={again.json()['state']}" in again.json()["authorization_url"]
    query = parse_qs(urlsplit(again.json()["authorization_url"]).query)
    assert query["claims"] == ['{"id_token":{"amr":{"essential":true}}}']

    # Each refusal also spends the browser's state, so every case starts over.
    for tamper in (
        lambda s: _exchange(redirect_uri="https://evil.example/oauth/callback", state=s["state"]),
        lambda s: _exchange(redirect_uri=s["redirect_uri"]),  # no state
        lambda s: _exchange(redirect_uri=s["redirect_uri"], state="forged-state"),
    ):
        body = tamper(await start_google_sign_in(client, monkeypatch))
        rejected = await client.post("/api/v1/auth/oauth/google", json=body)
        assert rejected.status_code == 400, rejected.text
        assert "access_token" not in rejected.text

    # A state issued to another browser (no state cookie here) is refused.
    started = await start_google_sign_in(client, monkeypatch)
    client.cookies.clear()
    other_browser = await client.post("/api/v1/auth/oauth/google", json=_exchange(**started))
    assert other_browser.status_code == 400

    started = await start_google_sign_in(client, monkeypatch)
    accepted = await client.post("/api/v1/auth/oauth/google", json=_exchange(**started))
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["access_token"]

    # The state is spent with its exchange.
    replay = await client.post("/api/v1/auth/oauth/google", json=_exchange(**started))
    assert replay.status_code == 400


@pytest.mark.asyncio
async def test_first_google_binding_requires_unambiguous_email(client, monkeypatch):
    from packages.core.credentials import get_credential_service
    from packages.core.database import async_session
    from packages.core.models.user import OAuthAccount, User

    async def login(subject):
        _mock_google_oauth(monkeypatch, {**PROFILE, "sub": subject})
        return await client.post("/api/v1/auth/oauth/google", json=_exchange(**await start_google_sign_in(client, monkeypatch)))

    clock = TotpClock()
    monkeypatch.setattr(totp_service, "time", SimpleNamespace(time=clock.time))
    original = (await login(PROFILE["sub"])).json()
    secret = totp_service.generate_totp_secret()
    async with async_session() as db:
        user = await db.get(User, original["user_id"])
        user.totp_secret = get_credential_service().seal_user_totp_secret(user.id, secret)
        user.totp_enabled = True
        await db.commit()

    subject = "new-google-subject"
    pending = (await login(subject)).json()
    assert pending["purpose"] == "confirm_google_link"
    async with async_session() as db:
        db.add(User(entity_id=original["entity_id"], email=PROFILE["email"].upper(), password_hash="unused"))
        await db.commit()

    assert (await login(subject)).status_code == 409
    completion = await client.post("/api/v1/auth/2fa/login", json={"mfa_token": pending["mfa_token"], "code": clock.code(secret)})
    assert completion.status_code == 409
    async with async_session() as db:
        assert await db.scalar(select(OAuthAccount.id).where(OAuthAccount.provider_user_id == subject)) is None
    linked = (await login(PROFILE["sub"])).json()
    assert linked["user_id"] == original["user_id"] and linked["requires_2fa"]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_link", [True, False])
async def test_google_sign_in_with_2fa_issues_a_session_only_after_the_code(client: AsyncClient, monkeypatch, legacy_link):
    from packages.core.credentials import get_credential_service
    from packages.core.database import async_session
    from packages.core.models.user import OAuthAccount, User
    from packages.core.services import google_signin_mfa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(google_signin_mfa._keys, "get_signing_key_from_jwt", lambda _: SimpleNamespace(key=private.public_key()))
    claims = dict(iss="https://accounts.google.com", aud="google-client-id", sub=PROFILE["sub"],
                  iat=int(time.time()), exp=int(time.time()) + 300, amr=["mfa"])
    def signed(**overrides):
        return jwt.encode({**claims, **overrides}, private, algorithm="RS256")

    clock = TotpClock()
    monkeypatch.setattr(totp_service, "time", SimpleNamespace(time=clock.time))
    _mock_google_oauth(monkeypatch, PROFILE, id_token=signed())
    first = await client.post(
        "/api/v1/auth/oauth/google", json=_exchange(**await start_google_sign_in(client, monkeypatch)),
    )
    assert first.status_code == 200, first.text

    secret = totp_service.generate_totp_secret()
    async with async_session() as db:
        user = await db.scalar(select(User).where(User.id == first.json()["user_id"]))
        user.totp_secret = get_credential_service().seal_user_totp_secret(user.id, secret)
        user.totp_enabled = True
        if not legacy_link:
            await db.execute(delete(OAuthAccount).where(OAuthAccount.user_id == user.id))
        await db.commit()

    challenged = await client.post(
        "/api/v1/auth/oauth/google", json=_exchange(**await start_google_sign_in(client, monkeypatch)),
    )
    assert challenged.status_code == 200, challenged.text
    body = challenged.json()
    assert body["requires_2fa"] is True and body["user_id"] == first.json()["user_id"]
    assert body["mfa_token"] and "access_token" not in body
    assert body["purpose"] == "confirm_google_link"
    refused = await client.post("/api/v1/auth/2fa/login", json={"mfa_token": body["mfa_token"], "code": "invalid"})
    assert refused.status_code == 401
    async with async_session() as db:
        binding = await db.scalar(select(OAuthAccount).where(OAuthAccount.user_id == body["user_id"]))
        assert (binding is not None) == legacy_link
        assert not binding or binding.mfa_confirmed_subject is None

    done = await client.post("/api/v1/auth/2fa/login", json={"mfa_token": body["mfa_token"], "code": clock.code(secret)})
    assert done.status_code == 200, done.text
    for proof, expect_mfa in [(signed(), True), (signed(amr=["pwd"]), False), (signed(sub="different"), False),
                              (signed(aud="other-client"), False), (signed(exp=1), False),
                              (signed(iss="other-issuer"), False), (signed(amr="mfa"), False), (None, False)]:
        _mock_google_oauth(monkeypatch, PROFILE, id_token=proof)
        again = await client.post("/api/v1/auth/oauth/google", json=_exchange(**await start_google_sign_in(client, monkeypatch)))
        assert again.status_code == 200
        if expect_mfa:
            session = jwt.decode(again.json()["access_token"], options={"verify_signature": False, "verify_aud": False})
            assert session["amr"] == ["mfa"] and session["sub"] == body["user_id"]
        else:
            assert again.json()["requires_2fa"] and "purpose" not in again.json() and "access_token" not in again.json()
