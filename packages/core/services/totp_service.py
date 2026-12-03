"""TOTP two-factor authentication service.

Uses HMAC-based One-Time Password (HOTP/TOTP) per RFC 6238.
Implements without pyotp dependency — pure Python TOTP.

Storage: ``User.totp_secret`` holds the secret encrypted through
CredentialService (Vault transit in Cloud, the dev Fernet backend locally),
bound to the user id. Plaintext values written before encryption are still
read, re-encrypted on the user's next accepted code, and removed for good by
``encrypt_plaintext_totp_secrets`` (scripts/migrate_totp_secrets.py).

Replay: the last accepted time step per user is kept in Redis; a code whose
step is not newer is refused, so one code signs in at most once. Backup codes
are single-use by deletion. When Redis or the key backend cannot answer,
verification raises ``TwoFactorUnavailableError`` instead of accepting.

Sign-in methods that cannot resubmit their first factor (Google, Apple, SAML,
email verification) hand out a short-lived, single-use MFA challenge instead
of a session; ``POST /api/v1/auth/2fa/login`` completes it with a code.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import struct
import time
from dataclasses import dataclass
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.cache import _get_redis
from packages.core.credentials import CredentialError, Requester, get_credential_service
from packages.core.credentials.service import CredentialService
from packages.core.models.user import User
from packages.core.services.auth_service import hash_password, verify_password

logger = logging.getLogger(__name__)

TOTP_PERIOD_SECONDS = 30
TOTP_WINDOW_STEPS = 1
# A step stays acceptable until the clock is TOTP_WINDOW_STEPS past it; keep
# the last accepted step at least that long (plus the forward window).
_LAST_STEP_TTL_SECONDS = TOTP_PERIOD_SECONDS * (2 * TOTP_WINDOW_STEPS + 3)
_LAST_STEP_KEY = "manor:auth:totp-last-step:"
_STORE_TIMEOUT_SECONDS = 2.0

MFA_CHALLENGE_TTL_SECONDS = 300
MFA_CHALLENGE_MAX_ATTEMPTS = 5
_CHALLENGE_KEY = "manor:auth:mfa-challenge:"

# Accept the step only when it is newer than the stored one.
_CLAIM_STEP_SCRIPT = """
local last = redis.call('GET', KEYS[1])
if last and tonumber(last) >= tonumber(ARGV[1]) then
  return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
return 1
"""


class TwoFactorUnavailableError(RuntimeError):
    """The replay store or the key backend cannot answer; never accept a code then."""


def generate_totp_secret() -> str:
    """Generate a random 20-byte base32-encoded secret."""
    return base64.b32encode(secrets.token_bytes(20)).decode("utf-8").rstrip("=")


def get_totp_uri(secret: str, username: str, issuer: str = "Manor AI") -> str:
    """Generate otpauth:// URI for QR code scanning."""
    return f"otpauth://totp/{quote(issuer)}:{quote(username)}?secret={secret}&issuer={quote(issuer)}&digits=6&period=30"


