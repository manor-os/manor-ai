"""Verify Google's optional authentication-strength proof, independent of the login profile."""
import asyncio

import jwt


_keys = jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs", timeout=3)


def _verify(token: str, audiences: list[str], subject: str) -> bool:
    try:
        key = _keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token, key.key, algorithms=["RS256"], audience=audiences,
            issuer=["accounts.google.com", "https://accounts.google.com"],
            options={"require": ["iat", "exp", "sub", "aud", "iss"], "strict_aud": False},
        )
    except (jwt.PyJWTError, ValueError, TypeError):
        return False
    return (
        claims["sub"] == subject and isinstance(claims["aud"], str)
        and claims.get("azp", claims["aud"]) in audiences
        and isinstance(claims.get("amr"), list) and "mfa" in claims["amr"]
    )


async def has_google_mfa(token: str | None, audiences: list[str], subject: str) -> bool:
    if not token:
        return False
    return await asyncio.to_thread(_verify, token, audiences, subject)
