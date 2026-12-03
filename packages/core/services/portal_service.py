"""Client portal — external-facing service for client self-service.

Clients authenticate with a portal token (generated per client, sent as the
``X-Portal-Token`` header).

A token is ``secrets.token_urlsafe(32)``. Only its SHA-256 digest is stored
(``Client.meta["portal_token_hash"]``) together with its expiry
(``Client.meta["portal_token_expires_at"]``, ``PORTAL_TOKEN_TTL_DAYS`` after
issue, default 30). Authentication looks the client up by digest. Generating
a token again rotates it (the previous one stops working at once), and an
authenticated client can rotate its own token before it expires.

Tokens issued before hashing (a plaintext ``Client.meta["portal_token"]``)
are converted on first use: the plaintext is replaced by its digest and the
token gets a fresh ``PORTAL_TOKEN_TTL_DAYS`` expiry from that moment.
Generating or revoking a token also removes any plaintext copy.
"""
import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.task import (
    TaskLogType,
)
from packages.core.models.people import Client
from packages.core.models.task import Task

logger = logging.getLogger(__name__)

_HASH_KEY = "portal_token_hash"
_EXPIRES_KEY = "portal_token_expires_at"
_ISSUED_KEY = "portal_token_issued_at"
_LEGACY_KEY = "portal_token"
_TOKEN_KEYS = (_HASH_KEY, _EXPIRES_KEY, _ISSUED_KEY, _LEGACY_KEY)
_DEFAULT_TTL_DAYS = 30
_MAX_TOKEN_LENGTH = 256


def portal_token_ttl() -> timedelta:
    """Lifetime of a portal token: ``PORTAL_TOKEN_TTL_DAYS`` (1..365, default 30)."""
    try:
        days = int(os.getenv("PORTAL_TOKEN_TTL_DAYS", str(_DEFAULT_TTL_DAYS)))
    except ValueError:
        days = _DEFAULT_TTL_DAYS
    return timedelta(days=min(max(1, days), 365))


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _expires_at(meta: dict) -> datetime | None:
    raw = meta.get(_EXPIRES_KEY)
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _store_token(client: Client, token: str, *, now: datetime) -> datetime:
    expires = now + portal_token_ttl()
    meta = dict(client.meta) if client.meta else {}
    for key in _TOKEN_KEYS:
        meta.pop(key, None)
    meta[_HASH_KEY] = _digest(token)
    meta[_ISSUED_KEY] = now.isoformat()
    meta[_EXPIRES_KEY] = expires.isoformat()
    client.meta = meta
    return expires


LEGACY_PORTAL_TOKEN_KEY = _LEGACY_KEY


def convert_legacy_portal_token(client: Client, *, now: datetime | None = None) -> bool:
    """Replace a pre-hashing plaintext token by its digest, with a fresh expiry.

    The client keeps using the same token until it expires. Returns False
    when the client holds no plaintext token. The caller flushes.
    """
    stored = (client.meta or {}).get(_LEGACY_KEY)
    if not isinstance(stored, str) or not stored:
        return False
    _store_token(client, stored, now=now or datetime.now(timezone.utc))
    return True


def portal_token_expires_at(client: Client) -> datetime | None:
    return _expires_at(client.meta or {})


async def generate_portal_token(
    db: AsyncSession, client_id: str, entity_id: str,
) -> tuple[str, datetime]:
    """Issue (or rotate) a client's portal token. Returns the plaintext once and its expiry."""
    result = await db.execute(
        select(Client).where(
            Client.id == client_id,
            Client.entity_id == entity_id,
            Client.deleted_at.is_(None),
        )
    )
    client = result.scalar_one_or_none()
    if not client:
        raise ValueError("Client not found")

    token = secrets.token_urlsafe(32)
    expires = _store_token(client, token, now=datetime.now(timezone.utc))
    await db.flush()
    return token, expires


async def rotate_portal_token(db: AsyncSession, client: Client) -> tuple[str, datetime]:
    """Replace an authenticated client's token with a fresh one (new expiry)."""
    token = secrets.token_urlsafe(32)
    expires = _store_token(client, token, now=datetime.now(timezone.utc))
    await db.flush()
    return token, expires


