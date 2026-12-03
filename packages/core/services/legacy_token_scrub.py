"""One-time scrub of access secrets stored in plaintext before they were hashed.

Run once after the deploy that hashes team-invite and portal tokens
(``scripts/scrub_legacy_access_tokens.py``). It is idempotent: a second run
finds nothing to change.

* ``Staff.meta["invite_token"]``: removed. These pre-hashing invites already
  count as expired (they never match a lookup); the inviter re-sends them.
* Team-invite notifications (``team_invite_received`` / ``team_invite_sent``):
  the token and invite URL are removed from ``Notification.meta`` and from the
  pending outbox payload. A received notification keeps the invite id when it
  can still be derived from the invite's plaintext token, and its link points
  at ``/account?team_invite_id=...`` (or ``/account`` when it cannot).
* ``Client.meta["portal_token"]``: converted to the digest form with a fresh
  ``PORTAL_TOKEN_TTL_DAYS`` expiry, the same treatment a legacy token gets on
  first use. A client still holding the token keeps working until it expires;
  the plaintext leaves the database either way.

The returned counts never include token values.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlencode

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models.notification import Notification, NotificationOutboxEvent
from packages.core.models.people import Client
from packages.core.models.staff import Staff
from packages.core.services.portal_service import (
    LEGACY_PORTAL_TOKEN_KEY,
    convert_legacy_portal_token,
)

TEAM_INVITE_NOTIFICATION_TYPES = ("team_invite_received", "team_invite_sent")
_SECRET_KEYS = ("invite_token", "invite_url")


@dataclass
class ScrubReport:
    staff_invite_tokens: int = 0
    notifications: int = 0
    notifications_with_invite_id: int = 0
    outbox_payloads: int = 0
    portal_tokens: int = 0
    staff_ids: list[str] = field(default_factory=list)
    notification_ids: list[str] = field(default_factory=list)
    client_ids: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {
            "staff_invite_tokens": self.staff_invite_tokens,
            "notifications": self.notifications,
            "notifications_with_invite_id": self.notifications_with_invite_id,
            "outbox_payloads": self.outbox_payloads,
            "portal_tokens": self.portal_tokens,
        }


def _holds_secret(value) -> bool:
    if isinstance(value, dict):
        if any(key in value for key in _SECRET_KEYS):
            return True
        link = value.get("link")
        if isinstance(link, str) and "invite_token=" in link:
            return True
        return any(_holds_secret(item) for item in value.values())
    if isinstance(value, list):
        return any(_holds_secret(item) for item in value)
    return False


def _scrubbed(value, *, invite_id: str | None):
    """A copy of ``value`` without invite tokens or URLs (recursively)."""
    if isinstance(value, list):
        return [_scrubbed(item, invite_id=invite_id) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key in _SECRET_KEYS:
            continue
        if key == "link" and isinstance(item, str) and "invite_token=" in item:
            item = (
                f"/account?{urlencode({'team_invite_id': invite_id})}" if invite_id else "/account"
            )
        out[key] = _scrubbed(item, invite_id=invite_id)
    if invite_id and "invite_id" not in out and ("invite_token" in value):
        out["invite_id"] = invite_id
    return out


async def scrub_legacy_access_tokens(
    db: AsyncSession,
    *,
    apply: bool,
    now: datetime | None = None,
) -> ScrubReport:
    """Find (and with ``apply``, rewrite) legacy plaintext secrets. The caller commits."""
    now = now or datetime.now(timezone.utc)
    report = ScrubReport()

    legacy_staff = list((await db.execute(
        select(Staff).where(Staff.meta.has_key("invite_token"))
    )).scalars().all())
    # Derive invite ids for old notifications before the plaintext is gone.
    invite_ids_by_token = {
        token: staff.id
        for staff in legacy_staff
        if isinstance(token := (staff.meta or {}).get("invite_token"), str) and token
    }

    notifications = list((await db.execute(
        select(Notification).where(
            Notification.type.in_(TEAM_INVITE_NOTIFICATION_TYPES),
            or_(
                Notification.meta.has_key("invite_token"),
                Notification.meta.has_key("invite_url"),
                Notification.meta["link"].astext.contains("invite_token="),
            ),
        )
    )).scalars().all())
    for notification in notifications:
        meta = notification.meta or {}
        if not _holds_secret(meta):
            continue
        token = meta.get("invite_token")
        invite_id = meta.get("invite_id") or (
            invite_ids_by_token.get(token) if isinstance(token, str) else None
        )
        report.notifications += 1
        report.notification_ids.append(notification.id)
        if notification.type == "team_invite_received" and invite_id:
            report.notifications_with_invite_id += 1
        if apply:
            notification.meta = _scrubbed(
                meta, invite_id=invite_id if notification.type == "team_invite_received" else None,
            )
        outbox = (await db.execute(
            select(NotificationOutboxEvent).where(
                NotificationOutboxEvent.notification_id == notification.id,
            )
        )).scalar_one_or_none()
        if outbox is not None and _holds_secret(outbox.payload or {}):
            report.outbox_payloads += 1
            if apply:
                outbox.payload = _scrubbed(
                    outbox.payload or {},
                    invite_id=invite_id if notification.type == "team_invite_received" else None,
                )

    for staff in legacy_staff:
        report.staff_invite_tokens += 1
        report.staff_ids.append(staff.id)
        if apply:
            meta = dict(staff.meta or {})
            meta.pop("invite_token", None)
            staff.meta = meta

    clients = list((await db.execute(
        select(Client).where(Client.meta.has_key(LEGACY_PORTAL_TOKEN_KEY))
    )).scalars().all())
    for client in clients:
        stored = (client.meta or {}).get(LEGACY_PORTAL_TOKEN_KEY)
        if not isinstance(stored, str) or not stored:
            if apply:
                meta = dict(client.meta or {})
                meta.pop(LEGACY_PORTAL_TOKEN_KEY, None)
                client.meta = meta
        elif apply:
            convert_legacy_portal_token(client, now=now)
        report.portal_tokens += 1
        report.client_ids.append(client.id)

    if apply:
        await db.flush()
    return report
