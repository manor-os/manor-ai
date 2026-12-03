"""Test helpers for auth flows that differ between OSS and cloud mode."""
from __future__ import annotations

import json
from typing import Any

from httpx import AsyncClient, Response


async def register_user_and_get_token(
    client: AsyncClient,
    payload: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Response:
    """Register a test user and return the normal token payload.

    OSS registration returns a token immediately. Cloud registration requires
    email verification first, so tests that only need an authenticated user
    should complete that real verification flow instead of assuming signup
    skips it.
    """
    if payload is None:
        payload = kwargs.pop("json")
    response = await client.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 200, response.text
    data = response.json()
    if data.get("access_token"):
        return response

    assert data.get("requires_verification") is True, response.text
    email = str(data["email"])
    code = _verification_code_for(email)
    verify = await client.post(
        "/api/v1/auth/verify-email",
        json={"email": email, "code": code},
    )
    assert verify.status_code == 200, verify.text
    return verify


async def start_google_sign_in(
    client: AsyncClient,
    monkeypatch: Any,
    redirect_uri: str = "http://test/oauth/callback",
) -> dict[str, str]:
    """Begin Google sign-in as the web client does; returns the exchange's redirect_uri and state.

    The client keeps the state cookie, so the following /oauth/google call is
    the same browser. Requires a mocked ``gmail`` OAuth provider config.
    """
    from packages.core.config import get_settings

    monkeypatch.setattr(get_settings(), "APP_URL", "http://test")
    response = await client.post("/api/v1/auth/oauth/google/start", json={"redirect_uri": redirect_uri})
    assert response.status_code == 200, response.text
    return {"redirect_uri": redirect_uri, "state": response.json()["state"]}


async def enable_test_mfa_session(data: dict[str, Any]) -> dict[str, Any]:
    """Enable test TOTP state and replace the token with an MFA session token."""
    from packages.core.database import async_session
    from packages.core.models.user import User
    from packages.core.services.auth_service import create_access_token

    async with async_session() as db:
        user = await db.get(User, str(data["user_id"]))
        assert user is not None
        user.totp_enabled = True
        await db.commit()
        token = create_access_token(
            user.id,
            user.entity_id,
            user.role,
            token_version=user.token_version,
            mfa_authenticated=True,
        )
    return {**data, "access_token": token}


TEST_ACCOUNT_PASSWORD = "Chosen-by-the-holder-42"


async def set_password_from_link(
    client: AsyncClient,
    account: Response | dict[str, Any],
    password: str = TEST_ACCOUNT_PASSWORD,
) -> str:
    """Redeem an admin-issued set-password link the way its holder would.

    Staff create-account / reset-password return a one-time link instead of a
    password; tests that then sign in as that person choose the password here.
    """
    from urllib.parse import parse_qs, urlsplit

    data = account.json() if isinstance(account, Response) else account
    token = parse_qs(urlsplit(data["set_password_url"]).query)["token"][0]
    redeemed = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": token, "new_password": password},
    )
    assert redeemed.status_code == 200, redeemed.text
    return password


def _verification_code_for(email: str) -> str:
    from packages.core.services import email_verification_service as verification

    redis_client = verification._redis()
    if redis_client:
        raw = redis_client.get(verification._key(email))
        assert raw, f"verification code missing for {email}"
        payload = json.loads(raw)
        return str(payload["code"])

    payload = verification._fallback.get(email)
    assert payload, f"verification code missing for {email}"
    return str(payload["code"])