def generate_totp_code(secret: str, time_step: int = None) -> str:
    """Generate a 6-digit TOTP code for the current (or given) time step."""
    if time_step is None:
        time_step = int(time.time()) // TOTP_PERIOD_SECONDS

    # Decode base32 secret (pad if needed)
    padded = secret + "=" * (-len(secret) % 8)
    key = base64.b32decode(padded, casefold=True)

    # HMAC-SHA1
    msg = struct.pack(">Q", time_step)
    h = hmac.new(key, msg, hashlib.sha1).digest()

    # Dynamic truncation
    offset = h[-1] & 0x0F
    code = struct.unpack(">I", h[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % 1000000).zfill(6)


def matching_totp_step(
    secret: str, code: str, window: int = TOTP_WINDOW_STEPS, *, now: float | None = None,
) -> int | None:
    """Return the newest time step within ±window whose code equals ``code``."""
    candidate = (code or "").strip()
    if not secret or len(candidate) != 6 or not candidate.isdigit():
        return None
    current_step = int(time.time() if now is None else now) // TOTP_PERIOD_SECONDS
    for offset in range(window, -window - 1, -1):
        step = current_step + offset
        if hmac.compare_digest(generate_totp_code(secret, step), candidate):
            return step
    return None


def verify_totp_code(secret: str, code: str, window: int = TOTP_WINDOW_STEPS) -> bool:
    """Check a code against a secret (no replay state; use the DB operations to sign in)."""
    return matching_totp_step(secret, code, window) is not None


def generate_backup_codes(count: int = 8) -> tuple[list[str], list[str]]:
    """Generate backup codes. Returns (plain_codes, hashed_codes)."""
    plain = [secrets.token_hex(4).upper() for _ in range(count)]
    hashed = [hash_password(c) for c in plain]
    return plain, hashed


# -- Secret storage --

def _requester(user_id: str) -> Requester:
    return Requester(kind="user", id=str(user_id))


def _seal_secret(user: User, secret: str) -> str:
    try:
        return get_credential_service().seal_user_totp_secret(user.id, secret)
    except (CredentialError, ValueError) as exc:
        logger.error("Could not encrypt a TOTP secret (%s)", type(exc).__name__)
        raise TwoFactorUnavailableError() from None


def _open_secret(user: User, *, reason: str) -> str | None:
    try:
        return get_credential_service().open_user_totp_secret(
            user.id, user.totp_secret, requester=_requester(user.id), reason=reason,
        )
    except CredentialError as exc:
        logger.error("Could not decrypt the TOTP secret of user %s (%s)", user.id, type(exc).__name__)
        raise TwoFactorUnavailableError() from None


def _reencrypt_if_plaintext(user: User, secret: str) -> None:
    """Replace a legacy plaintext secret after it was used successfully."""
    if not user.totp_secret or CredentialService.totp_secret_is_encrypted(user.totp_secret):
        return
    try:
        user.totp_secret = get_credential_service().seal_user_totp_secret(user.id, secret)
    except (CredentialError, ValueError) as exc:
        # The code was valid; the backfill will retry the encryption.
        logger.warning("Could not re-encrypt a legacy TOTP secret (%s)", type(exc).__name__)


# -- Replay protection --

async def _claim_totp_step(user_id: str, step: int) -> bool:
    """Record ``step`` as the user's last accepted one; False when it is not newer."""
    try:
        async with asyncio.timeout(_STORE_TIMEOUT_SECONDS):
            store = await _get_redis()
            if store is None:
                raise TwoFactorUnavailableError()
            claimed = await store.eval(
                _CLAIM_STEP_SCRIPT, 1, f"{_LAST_STEP_KEY}{user_id}", int(step), _LAST_STEP_TTL_SECONDS,
            )
    except TwoFactorUnavailableError:
        raise
    except Exception as exc:
        logger.error("TOTP replay store unavailable (%s)", type(exc).__name__)
        raise TwoFactorUnavailableError() from None
    return bool(int(claimed or 0))


async def _accept_totp(user: User, secret: str, code: str) -> bool:
    step = matching_totp_step(secret, code)
    if step is None:
        return False
    if not await _claim_totp_step(user.id, step):
        logger.warning("Rejected a reused TOTP code for user %s", user.id)
        return False
    return True


async def verify_user_second_factor(db: AsyncSession, user: User, code: str) -> bool:
    """Accept a fresh TOTP code or an unused backup code for an enrolled user.

    Returns False when 2FA is not enabled: callers that gate on 2FA must
    check ``user.totp_enabled`` themselves.
    """
    if not user or not user.totp_enabled or not user.totp_secret:
        return False
    candidate = (code or "").strip()
    if not candidate:
        return False
    if len(candidate) == 6 and candidate.isdigit():
        # Authenticator codes are six digits; backup codes are eight hex characters.
        secret = _open_secret(user, reason="auth.totp.verify")
        if not secret or not await _accept_totp(user, secret, candidate):
            return False
        _reencrypt_if_plaintext(user, secret)
        await db.flush()
        return True

    if user.backup_codes:
        for i, hashed in enumerate(user.backup_codes):
            if verify_password(candidate.upper(), hashed):
                # Consume the backup code
                user.backup_codes = [c for j, c in enumerate(user.backup_codes) if j != i]
                await db.flush()
                return True
    return False


# -- DB operations --

async def setup_2fa(db: AsyncSession, user_id: str) -> dict:
    """Begin 2FA setup: generate secret, return URI for QR code.
    Does NOT enable 2FA yet -- user must verify first.
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return {"error": "User not found"}
    # A first-factor session must not replace an enrolled authenticator:
    # disabling takes a current code, and only then can setup start again.
    if user.totp_enabled:
        return {"error": "2FA is already enabled. Disable it with a current code before setting it up again."}

    secret = generate_totp_secret()
    # Only the encrypted reference is stored (enabled after verification).
    user.totp_secret = _seal_secret(user, secret)
    await db.flush()

    username = user.display_name or user.email.split("@")[0]
    uri = get_totp_uri(secret, username)
    return {"secret": secret, "uri": uri, "username": username}


async def verify_and_enable_2fa(db: AsyncSession, user_id: str, code: str) -> dict:
    """Verify a TOTP code and enable 2FA. Returns backup codes on success."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.totp_secret:
        return {"error": "2FA setup not started"}

    secret = _open_secret(user, reason="auth.totp.enable")
    if not secret or not await _accept_totp(user, secret, code):
        return {"error": "Invalid code"}
    _reencrypt_if_plaintext(user, secret)

    # Generate backup codes
    plain_codes, hashed_codes = generate_backup_codes()
    user.totp_enabled = True
    user.backup_codes = hashed_codes
    await db.flush()

    return {"enabled": True, "backup_codes": plain_codes}


async def disable_2fa(db: AsyncSession, user_id: str, code: str) -> bool:
    """Disable 2FA after verifying a current code (or an unused backup code)."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.totp_enabled:
        return False

    if not await verify_user_second_factor(db, user, code):
        return False

    user.totp_enabled = False
    user.totp_secret = None
    user.backup_codes = None
    await db.flush()
    return True


async def verify_2fa_login(db: AsyncSession, user_id: str, code: str) -> bool:
    """Verify 2FA code during login. Also accepts backup codes."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.totp_enabled:
        return True  # 2FA not enabled = pass

    return await verify_user_second_factor(db, user, code)


# -- Backfill --

async def encrypt_plaintext_totp_secrets(db: AsyncSession, *, batch_size: int = 100) -> dict:
    """Encrypt every plaintext ``User.totp_secret``. Idempotent; commits per batch.

    Returns ``{"encrypted": n, "plaintext_remaining": m}``.
    """
    service = get_credential_service()
    if service.backend in {"legacy", "legacy_jsonb", "legacy_columns"}:
        raise RuntimeError("Refusing TOTP backfill with a plaintext credential backend")
    plaintext = (
        User.totp_secret.is_not(None)
        & (User.totp_secret != "")
        & User.totp_secret.not_like(f"{CredentialService.TOTP_SECRET_PREFIX}%")
    )
    encrypted = 0
    after_id = ""
    while True:
        rows = list((await db.execute(
            select(User).where(plaintext, User.id > after_id).order_by(User.id).limit(max(1, batch_size))
        )).scalars().all())
        if not rows:
            break
        for user in rows:
            user.totp_secret = service.seal_user_totp_secret(user.id, user.totp_secret)
            encrypted += 1
        after_id = rows[-1].id
        await db.commit()
    remaining = int((await db.execute(select(func.count(User.id)).where(plaintext))).scalar_one())
    return {"encrypted": encrypted, "plaintext_remaining": remaining}


# -- MFA challenge (sign-in methods without a resubmittable first factor) --

@dataclass(frozen=True)
class MfaChallenge:
    key: str
    user_id: str
    entity_id: str
    role: str
    token_version: int
    remember: bool
    source: str
    attempts: int
    google_continuation: str | None = None


def _challenge_key(token: str) -> str:
    return f"{_CHALLENGE_KEY}{hashlib.sha256(token.encode('utf-8')).hexdigest()}"


async def _challenge_store():
    store = await _get_redis()
    if store is None:
        raise TwoFactorUnavailableError()
    return store


async def create_mfa_challenge(
    user: User, *, remember: bool, source: str, entity_id: str | None = None, role: str | None = None,
    google_continuation: str | None = None,
) -> str:
    """Return an opaque token that ``complete`` exchanges, with a code, for a session."""
    token = secrets.token_urlsafe(32)
    payload = {
        "user_id": user.id,
        "entity_id": entity_id or user.entity_id,
        "role": role or user.role,
        "token_version": int(user.token_version or 0),
        "remember": bool(remember),
        "source": source,
        "attempts": 0,
        "google_continuation": google_continuation,
    }
    try:
        async with asyncio.timeout(_STORE_TIMEOUT_SECONDS):
            store = await _challenge_store()
            await store.setex(_challenge_key(token), MFA_CHALLENGE_TTL_SECONDS, json.dumps(payload))
    except TwoFactorUnavailableError:
        raise
    except Exception as exc:
        logger.error("MFA challenge store unavailable (%s)", type(exc).__name__)
        raise TwoFactorUnavailableError() from None
    return token


async def load_mfa_challenge(token: str) -> MfaChallenge | None:
    if not token or len(token) > 256:
        return None
    key = _challenge_key(token)
    try:
        async with asyncio.timeout(_STORE_TIMEOUT_SECONDS):
            raw = await (await _challenge_store()).get(key)
    except TwoFactorUnavailableError:
        raise
    except Exception as exc:
        logger.error("MFA challenge store unavailable (%s)", type(exc).__name__)
        raise TwoFactorUnavailableError() from None
    try:
        data = json.loads(raw) if raw else None
        if not isinstance(data, dict):
            return None
        return MfaChallenge(
            key=key,
            user_id=str(data["user_id"]),
            entity_id=str(data["entity_id"]),
            role=str(data["role"]),
            token_version=int(data["token_version"]),
            remember=bool(data.get("remember")),
            source=str(data.get("source") or "auth.mfa"),
            attempts=int(data.get("attempts") or 0),
            google_continuation=data.get("google_continuation"),
        )
    except (KeyError, TypeError, ValueError):
        return None


async def record_mfa_challenge_failure(challenge: MfaChallenge) -> None:
    """Count a wrong code; the challenge is discarded after the attempt limit."""
    try:
        async with asyncio.timeout(_STORE_TIMEOUT_SECONDS):
            store = await _challenge_store()
            attempts = challenge.attempts + 1
            if attempts >= MFA_CHALLENGE_MAX_ATTEMPTS:
                await store.delete(challenge.key)
                return
            raw = await store.get(challenge.key)
            data = json.loads(raw) if raw else None
            if not isinstance(data, dict):
                return
            data["attempts"] = max(attempts, int(data.get("attempts") or 0) + 1)
            ttl = await store.ttl(challenge.key)
            if not isinstance(ttl, int) or ttl <= 0:
                await store.delete(challenge.key)
                return
            await store.setex(challenge.key, ttl, json.dumps(data))
    except Exception as exc:
        # The code was already refused; a lost counter cannot admit anyone.
        logger.warning("Could not record an MFA challenge failure (%s)", type(exc).__name__)


async def consume_mfa_challenge(challenge: MfaChallenge) -> bool:
    """Delete the challenge; only the request that deletes it may sign in."""
    try:
        async with asyncio.timeout(_STORE_TIMEOUT_SECONDS):
            return bool(await (await _challenge_store()).delete(challenge.key))
    except TwoFactorUnavailableError:
        raise
    except Exception as exc:
        logger.error("MFA challenge store unavailable (%s)", type(exc).__name__)
        raise TwoFactorUnavailableError() from None
