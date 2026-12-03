"""Shared password-reset and set-password links, fenced by the committed password version.

Two kinds of one-time link share this store and the ``/reset-password`` page:

* a reset link the account holder asks for (``request_password_reset``), valid
  for one hour;
* a set-password link issued when someone else creates or resets the account
  (``issue_set_password_link``), valid for 48 hours. The account is given an
  unusable password first, so nobody but the link holder can sign in with a
  password until the owner chooses one.

Only the SHA-256 digest of a token is stored (as the Redis key). A link is
single use: redeeming it changes the password hash and bumps
``token_version``, and every link is bound to both.
"""
import asyncio
import hashlib
import json
import math
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.cache import _get_redis
from packages.core.models.user import User
from packages.core.services.auth_service import hash_password, validate_password_strength

_TOKEN_TTL = 3600  # 1 hour
SET_PASSWORD_LINK_TTL = 48 * 3600  # 48 hours (ADA 1.1.2 maximum)
_STORE_TIMEOUT = 2.0


class PasswordResetUnavailableError(RuntimeError):
    """Shared storage is unavailable; never fall back to a process-local token."""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _token_key(token: str) -> str:
    return f"manor:password-reset:{_digest(token)}"


async def request_password_reset(db: AsyncSession, email: str) -> str | None:
    """Generate a password reset token for the given email.
    Returns the token if user exists, None otherwise.
    """
    result = await db.execute(select(User).where(
        User.email == email.strip().lower(), User.deleted_at.is_(None),
    ))
    user = result.scalar_one_or_none()

    token = secrets.token_urlsafe(32)
    payload = {
        "user_id": user.id,
        "email": user.email,
        "token_version": int(user.token_version or 0),
        "password_fingerprint": _digest(user.password_hash),
        "expires_at": time.time() + _TOKEN_TTL,
    } if user else {}
    try:
        async with asyncio.timeout(_STORE_TIMEOUT):
            store = await _get_redis()
            if store is None:
                raise PasswordResetUnavailableError()
            # Unknown addresses perform the same storage write, so even a
            # write-only outage cannot expose account existence. Their empty
            # record cannot authorize a reset and expires without being mailed.
            await store.setex(_token_key(token), _TOKEN_TTL, json.dumps(payload))
    except Exception:
        raise PasswordResetUnavailableError() from None
    return token if user else None


@dataclass(frozen=True)
class SetPasswordLink:
    token: str
    url: str
    expires_at: datetime


def set_password_url(token: str) -> str:
    app_url = os.getenv("APP_URL", "http://localhost:3010").rstrip("/")
    return f"{app_url}/reset-password?{urlencode({'token': token})}"


async def issue_set_password_link(user: User, *, activate: bool = False) -> SetPasswordLink:
    """Store a 48-hour, single-use link that lets the account holder choose a password.

    The caller must already have given ``user`` an unusable password hash
    (``auth_service.unusable_password_hash``): the link is bound to that hash
    and to ``token_version``, so it stops working once used, once another link
    is issued, or once the password changes any other way. With ``activate``,
    redeeming the link also activates an ``invited`` account and its primary
    membership. Raises ``PasswordResetUnavailableError`` when shared storage is
    unavailable; never falls back to a process-local token.
    """
    token = secrets.token_urlsafe(32)
    expires_at = time.time() + SET_PASSWORD_LINK_TTL
    payload = {
        "user_id": user.id,
        "email": user.email,
        "token_version": int(user.token_version or 0),
        "password_fingerprint": _digest(user.password_hash),
        "expires_at": expires_at,
        "purpose": "set_password",
        "activate": bool(activate),
    }
    try:
        async with asyncio.timeout(_STORE_TIMEOUT):
            store = await _get_redis()
            if store is None:
                raise PasswordResetUnavailableError()
            await store.set(_token_key(token), json.dumps(payload), ex=SET_PASSWORD_LINK_TTL)
    except Exception:
        raise PasswordResetUnavailableError() from None
    return SetPasswordLink(
        token=token,
        url=set_password_url(token),
        expires_at=datetime.fromtimestamp(expires_at, tz=timezone.utc),
    )


async def verify_reset_token(token: str) -> dict | None:
    """Read a shared verifier; reset_password also checks the locked identity."""
    try:
        async with asyncio.timeout(_STORE_TIMEOUT):
            store = await _get_redis()
            if store is None:
                raise PasswordResetUnavailableError()
            raw = await store.get(_token_key(token))
    except Exception:
        raise PasswordResetUnavailableError() from None
    try:
        data = json.loads(raw) if raw else {}
        valid = (
            isinstance(data, dict)
            and isinstance(data.get("user_id"), str)
            and isinstance(data.get("email"), str)
            and type(data.get("token_version")) is int
            and isinstance(data.get("password_fingerprint"), str)
            and data["password_fingerprint"].isascii()
            and len(data["password_fingerprint"]) == 64
            and type(data.get("expires_at")) in (int, float)
            and math.isfinite(data["expires_at"])
            and data["expires_at"] > time.time()
            and type(data.get("activate", False)) is bool
        )
    except (ValueError, TypeError, OverflowError):
        valid = False
    if not valid:
        return None
    return data


async def reset_password(db: AsyncSession, token: str, new_password: str) -> bool:
    """Reset password using a valid token. Returns True on success."""
    validate_password_strength(new_password)
    data = await verify_reset_token(token)
    if not data:
        return False

    result = await db.execute(
        select(User).where(User.id == data["user_id"])
        .with_for_update().execution_options(populate_existing=True)
    )
    user = result.scalar_one_or_none()
    if (
        user is None
        or user.deleted_at is not None
        or user.email != data["email"]
        or int(user.token_version or 0) != data["token_version"]
        or not secrets.compare_digest(_digest(user.password_hash), data["password_fingerprint"])
        or data["expires_at"] <= time.time()
    ):
        return False

    user.password_hash = hash_password(new_password)
    user.token_version = int(user.token_version or 0) + 1
    if data.get("activate") is True and user.status == "invited":
        # An account created for someone else (a sales-led tenant owner)
        # becomes usable only once its holder has chosen a password.
        from packages.core.services.auth_service import ensure_user_membership

        user.status = "active"
        await ensure_user_membership(
            db,
            user=user,
            entity_id=user.entity_id,
            role=user.role,
            status="active",
            is_primary=True,
        )
    await db.flush()
    # Keep the Redis record until TTL expiry. The locked password/version change
    # consumes every link for the old identity only when the caller commits.
    # A DB rollback leaves the link retryable; concurrent callers reload the
    # committed version and cannot reuse it, even through another API process.
    return True
