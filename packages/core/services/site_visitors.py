"""Who may open a members-only site, and the visitor's session on the site's own host.

A site's ``access`` is ``public`` or ``members``. Members are the people who
may read the site's Workspace (or, for a site with no Workspace, its
company's members, never an outside collaborator).

A site never shares the app's origin, so it cannot read the app's sign-in.
Signing in goes through the app instead:

1. the site host sends an unsigned visitor to ``{APP_URL}/site-access``;
2. that page, signed in, asks for a pass (``issue_pass``): a one-time code
   kept 60 seconds, made only for a member;
3. the browser brings the code back to ``/__manor/access`` on the site host,
   which takes it once (``take_pass``) and sets a session cookie for that
   host alone (``sign_session``).

The session names the person, the site and the person's token version (a
sign-out everywhere ends it), signed with a key derived for this use only,
so it can never pass as an API token. Every request re-checks membership,
cached for a minute (``member_identity``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from typing import Any

import jwt

logger = logging.getLogger(__name__)

ACCESS_MODES = ("public", "members")
SESSION_COOKIE = "__manor_access"
SESSION_SECONDS = 8 * 3600
PASS_SECONDS = 60
_PASS_KEY = "site:pass:"
_CHECK_SECONDS = 60
_checked: dict[tuple[str, str, int], tuple[float, dict[str, str] | None]] = {}


def _key() -> bytes:
    from packages.core.config import get_settings

    return hashlib.sha256(b"manor-site-visitor:" + get_settings().JWT_SECRET_KEY.encode("utf-8")).digest()


def sign_session(*, site_id: str, user_id: str, token_version: int) -> str:
    now = int(time.time())
    return jwt.encode({"typ": "site_visitor", "site": site_id, "sub": user_id, "tv": int(token_version),
                       "iat": now, "exp": now + SESSION_SECONDS}, _key(), algorithm="HS256")


def read_session(token: str | None, *, site_id: str) -> tuple[str, int] | None:
    """``(user_id, token_version)`` from a valid session for this site, else None."""
    if not token or len(token) > 2048:
        return None
    try:
        claims = jwt.decode(token, _key(), algorithms=["HS256"], options={"require": ["exp", "sub", "site"]})
    except jwt.PyJWTError:
        return None
    if claims.get("typ") != "site_visitor" or claims.get("site") != site_id:
        return None
    return str(claims["sub"]), int(claims.get("tv") or 0)


async def _redis():
    try:
        from packages.core.cache import _get_redis

        return await _get_redis()
    except Exception:  # pragma: no cover - cache import/connection issues
        return None


async def issue_pass(*, site_id: str, user_id: str, token_version: int) -> str | None:
    """A one-time code for this person and site; None when it could not be kept."""
    r = await _redis()
    if r is None:
        return None
    code = secrets.token_urlsafe(32)
    try:
        await r.set(f"{_PASS_KEY}{code}", json.dumps({"site": site_id, "user": user_id, "tv": int(token_version)}),
                    ex=PASS_SECONDS)
    except Exception as exc:
        logger.warning("Could not keep a site pass: %s", exc)
        return None
    return code


async def take_pass(code: str | None, *, site_id: str) -> tuple[str, int] | None:
    """``(user_id, token_version)`` the code was made for, once, and only on its own site."""
    if not code or len(code) > 128:
        return None
    r = await _redis()
    if r is None:
        return None
    try:
        raw = await r.getdel(f"{_PASS_KEY}{code}")
    except Exception as exc:
        logger.warning("Could not read a site pass: %s", exc)
        return None
    if not raw:
        return None
    held = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
    if held.get("site") != site_id:
        return None
    return str(held["user"]), int(held.get("tv") or 0)


async def may_enter(db, *, site, user_id: str, token_version: int) -> dict[str, str] | None:
    """The person's identity ``{"id", "email"}`` when they may open this site now, else None."""
    from sqlalchemy import select

    from packages.core.models.user import User
    from packages.core.services.actor_authorization import AuthenticatedUserCredential
    from packages.core.services.collaborator_scope import collaborator_live_workspaces
    from packages.core.services.permission_gate import ResourcePermissionGate

    user = await db.scalar(select(User).where(User.id == user_id))
    if user is None:
        return None
    if int(getattr(user, "token_version", 0) or 0) != int(token_version):
        return None
    credential = AuthenticatedUserCredential(user_id=str(user.id), entity_id=str(site.entity_id),
                                             token_version=int(token_version))
    workspace_id = str(site.workspace_id or "").strip()
    scope = await collaborator_live_workspaces(db, user_id=str(user.id), entity_id=str(site.entity_id))
    if workspace_id:
        if scope is not None and workspace_id not in scope:
            return None
        if await ResourcePermissionGate.authorize_workspace_read(
            db, credential=credential, workspace_id=workspace_id,
        ) is None:
            return None
    else:
        from packages.core.services.actor_authorization import resolve_current_user_actor

        if scope is not None or await resolve_current_user_actor(db, credential) is None:
            return None
    return {"id": str(user.id), "email": str(user.email or "")}


async def member_identity(db, *, site, user_id: str, token_version: int) -> dict[str, str] | None:
    """``may_enter``, remembered for a minute per person and site."""
    key = (site.id, user_id, int(token_version))
    now = time.monotonic()
    held = _checked.get(key)
    if held is not None and now - held[0] < _CHECK_SECONDS:
        return held[1]
    identity = await may_enter(db, site=site, user_id=user_id, token_version=token_version)
    if len(_checked) > 5000:
        _checked.clear()
    _checked[key] = (now, identity)
    return identity


def forget(site_id: str | None = None) -> None:
    """Drop remembered checks (tests; or a site whose access changed)."""
    if site_id is None:
        _checked.clear()
        return
    for key in [k for k in _checked if k[0] == site_id]:
        _checked.pop(key, None)


def safe_next(value: Any) -> str:
    """A path on the same host to return to; anything else becomes ``/``."""
    text = str(value or "/")
    if not text.startswith("/") or text.startswith("//") or "\\" in text or any(ord(c) < 32 for c in text):
        return "/"
    return text[:2000]
