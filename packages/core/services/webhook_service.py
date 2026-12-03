"""Webhook delivery service — register endpoints, sign & deliver events."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database_runtime import release_read_transaction
from packages.core.models.base import generate_ulid
from packages.core.models.webhook import WebhookDelivery, WebhookEndpoint
from packages.core.services.dashboard_http import (
    DashboardHttpError,
    create_public_https_transport,
    resolve_public_https_target,
    validate_dashboard_http_url,
)
from packages.core.services.webhook_event_catalog import endpoint_subscribes, unknown_event_names

logger = logging.getLogger(__name__)

MAX_CONSECUTIVE_FAILURES = 10
DELIVERY_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BODY_LENGTH = 1000
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_RESERVED_HEADERS = frozenset({
    "host", "connection", "content-length", "content-type", "transfer-encoding",
    "proxy-authorization", "proxy-connection", "keep-alive", "te", "trailer", "upgrade",
    "x-manor-signature", "x-manor-event", "x-manor-delivery", "x-manor-event-id",
})


def _validate_webhook_url(url: str) -> str:
    """Validate and normalize a webhook URL before storing or delivering it."""
    if not isinstance(url, str):
        raise ValueError("Webhook URL must be a string")

    try:
        return validate_dashboard_http_url(url, allow_nonstandard_port=True)
    except (DashboardHttpError, ValueError) as exc:
        raise ValueError("Webhook URL must be an absolute public HTTPS URL without credentials") from exc


def _validate_webhook_headers(headers: dict | None) -> dict[str, str]:
    if headers is None:
        return {}
    if not isinstance(headers, dict):
        raise ValueError("Webhook headers must be an object")
    normalized: dict[str, str] = {}
    names: set[str] = set()
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
            raise ValueError("Webhook header name is invalid")
        if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Webhook header value is invalid")
        folded = name.casefold()
        if folded in _RESERVED_HEADERS or folded in names:
            raise ValueError("Webhook headers cannot override delivery or transport headers")
        names.add(folded)
        normalized[name] = value
    return normalized


def _validate_event_names(events: list[str]) -> None:
    unknown = unknown_event_names(events)
    if unknown:
        raise ValueError(f"Manor does not send these events: {', '.join(unknown)}")


async def _send_webhook(
    endpoint: WebhookEndpoint, payload_bytes: bytes, event_type: str, delivery_id: str,
    *, event_id: str | None = None,
) -> tuple[int, str | None]:
    """Revalidate stored destinations on every send; never follow a redirect."""
    headers = {
        **_validate_webhook_headers(endpoint.headers),
        "Content-Type": "application/json",
        "X-Manor-Signature": _sign_payload(payload_bytes, endpoint.secret or ""),
        "X-Manor-Event": event_type,
        "X-Manor-Delivery": delivery_id,
        **({"X-Manor-Event-Id": event_id} if event_id else {}),
    }
    target = await resolve_public_https_target(
        _validate_webhook_url(endpoint.url), allow_nonstandard_port=True,
    )
    async with httpx.AsyncClient(
        timeout=DELIVERY_TIMEOUT_SECONDS,
        trust_env=False,
        follow_redirects=False,
        transport=create_public_https_transport(target),
    ) as client:
        async with client.stream("POST", target.url, content=payload_bytes, headers=headers) as response:
            # Only an audit preview is needed. Do not buffer an unbounded or
            # compressed response from an untrusted subscriber.
            body = bytearray()
            async for chunk in response.aiter_raw():
                body.extend(chunk[:MAX_RESPONSE_BODY_LENGTH - len(body)])
                if len(body) >= MAX_RESPONSE_BODY_LENGTH:
                    break
            preview = body.decode("utf-8", errors="replace") if body else None
            return response.status_code, preview


# ── Endpoint CRUD ──


async def create_endpoint(
    db: AsyncSession,
    entity_id: str,
    url: str,
    events: list[str],
    *,
    secret: Optional[str] = None,
    headers: Optional[dict] = None,
    description: Optional[str] = None,
    workspace_ids: Optional[list[str]] = None,
) -> WebhookEndpoint:
    """Register a new webhook endpoint."""
    _validate_event_names(events or [])
    url = _validate_webhook_url(url)
    headers = _validate_webhook_headers(headers)
    secret = secret or secrets.token_hex(32)
    endpoint = WebhookEndpoint(
        id=generate_ulid(),
        entity_id=entity_id,
        url=url,
        secret=secret,
        events=events or [],
        workspace_ids=list(dict.fromkeys(workspace_ids or [])),
        headers=headers or {},
        description=description,
        enabled=True,
        consecutive_failures=0,
    )
    db.add(endpoint)
    await db.flush()
    return endpoint


async def list_endpoints(
    db: AsyncSession, entity_id: str
) -> list[WebhookEndpoint]:
    """List all webhook endpoints for an entity."""
    result = await db.execute(
        select(WebhookEndpoint)
        .where(WebhookEndpoint.entity_id == entity_id)
        .order_by(WebhookEndpoint.created_at.desc())
    )
    return list(result.scalars().all())


async def get_endpoint(
    db: AsyncSession, endpoint_id: str, entity_id: str
) -> WebhookEndpoint | None:
    """Get a single webhook endpoint, scoped to entity."""
    result = await db.execute(
        select(WebhookEndpoint).where(
            WebhookEndpoint.id == endpoint_id,
            WebhookEndpoint.entity_id == entity_id,
        )
    )
    return result.scalar_one_or_none()


async def update_endpoint(
    db: AsyncSession, endpoint_id: str, entity_id: str, **kwargs
) -> WebhookEndpoint | None:
    """Update a webhook endpoint. Returns None if not found."""
    endpoint = await get_endpoint(db, endpoint_id, entity_id)
    if not endpoint:
        return None
    if "url" in kwargs and kwargs["url"] is not None:
        kwargs = {**kwargs, "url": _validate_webhook_url(kwargs["url"])}
    if "headers" in kwargs:
        kwargs = {**kwargs, "headers": _validate_webhook_headers(kwargs["headers"])}
    if kwargs.get("events") is not None:
        _validate_event_names(kwargs["events"])
    if kwargs.get("workspace_ids") is not None:
        kwargs = {**kwargs, "workspace_ids": list(dict.fromkeys(kwargs["workspace_ids"]))}
    elif "workspace_ids" in kwargs:
        # A null list leaves the Workspaces as they were; an empty list means every Workspace.
        kwargs = {key: value for key, value in kwargs.items() if key != "workspace_ids"}
    for key, value in kwargs.items():
        if hasattr(endpoint, key):
            setattr(endpoint, key, value)
    await db.flush()
    await db.refresh(endpoint)
    return endpoint


async def delete_endpoint(
    db: AsyncSession, endpoint_id: str, entity_id: str
) -> bool:
    """Delete a webhook endpoint. Returns True if deleted."""
    endpoint = await get_endpoint(db, endpoint_id, entity_id)
    if not endpoint:
        return False
    await db.delete(endpoint)
    await db.flush()
    return True


# ── Test & Delivery ──


async def test_endpoint(
    db: AsyncSession, endpoint_id: str, entity_id: str
) -> dict:
    """Send a test ping event to a webhook endpoint."""
    endpoint = await get_endpoint(db, endpoint_id, entity_id)
    if not endpoint:
        return {"success": False, "error": "Endpoint not found"}

    test_payload = {"event": "webhook.test", "data": {"message": "Hello from Manor AI"}}
    delivery_id = generate_ulid()
    test_payload["webhook_id"] = delivery_id
    test_payload["timestamp"] = datetime.now(timezone.utc).isoformat()

    payload_bytes = json.dumps(test_payload).encode()
    delivery = WebhookDelivery(
        id=delivery_id,
        endpoint_id=endpoint.id,
        event_type="webhook.test",
        payload=test_payload,
        status="pending",
        attempt=1,
    )

    # Provider latency must not retain the endpoint lookup transaction.
    await release_read_transaction(db)
    start = time.monotonic()
    try:
        status_code, response_body = await _send_webhook(endpoint, payload_bytes, "webhook.test", delivery_id)
        duration = (time.monotonic() - start) * 1000

        delivery.status_code = status_code
        delivery.response_body = response_body
        delivery.duration_ms = duration

        if 200 <= status_code < 300:
            delivery.status = "success"
            endpoint.last_status = "success"
            endpoint.consecutive_failures = 0
        else:
            delivery.status = "failed"
            delivery.error = f"HTTP {status_code}"
            endpoint.last_status = "failed"
            endpoint.consecutive_failures += 1
    except Exception:
        duration = (time.monotonic() - start) * 1000
        delivery.status = "failed"
        delivery.error = "Webhook request failed or destination was rejected"
        delivery.duration_ms = duration
        endpoint.last_status = "failed"
        endpoint.consecutive_failures += 1

    endpoint.last_triggered_at = datetime.now(timezone.utc)
    db.add(delivery)
    await db.flush()

    return {
        "success": delivery.status == "success",
        "delivery_id": delivery.id,
        "status_code": delivery.status_code,
        "duration_ms": delivery.duration_ms,
        "error": delivery.error,
    }


async def deliver_event(
    entity_id: str, event_type: str, payload: dict, *,
    db: AsyncSession | None = None,
    before_send: Callable[[], Awaitable[None]] | None = None,
    event_id: str | None = None,
    workspace_id: str | None = None,
    attempt: int = 1,
    completed_endpoint_ids: frozenset[str] = frozenset(),
    mark_endpoint_completed: Callable[[str], Awaitable[None]] | None = None,
) -> dict[str, int]:
    """Deliver using one coordinator session, or own a session for direct calls.

    ``event_id`` stays the same on every attempt so receivers can deduplicate;
    endpoints in ``completed_endpoint_ids`` already have this event and are skipped.
    """
    envelope = {
        "before_send": before_send,
        "event_id": event_id,
        "workspace_id": workspace_id,
        "attempt": attempt,
        "completed_endpoint_ids": completed_endpoint_ids,
        "mark_endpoint_completed": mark_endpoint_completed,
    }
    if db is not None:
        return await _deliver_event_in_session(db, entity_id, event_type, payload, **envelope)
    from packages.core.database import async_session

    async with async_session() as owned_db:
        return await _deliver_event_in_session(owned_db, entity_id, event_type, payload, **envelope)


async def _deliver_event_in_session(
    db: AsyncSession, entity_id: str, event_type: str, payload: dict, *,
    before_send: Callable[[], Awaitable[None]] | None,
    event_id: str | None,
    workspace_id: str | None,
    attempt: int,
    completed_endpoint_ids: frozenset[str],
    mark_endpoint_completed: Callable[[str], Awaitable[None]] | None,
) -> dict[str, int]:
    attempted = 0
    delivered = 0
    result = await db.execute(
        select(WebhookEndpoint).where(
            WebhookEndpoint.entity_id == entity_id,
            WebhookEndpoint.enabled.is_(True),
        )
    )
    endpoints = result.scalars().all()

    endpoint_ids = [endpoint.id for endpoint in endpoints]
    await db.commit()
    for endpoint_id in endpoint_ids:
        # Re-read after the previous network call: endpoints may be disabled
        # or edited while another subscriber is slow.
        endpoint = (await db.execute(
            select(WebhookEndpoint).where(
                WebhookEndpoint.id == endpoint_id,
                WebhookEndpoint.entity_id == entity_id,
                WebhookEndpoint.enabled.is_(True),
            ).execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if (
            endpoint is None
            or endpoint.id in completed_endpoint_ids
            or not endpoint_subscribes(endpoint, event_type, workspace_id)
        ):
            await db.commit()
            continue
        if before_send is not None:
            await before_send()
        attempted += 1
        succeeded = await _deliver_to_endpoint(
            db, endpoint, event_type, payload,
            event_id=event_id, workspace_id=workspace_id, attempt=attempt,
        )
        # Persist this receipt before waiting on the next provider.
        await db.commit()
        if succeeded:
            delivered += 1
            if mark_endpoint_completed is not None:
                await mark_endpoint_completed(endpoint.id)
    return {
        "attempted": attempted,
        "delivered": delivered,
        "failed": attempted - delivered,
    }


async def _deliver_to_endpoint(
    db: AsyncSession,
    endpoint: WebhookEndpoint,
    event_type: str,
    payload: dict,
    *,
    event_id: str | None = None,
    workspace_id: str | None = None,
    attempt: int = 1,
) -> bool:
    """Deliver a single event to a single endpoint."""
    delivery_id = generate_ulid()
    full_payload = {
        "event": event_type,
        # Stable across retries; receivers deduplicate on it.
        "event_id": event_id,
        "workspace_id": workspace_id,
        "attempt": attempt,
        "data": payload,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        # One per delivery attempt.
        "webhook_id": delivery_id,
    }

    # The signature covers these exact bytes, envelope fields included.
    payload_bytes = json.dumps(full_payload).encode()
    delivery = WebhookDelivery(
        id=delivery_id,
        endpoint_id=endpoint.id,
        event_type=event_type,
        payload=full_payload,
        status="pending",
        attempt=attempt,
    )

    # Provider latency must not retain the endpoint lookup transaction.
    await release_read_transaction(db)
    start = time.monotonic()
    try:
        status_code, response_body = await _send_webhook(
            endpoint, payload_bytes, event_type, delivery_id, event_id=event_id,
        )
        duration = (time.monotonic() - start) * 1000

        delivery.status_code = status_code
        delivery.response_body = response_body
        delivery.duration_ms = duration

        if 200 <= status_code < 300:
            delivery.status = "success"
            endpoint.last_status = "success"
            endpoint.consecutive_failures = 0
        else:
            delivery.status = "failed"
            delivery.error = f"HTTP {status_code}"
            endpoint.last_status = "failed"
            endpoint.consecutive_failures += 1
    except Exception:
        duration = (time.monotonic() - start) * 1000
        delivery.status = "failed"
        delivery.error = "Webhook request failed or destination was rejected"
        delivery.duration_ms = duration
        endpoint.last_status = "failed"
        endpoint.consecutive_failures += 1

    endpoint.last_triggered_at = datetime.now(timezone.utc)

    # Auto-disable after too many consecutive failures
    if endpoint.consecutive_failures > MAX_CONSECUTIVE_FAILURES:
        endpoint.enabled = False
        logger.warning(
            "Webhook endpoint %s auto-disabled after %d consecutive failures",
            endpoint.id, endpoint.consecutive_failures,
        )

    db.add(delivery)
    return delivery.status == "success"


async def list_deliveries(
    db: AsyncSession, endpoint_id: str, entity_id: str, limit: int = 50
) -> list[WebhookDelivery]:
    """List delivery attempts for an endpoint (after verifying ownership)."""
    # Verify the endpoint belongs to the entity
    endpoint = await get_endpoint(db, endpoint_id, entity_id)
    if not endpoint:
        return []
    result = await db.execute(
        select(WebhookDelivery)
        .where(WebhookDelivery.endpoint_id == endpoint_id)
        .order_by(WebhookDelivery.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


def _sign_payload(payload_bytes: bytes, secret: str) -> str:
    """HMAC-SHA256 signature."""
    return hmac.new(secret.encode(), payload_bytes, hashlib.sha256).hexdigest()