async def revoke_portal_token(db: AsyncSession, client_id: str, entity_id: str) -> bool:
    """Revoke portal access token for a client."""
    result = await db.execute(
        select(Client).where(Client.id == client_id, Client.entity_id == entity_id)
    )
    client = result.scalar_one_or_none()
    if not client:
        return False

    meta = dict(client.meta) if client.meta else {}
    for key in _TOKEN_KEYS:
        meta.pop(key, None)
    client.meta = meta
    await db.flush()
    return True


async def authenticate_portal(db: AsyncSession, token: str) -> Client | None:
    """Authenticate a client by their portal token: digest lookup, then expiry."""
    if not token or len(token) > _MAX_TOKEN_LENGTH:
        return None
    digest = _digest(token)
    now = datetime.now(timezone.utc)
    client = (await db.execute(
        select(Client).where(
            Client.meta[_HASH_KEY].astext == digest,
            Client.deleted_at.is_(None),
        ).limit(1)
    )).scalar_one_or_none()
    if client is not None:
        meta = client.meta or {}
        stored = meta.get(_HASH_KEY)
        expires = _expires_at(meta)
        if (
            isinstance(stored, str)
            and secrets.compare_digest(stored, digest)
            and expires is not None
            and expires > now
        ):
            return client
        return None

    # A token issued before hashing: convert it on first use. The database
    # matches the exact stored value; the comparison below is constant time.
    legacy = (await db.execute(
        select(Client).where(
            Client.meta[_LEGACY_KEY].astext == token,
            Client.deleted_at.is_(None),
        ).limit(1)
    )).scalar_one_or_none()
    stored = (legacy.meta or {}).get(_LEGACY_KEY) if legacy is not None else None
    if not isinstance(stored, str) or not secrets.compare_digest(stored, token):
        return None
    _store_token(legacy, token, now=now)
    await db.flush()
    logger.info("Converted a legacy plaintext portal token to a hashed one (client %s)", legacy.id)
    return legacy


async def submit_ticket(db: AsyncSession, client_id: str, entity_id: str, title: str, description: str = None, *, details: dict = None) -> Task:
    """Client submits a support ticket (creates a task)."""
    from packages.core.services.task_service import create_task

    task = await create_task(
        db, entity_id,
        title=title,
        description=description,
        task_type="client_ticket",
        details={
            **(details or {}),
            "submitted_by_client": client_id,
            "source": "portal",
        },
    )
    return task


async def list_client_tickets(db: AsyncSession, client_id: str, entity_id: str) -> list[Task]:
    """List tickets submitted by a client."""
    result = await db.execute(
        select(Task)
        .where(
            Task.entity_id == entity_id,
            Task.details["submitted_by_client"].astext == client_id,
        )
        .order_by(Task.created_at.desc())
        .limit(50)
    )
    return list(result.scalars().all())


async def get_client_ticket(db: AsyncSession, ticket_id: str, client_id: str, entity_id: str) -> Task | None:
    """Get a specific ticket — only if submitted by this client."""
    result = await db.execute(
        select(Task).where(
            Task.id == ticket_id,
            Task.entity_id == entity_id,
            Task.details["submitted_by_client"].astext == client_id,
        )
    )
    return result.scalar_one_or_none()


async def add_ticket_comment(db: AsyncSession, ticket_id: str, client_id: str, entity_id: str, content: str) -> dict:
    """Client adds a comment to their ticket."""
    ticket = await get_client_ticket(db, ticket_id, client_id, entity_id)
    if not ticket:
        raise ValueError("Ticket not found")

    from packages.core.constants.task_actors import TaskActor
    from packages.core.services.task_service import add_task_log
    log = await add_task_log(
        db, ticket_id,
        log_type=TaskLogType.CLIENT_COMMENT,
        content=content,
        actor=TaskActor.CLIENT,
        created_by=f"client:{client_id}",
    )
    return {"id": log.id, "content": content, "created_at": log.created_at.isoformat() if log.created_at else None}
