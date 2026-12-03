"""Shared helpers for issuing and accepting staff invitation tokens.

An invite token is ``secrets.token_urlsafe(32)``. Only its SHA-256 digest is
stored (``Staff.meta["invite_token_hash"]``), with the moment it stops working
(``Staff.meta["invite_expires_at"]``, 48 hours after issue). Lookup is by
digest; the plaintext is shown once to the inviter and sent in the invite
email, never persisted. Re-sending issues a fresh token and restarts the
clock. A pending invite from before hashing (a plaintext
``meta["invite_token"]`` with no digest) never matches and counts as expired:
the inviter re-sends it.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.i18n import SUPPORTED_LOCALES, get_locale
from packages.core.models.base import generate_ulid
from packages.core.models.staff import Staff, StaffRole
from packages.core.models.user import OAuthAccount, User
from packages.core.models.workspace import Workspace, WorkspaceStaff
from packages.core.services.auth_service import (
    activate_user_membership,
    ensure_user_membership,
)
from packages.core.services.workspace_access import set_link_columns


_SYSTEM_ROLE_NAMES = {"owner", "admin", "member", "viewer"}


@dataclass
class TeamInviteAcceptResult:
    user: User
    staff: Staff


INVITE_TOKEN_TTL = timedelta(hours=48)

_INVITE_HASH_KEY = "invite_token_hash"
_INVITE_EXPIRES_KEY = "invite_expires_at"
_INVITE_ISSUED_KEY = "invite_issued_at"
# Plaintext tokens written before invites were hashed. Never matched; removed
# whenever the invite is re-issued, accepted, declined or redirected.
_LEGACY_INVITE_TOKEN_KEY = "invite_token"
_INVITE_KEYS = (_INVITE_HASH_KEY, _INVITE_EXPIRES_KEY, _INVITE_ISSUED_KEY, _LEGACY_INVITE_TOKEN_KEY)

INVALID_INVITE_DETAIL = "Invalid or expired invite token."
EXPIRED_INVITE_DETAIL = {
    "code": "team_invite.expired",
    "message": "This invitation has expired. Ask your team admin to send a new one.",
}


def _normalize_email(value: str | None) -> str:
    return (value or "").strip().lower()


def invite_token_digest(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def issue_invite_token(staff: Staff, *, now: datetime | None = None) -> tuple[str, datetime]:
    """Give ``staff`` a fresh invite token; any earlier token stops working.

    Returns the plaintext token (to show and send once) and its expiry. The
    caller flushes.
    """
    issued = now or datetime.now(timezone.utc)
    expires = issued + INVITE_TOKEN_TTL
    token = secrets.token_urlsafe(32)
    meta = clear_invite_token(dict(staff.meta or {}))
    meta[_INVITE_HASH_KEY] = invite_token_digest(token)
    meta[_INVITE_ISSUED_KEY] = issued.isoformat()
    meta[_INVITE_EXPIRES_KEY] = expires.isoformat()
    staff.meta = meta
    return token, expires


def clear_invite_token(meta: dict) -> dict:
    """Drop every invite-token field (hashed or legacy plaintext) from ``meta``."""
    for key in _INVITE_KEYS:
        meta.pop(key, None)
    return meta


def invite_expires_at(staff: Staff) -> datetime | None:
    raw = (staff.meta or {}).get(_INVITE_EXPIRES_KEY)
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def invite_is_live(staff: Staff, *, now: datetime | None = None) -> bool:
    """True while a pending invite has an unexpired hashed token."""
    if staff.status != "invited" or staff.deleted_at is not None:
        return False
    if not (staff.meta or {}).get(_INVITE_HASH_KEY):
        return False
    expires = invite_expires_at(staff)
    return expires is not None and expires > (now or datetime.now(timezone.utc))


def require_live_invite(staff: Staff) -> Staff:
    """Raise 410 for a pending invite whose token expired (or predates hashing)."""
    if not invite_is_live(staff):
        raise HTTPException(410, EXPIRED_INVITE_DETAIL)
    return staff


async def _pending_staff_for_token(db: AsyncSession, token: str) -> Staff:
    if not token or len(token) > 256:
        raise HTTPException(400, INVALID_INVITE_DETAIL)
    digest = invite_token_digest(token)
    staff = (await db.execute(
        select(Staff).where(
            Staff.status == "invited",
            Staff.deleted_at.is_(None),
            Staff.meta[_INVITE_HASH_KEY].astext == digest,
        ).limit(1)
    )).scalar_one_or_none()
    stored = (staff.meta or {}).get(_INVITE_HASH_KEY) if staff is not None else None
    if not isinstance(stored, str) or not secrets.compare_digest(stored, digest):
        raise HTTPException(400, INVALID_INVITE_DETAIL)
    return require_live_invite(staff)


async def pending_staff_for_token(db: AsyncSession, token: str) -> Staff | None:
    """Return the live pending staff invite for a token without raising.

    Unknown, expired and pre-hashing tokens all return ``None``.
    """
    if not token:
        return None
    try:
        return await _pending_staff_for_token(db, token)
    except HTTPException:
        return None


def _check_invite_email(staff: Staff, email: str | None) -> Staff:
    if not staff.email:
        raise HTTPException(400, "Invite has no email on file; cannot accept.")
    if email and _normalize_email(email) != _normalize_email(staff.email):
        raise HTTPException(400, "Invite email does not match.")
    return staff


async def _load_invited_staff(
    db: AsyncSession,
    *,
    token: str,
    email: str | None,
) -> Staff:
    staff = await _pending_staff_for_token(db, token)
    return _check_invite_email(staff, email)


async def _legacy_role_for_staff(db: AsyncSession, staff: Staff) -> str:
    role_name = "member"
    if staff.role_id:
        role_row = await db.get(StaffRole, staff.role_id)
        if role_row and role_row.entity_id == staff.entity_id:
            role_name = (role_row.name or "member").lower()
            if role_name not in _SYSTEM_ROLE_NAMES:
                role_name = "member"
    return role_name


async def _user_for_staff_email(db: AsyncSession, staff: Staff) -> User | None:
    email = _normalize_email(staff.email)
    result = await db.execute(
        select(User).where(
            func.lower(User.email) == email,
            User.deleted_at.is_(None),
        )
    )
    return result.scalar_one_or_none()


async def _activate_staff_membership(
    db: AsyncSession,
    *,
    staff: Staff,
    user: User,
    name: str | None = None,
    phone: str | None = None,
    avatar_url: str | None = None,
) -> None:
    staff.user_id = user.id
    staff.status = "active"
    if name:
        staff.name = name
    if phone:
        staff.phone = phone
    if avatar_url and not staff.avatar_url:
        staff.avatar_url = avatar_url

    meta = dict(staff.meta or {})
    workspace_ids = meta.pop("workspace_ids", []) or []
    if not isinstance(workspace_ids, list):
        workspace_ids = []
    clear_invite_token(meta)
    staff.meta = meta

    valid_workspace_ids: set[str] = set()
    if workspace_ids:
        valid_workspace_ids = set((await db.execute(
            select(Workspace.id).where(
                Workspace.id.in_(workspace_ids),
                Workspace.entity_id == staff.entity_id,
                Workspace.deleted_at.is_(None),
            )
        )).scalars().all())

    for ws_id in workspace_ids:
        if ws_id not in valid_workspace_ids:
            continue
        existing_rows = list((await db.execute(
            select(WorkspaceStaff).where(
                WorkspaceStaff.workspace_id == ws_id,
                or_(
                    WorkspaceStaff.staff_id == staff.id,
                    WorkspaceStaff.user_id == user.id,
                ),
            )
        )).scalars().all())
        if existing_rows:
            existing = next(
                (row for row in existing_rows if row.user_id == user.id),
                existing_rows[0],
            )
            role_rank = {"viewer": 0, "contributor": 1, "editor": 2, "owner": 3}
            # A seat derived from a collaboration grant never contributes its
            # role: the invite makes the seat customer-managed from here on.
            existing.role = max(
                (
                    str(row.role)
                    for row in existing_rows
                    if str(row.role) in role_rank and row.collaboration_id is None
                ),
                key=role_rank.__getitem__,
                default="viewer",
            )
            existing.user_id = user.id
            existing.status = "active"
            existing.collaboration_id = None
            # Accepting a fresh invite creates an indefinite membership. Do not
            # carry an expired lease forward from a historical duplicate row.
            existing.expires_at = None
            for duplicate in existing_rows:
                if duplicate is not existing:
                    await db.delete(duplicate)
            # The Staff link alone is not an authority change (see set_link_columns).
            await set_link_columns(db, existing, staff_id=staff.id)
            continue
        db.add(WorkspaceStaff(
            id=generate_ulid(),
            workspace_id=ws_id,
            staff_id=staff.id,
            user_id=user.id,
            role="viewer",
            status="active",
        ))

    role = await _legacy_role_for_staff(db, staff)
    membership = await ensure_user_membership(
        db,
        user=user,
        entity_id=staff.entity_id,
        role=role,
        status="active",
        staff_id=staff.id,
        is_primary=(user.entity_id == staff.entity_id),
    )
    await activate_user_membership(db, user=user, membership=membership)


async def load_pending_invite(db: AsyncSession, token: str) -> Staff:
    """The live pending invite for ``token``: 400 when unknown, 410 when expired."""
    return await _pending_staff_for_token(db, token)


async def accept_team_invite_for_user(
    db: AsyncSession,
    *,
    token: str,
    user: User,
    name: str | None = None,
    phone: str | None = None,
) -> TeamInviteAcceptResult:
    """Consume a pending staff invite for an already-authenticated user."""
    staff = await _load_invited_staff(db, token=token, email=user.email)
    return await accept_staff_invite_for_user(db, staff=staff, user=user, name=name, phone=phone)


async def accept_staff_invite_for_user(
    db: AsyncSession,
    *,
    staff: Staff,
    user: User,
    name: str | None = None,
    phone: str | None = None,
) -> TeamInviteAcceptResult:
    """Accept a pending invite the signed-in invitee picked from their own list.

    The invite is addressed to the user's own email, so no token is needed,
    but it must still be live (unexpired).
    """
    require_live_invite(staff)
    _check_invite_email(staff, user.email)
    if staff.user_id and staff.user_id != user.id:
        raise HTTPException(409, "Invite has already been accepted by another account.")

    await _activate_staff_membership(
        db,
        staff=staff,
        user=user,
        name=name,
        phone=phone,
    )
    await db.flush()
    return TeamInviteAcceptResult(user=user, staff=staff)


async def decline_team_invite_for_user(
    db: AsyncSession,
    *,
    token: str,
    user: User,
) -> Staff:
    """Mark a pending invite as declined for the authenticated invitee."""
    staff = await _load_invited_staff(db, token=token, email=user.email)
    return await decline_staff_invite_for_user(db, staff=staff, user=user)


async def decline_staff_invite_for_user(
    db: AsyncSession,
    *,
    staff: Staff,
    user: User,
) -> Staff:
    """Decline a pending invite addressed to the signed-in user.

    Declining needs no live token: an expired invite can still be dismissed.
    """
    if staff.status != "invited":
        raise HTTPException(404, "Pending invite not found")
    _check_invite_email(staff, user.email)
    if staff.user_id and staff.user_id != user.id:
        raise HTTPException(409, "Invite has already been accepted by another account.")
    staff.meta = clear_invite_token(dict(staff.meta or {}))
    staff.status = "declined"
    await db.flush()
    return staff


async def _upsert_oauth_account(
    db: AsyncSession,
    *,
    user: User,
    provider: str,
    provider_user_id: str,
    access_token: str | None,
    refresh_token: str | None,
) -> None:
    from packages.core.services.oauth_account_credentials import store_oauth_account_tokens

    oauth = (await db.execute(
        select(OAuthAccount).where(
            OAuthAccount.provider == provider,
            OAuthAccount.provider_user_id == provider_user_id,
        )
    )).scalar_one_or_none()
    if oauth:
        if oauth.user_id != user.id:
            raise HTTPException(409, "Google account is already linked to another user.")
        store_oauth_account_tokens(
            oauth,
            access_token=access_token,
            refresh_token=refresh_token,
            requester_id=user.id,
        )
        await db.flush()
        return

    oauth = OAuthAccount(
        id=generate_ulid(),
        user_id=user.id,
        provider=provider,
        provider_user_id=provider_user_id,
    )
    store_oauth_account_tokens(
        oauth,
        access_token=access_token,
        refresh_token=refresh_token,
        preserve_existing_refresh=False,
        requester_id=user.id,
    )
    db.add(oauth)
    await db.flush()


async def accept_team_invite_with_oauth(
    db: AsyncSession,
    *,
    token: str,
    provider: str,
    provider_user_id: str,
    email: str,
    display_name: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    avatar_url: str | None = None,
    access_token: str | None = None,
    refresh_token: str | None = None,
    locale: str | None = None,
) -> TeamInviteAcceptResult:
    staff = await _load_invited_staff(db, token=token, email=email)
    user = await _user_for_staff_email(db, staff)
    name_hint = display_name or staff.name or staff.email.split("@")[0]

    if user is not None:
        if user.status in {"pending", "invited"}:
            user.status = "active"
        if display_name and not user.display_name:
            user.display_name = display_name
        if first_name and not user.first_name:
            user.first_name = first_name
        if last_name and not user.last_name:
            user.last_name = last_name
        if avatar_url and not user.avatar_url:
            user.avatar_url = avatar_url
        await _upsert_oauth_account(
            db,
            user=user,
            provider=provider,
            provider_user_id=provider_user_id,
            access_token=access_token,
            refresh_token=refresh_token,
        )
        await _activate_staff_membership(
            db,
            staff=staff,
            user=user,
            name=display_name,
            avatar_url=avatar_url,
        )
        await db.flush()
        return TeamInviteAcceptResult(user=user, staff=staff)

    initial_locale = (locale or get_locale()).strip().lower().replace("_", "-").split("-", 1)[0]
    user = User(
        id=generate_ulid(),
        entity_id=staff.entity_id,
        email=staff.email,
        display_name=name_hint,
        first_name=first_name,
        last_name=last_name,
        avatar_url=avatar_url,
        password_hash="oauth_no_password",
        locale=initial_locale if initial_locale in SUPPORTED_LOCALES else "en",
        role=await _legacy_role_for_staff(db, staff),
        status="active",
    )
    db.add(user)
    await db.flush()

    await _upsert_oauth_account(
        db,
        user=user,
        provider=provider,
        provider_user_id=provider_user_id,
        access_token=access_token,
        refresh_token=refresh_token,
    )
    await _activate_staff_membership(
        db,
        staff=staff,
        user=user,
        name=display_name,
        avatar_url=avatar_url,
    )
    await db.flush()
    return TeamInviteAcceptResult(user=user, staff=staff)
