"""Secrets carried in a URL: webhook tokens and public webchat link tokens.

The token alone authorizes whoever holds the URL, so every new one must be
as strong as one the server generates: at least 256 random bits' worth of
URL-safe characters, and not shared with another binding or channel. A token
already stored on a row is accepted back unchanged whatever its format, so
existing links and configurations keep working.
"""
from __future__ import annotations

import re
import secrets

# secrets.token_urlsafe(32) encodes 32 random bytes in 43 characters.
URL_SECRET_TOKEN_MIN_LENGTH = 43
URL_SECRET_TOKEN_MAX_LENGTH = 256
_URL_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_-]+")


class WeakUrlSecretTokenError(ValueError):
    """A caller-supplied token is shorter or wider than a generated one (HTTP 400)."""


class UrlSecretTokenInUseError(ValueError):
    """A caller-supplied token already authorizes another row (HTTP 409)."""


def new_url_secret_token() -> str:
    """A new token: 256 random bits, URL-safe (43 characters)."""
    return secrets.token_urlsafe(32)


def require_strong_url_secret_token(value: object, *, field: str) -> str:
    """``value`` when it is as strong as a generated token, else WeakUrlSecretTokenError."""
    token = value if isinstance(value, str) else ""
    if not (
        URL_SECRET_TOKEN_MIN_LENGTH <= len(token) <= URL_SECRET_TOKEN_MAX_LENGTH
        and _URL_SAFE_TOKEN.fullmatch(token)
    ):
        raise WeakUrlSecretTokenError(
            f"{field} must be {URL_SECRET_TOKEN_MIN_LENGTH} to {URL_SECRET_TOKEN_MAX_LENGTH} "
            "characters of A-Z, a-z, 0-9, '_' or '-'; omit it to have one generated"
        )
    return token
