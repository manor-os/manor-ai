"""Inbound Nango webhook receiver.

Nango forwards two flavours of events to a single configured webhook URL:

  1. **Auth events** — connection created / updated / deleted. We don't
     dispatch these; we just log them so admins can see the connection
     lifecycle and potentially trigger a re-sync from the
     ``/connections/sync`` endpoint.

  2. **Forward events** — the raw webhook body the provider sent to
     Nango (Slack ``event_callback``, GitHub ``push``, etc.). We unwrap
     the envelope, look up which Manor entity owns this Nango
     connection, and route through the existing channel inbound
     pipeline (``adapter.parse_inbound`` → ``handle_inbound_message`` →
     ``dispatch_inbound_task``) so message events end up in the same
     code path as native webhooks.

Nango 0.36 sends bare webhook POSTs without a signature header. Manor
authenticates the derived ``nango_webhook_token`` query parameter that
bootstrap adds to the configured webhook URL.
"""
from __future__ import annotations

import hmac
import json
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from packages.core.constants.channels import uses_durable_inbound_receipt
from packages.core.database import async_session
from packages.core.models.channel import ChannelConfig, MessageLog
from packages.core.models.document import Integration
from packages.core.models.nango_webhook_event import NangoWebhookEvent
from packages.core.services.channel_inbound_receipts import (
    WEBHOOK_ROUTER_SOURCE,
    InboundDispatchClaimOutcome,
    claim_inbound_dispatch,
    mark_inbound_dispatch_published,
    read_dispatch_metadata,
    release_inbound_dispatch_claim,
    write_dispatch_metadata,
)
from packages.core.services.channel_service import handle_inbound_message
from packages.core.services.nango_bootstrap import _derive_webhook_token
from packages.core.tasks.channel_tasks import dispatch_inbound_task

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/nango", tags=["nango"])


def _verify_webhook_token(token: Optional[str]) -> bool:
    """Verify the query token without accepting a body-signature fallback."""
    expected = _derive_webhook_token()
    if not expected:
        logger.warning(
            "Nango webhook rejected because no NANGO_CONNECT_HMAC_KEY or NANGO_SECRET_KEY is set"
        )
        return False
    if not token or not token.isascii():
        return False
    return hmac.compare_digest(expected, token)


@router.post("/webhook")
async def nango_webhook(request: Request) -> dict:
    body = await request.body()

    tokens = request.query_params.getlist("nango_webhook_token")
    if len(tokens) != 1 or not _verify_webhook_token(tokens[0]):
        # Log the rejection too so admins can see token mismatches
        # while debugging webhook setup.
        async with async_session() as db:
            db.add(NangoWebhookEvent(
                nango_type="unknown",
                processing_status="rejected",
                processing_detail="Webhook URL token verification failed",
                payload={"raw_len": len(body)},
            ))
            await db.commit()
        raise HTTPException(403, "Bad webhook token")

    try:
        envelope: dict[str, Any] = json.loads(body.decode("utf-8"))
    except Exception:
        raise HTTPException(400, "Body is not valid JSON")

    nango_type = str(envelope.get("type") or "unknown")
    provider = envelope.get("provider")
    provider_config_key = envelope.get("providerConfigKey") or provider
    connection_id = envelope.get("connectionId")
    inner_payload = envelope.get("payload") or {}

    # Look up the Integration row that holds this connection_id, so we
    # know which Manor entity owns the event.
    entity_id: Optional[str] = None
    integration_id: Optional[str] = None
    if connection_id:
        async with async_session() as db:
            integ = (await db.execute(
                select(Integration).where(
                    Integration.config["nango"]["connection_id"].astext == str(connection_id),
                )
            )).scalars().first()
            if integ:
                entity_id = integ.entity_id
                integration_id = integ.id

    # Always log the event first so admins see it even if dispatch fails.
    async with async_session() as db:
        evt = NangoWebhookEvent(
            nango_type=nango_type,
            provider=str(provider) if provider else None,
            provider_config_key=str(provider_config_key) if provider_config_key else None,
            connection_id=str(connection_id) if connection_id else None,
            entity_id=entity_id,
            integration_id=integration_id,
            processing_status="received",
            payload=envelope,
        )
        db.add(evt)
        await db.flush()
        evt_id = evt.id
        await db.commit()

    # ── Auth events: connection lifecycle. Just record; no dispatch. ──
    if nango_type in ("auth", "auth_connection"):
        if integration_id and isinstance(envelope.get("success"), bool):
            try:
                await _apply_auth_outcome(integration_id, success=envelope["success"], envelope=envelope)
            except Exception:
                # The event is still recorded; a failed incident write must not 500 the webhook.
                logger.warning("Nango auth event %s: incident update failed", evt_id, exc_info=True)
        await _mark_status(evt_id, "dispatched", f"Auth event ({nango_type}) recorded")
        return {"ok": True, "type": nango_type, "event_id": evt_id}

    # ── Forward / sync / other: try to route through the channel ──
    # pipeline if this provider has a registered adapter. Otherwise
    # log as unhandled — admin can see it in the events table and add
    # a handler later.
    if not entity_id:
        await _mark_status(
            evt_id, "unhandled",
            f"No Integration row matched connection_id={connection_id}",
        )
        return {"ok": True, "type": nango_type, "matched": False, "event_id": evt_id}

    handled = await _try_dispatch_to_channel(
        provider=str(provider or provider_config_key or ""),
        entity_id=entity_id,
        inner_payload=inner_payload,
        envelope=envelope,
    )
    if handled.get("retryable_enqueue"):
        try:
            await _mark_status(evt_id, "unhandled", "temporary_enqueue_failure")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not record Nango enqueue failure (%s)", type(exc).__name__)
        raise HTTPException(503, "Webhook dispatch temporarily unavailable")
    if handled.get("ok"):
        await _mark_status(
            evt_id, "dispatched",
            f"Routed to {handled['channel_type']} adapter "
            f"(channel_config_id={handled.get('channel_config_id')})",
        )
    else:
        await _mark_status(
            evt_id, "unhandled",
            handled.get("reason") or f"No dispatcher for provider={provider}",
        )

    return {
        "ok": True,
        "type": nango_type,
        "event_id": evt_id,
        "dispatched": bool(handled.get("ok")),
        "detail": handled.get("reason") or "ok",
    }


async def _mark_status(event_id: str, status: str, detail: str) -> None:
    async with async_session() as db:
        evt = (await db.execute(
            select(NangoWebhookEvent).where(NangoWebhookEvent.id == event_id)
        )).scalar_one_or_none()
        if evt:
            evt.processing_status = status
            evt.processing_detail = detail
            await db.commit()


async def _apply_auth_outcome(integration_id: str, *, success: bool, envelope: dict[str, Any]) -> None:
    """Nango reports a connection's auth outcome: a failed refresh opens its incident, success closes it.

    A failed "creation"/"override" is a reconnect attempt that left the old
    credentials as they were, so it opens nothing.
    """
    from datetime import datetime, timezone

    from packages.core.services.account_incidents import close_incident, open_incident

    if not success and envelope.get("operation") not in (None, "refresh"):
        return

    async with async_session() as db:
        row = (await db.execute(
            select(Integration).where(Integration.id == integration_id).with_for_update()
        )).scalar_one_or_none()
        if row is None:
            return
        config = dict(row.config or {})
        if success:
            row.config = close_incident(config)
        else:
            error = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
            reason = str(error.get("type") or envelope.get("operation") or "auth_failed")
            row.config = open_incident(config, reason=reason, now=datetime.now(timezone.utc))
        await db.commit()


async def _publish_nango_receipt(receipt_id: str, external_id: str, dispatch: dict) -> bool:
    """Publish a committed receipt through the shared, fenced claim."""
    try:
        claim = await claim_inbound_dispatch(
            config_id=dispatch["channel_config_id"],
            channel_type=dispatch["channel_type"],
            external_id=external_id,
            expected_receipt_id=receipt_id,
            session_factory=async_session,
        )
        if claim.outcome in (
            InboundDispatchClaimOutcome.ALREADY_PUBLISHED,
            InboundDispatchClaimOutcome.PROCESSED,
            InboundDispatchClaimOutcome.FAILED,
        ):
            return True
        if not claim.acquired or not claim.claim_id:
            return False

        try:
            dispatch_inbound_task.delay(
                **dispatch, inbound_message_log_id=receipt_id, dispatch_claim_id=claim.claim_id,
            )
        except Exception:  # noqa: BLE001
            # Release only an unpublished claim whose worker has not started.
            # Any copy of the old task then fails the worker's claim fence.
            await release_inbound_dispatch_claim(
                message_log_id=receipt_id,
                claim_id=claim.claim_id,
                session_factory=async_session,
            )
            raise
        return await mark_inbound_dispatch_published(
            message_log_id=receipt_id,
            claim_id=claim.claim_id,
            session_factory=async_session,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not confirm Nango inbound publish (%s)", type(exc).__name__)
        return False


# Map Nango provider keys → Manor channel adapter type. Add rows here
# as you wire up new providers; everything not in this map gets logged
# as "unhandled" so it's still visible.
_PROVIDER_TO_CHANNEL: dict[str, str] = {
    "slack": "slack",
    "discord": "discord",
    # Add: "github": "github_webhook" once a github inbound adapter exists.
}


async def _try_dispatch_to_channel(
    *,
    provider: str,
    entity_id: str,
    inner_payload: dict,
    envelope: dict,
) -> dict:
    """Forward the inner provider event through the existing channel
    inbound pipeline. Returns ``{"ok": True, "channel_type", "channel_config_id"}``
    on success, ``{"ok": False, "reason": ...}`` otherwise."""
    channel_type = _PROVIDER_TO_CHANNEL.get(provider.lower())
    if not channel_type:
        return {"ok": False, "reason": f"No channel adapter for provider={provider!r}"}

    # Import from the package facade so the adapter registry stays aligned
    # with the rest of the channel gateway.
    from packages.core.services.channels import get_adapter
    adapter = get_adapter(channel_type)
    if adapter is None:
        return {"ok": False, "reason": f"Channel adapter {channel_type!r} not registered"}

    # Find the matching ChannelConfig for this entity + provider. A Nango
    # connection id is a security/routing key: when present, it must match
    # exactly and may never fall back to whichever row happens to sort first.
    target_cc: Optional[ChannelConfig] = None
    async with async_session() as db:
        rows = (await db.execute(
            select(ChannelConfig).where(
                ChannelConfig.entity_id == entity_id,
                ChannelConfig.channel_type == channel_type,
                ChannelConfig.status == "active",
            )
        )).scalars().all()
        raw_connection_id = envelope.get("connectionId")
        connection_id = str(raw_connection_id).strip() if raw_connection_id is not None else ""

        # ChannelConfig rows mirrored from an Integration store the
        # Integration id as ``config.connection_id``. Resolve that source
        # back to its Nango connection so webhook routing remains exact after
        # the OAuth/channel bridge is materialized.
        source_ids = {
            str(cc.credential_source_id)
            for cc in rows
            if cc.credential_source_kind == "integration" and cc.credential_source_id
        }
        source_connections: dict[str, str] = {}
        if source_ids:
            integrations = (await db.execute(
                select(Integration).where(Integration.id.in_(source_ids))
            )).scalars().all()
            for integration in integrations:
                cfg = integration.config if isinstance(integration.config, dict) else {}
                nango_meta = cfg.get("nango") if isinstance(cfg.get("nango"), dict) else {}
                nango_connection_id = nango_meta.get("connection_id")
                if nango_connection_id:
                    source_connections[integration.id] = str(nango_connection_id)

        if connection_id:
            for cc in rows:
                cfg = (cc.config or {}) if isinstance(cc.config, dict) else {}
                nango_meta = cfg.get("nango") if isinstance(cfg.get("nango"), dict) else {}
                candidate_ids = {
                    str(value).strip()
                    for value in (
                        nango_meta.get("connection_id"),
                        cfg.get("nango_connection_id"),
                        cfg.get("connection_id"),
                        source_connections.get(str(cc.credential_source_id)),
                    )
                    if value
                }
                if connection_id in candidate_ids:
                    target_cc = cc
                    break
        elif len(rows) == 1:
            # A legacy sender may omit the envelope id. A unique active row
            # is still deterministic; multiple rows are intentionally
            # rejected below rather than routed across accounts.
            target_cc = rows[0]

    if target_cc is None:
        if connection_id and rows:
            return {
                "ok": False,
                "reason": (
                    f"No ChannelConfig for {channel_type} on entity {entity_id} "
                    f"matched connection_id={connection_id}"
                ),
            }
        if len(rows) > 1:
            return {
                "ok": False,
                "reason": (
                    f"Multiple ChannelConfigs for {channel_type} on entity {entity_id}; "
                    "connectionId is required"
                ),
            }
        return {"ok": False, "reason": f"No ChannelConfig for {channel_type} on entity {entity_id}"}

    # Build the body the adapter expects — the inner payload re-encoded
    # as the raw provider webhook bytes.
    body_bytes = json.dumps(inner_payload).encode("utf-8")
    headers: dict[str, str] = {}
    query: dict[str, str] = {}

    try:
        parsed = await adapter.parse_inbound(
            target_cc, headers=headers, query=query, body=body_bytes,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Adapter %s parse_inbound crashed", channel_type)
        return {"ok": False, "reason": f"adapter.parse_inbound crashed: {exc}"}

    if not parsed:
        return {"ok": False, "reason": f"{channel_type} adapter rejected payload"}

    config_id = target_cc.id
    external_id = parsed.external_message_id
    durable_id = (
        uses_durable_inbound_receipt(channel_type)
        and isinstance(external_id, str)
        and bool(external_id.strip())
    )
    dispatch = {
        "entity_id": target_cc.entity_id,
        "channel_config_id": config_id,
        "channel_type": channel_type,
        "sender_id": parsed.source_id,
        "sender_name": parsed.sender_name,
        "chat_id": parsed.reply_to,
        "content": parsed.content,
    }
    outcome = {"ok": True, "channel_type": channel_type, "channel_config_id": config_id}
    durable_receipt_id = None
    try:
        async with async_session() as db:
            inbound_log = await handle_inbound_message(
                db,
                entity_id=dispatch["entity_id"],
                channel_config_id=config_id,
                payload={
                    "from": parsed.source_id,
                    "to": parsed.reply_to,
                    "content": parsed.content,
                    "message_id": external_id,
                    "channel_type": channel_type,
                    "metadata": {
                        "message_type": parsed.message_type,
                        "sender_name": parsed.sender_name,
                        "via": "nango",
                    },
                },
            )
            if (
                durable_id
                and inbound_log is not None
                and inbound_log.channel_type == channel_type
                and inbound_log.external_id == external_id
            ):
                # Commit before sending so an ambiguously accepted publish
                # always refers to a real row, even if the provider retries.
                inbound_log.attachments = write_dispatch_metadata(
                    inbound_log.attachments,
                    source=WEBHOOK_ROUTER_SOURCE,
                    nango_webhook=True,
                )
                durable_receipt_id = inbound_log.id
            else:
                try:
                    dispatch_inbound_task.delay(
                        **dispatch,
                        inbound_message_log_id=inbound_log.id if inbound_log is not None else None,
                    )
                except Exception:  # noqa: BLE001
                    await db.rollback()
                    logger.exception("nango webhook: failed to enqueue inbound %s", channel_type)
                    return {"ok": False, "reason": "failed to enqueue inbound dispatch"}
            await db.commit()
    except IntegrityError:
        # Only receipts created by this path can be resumed here. Older or
        # native receipts might already have an implicitly claimed task.
        async with async_session() as db:
            duplicate = await db.scalar(
                select(MessageLog).where(
                    MessageLog.channel_config_id == config_id,
                    MessageLog.direction == "inbound",
                    MessageLog.channel_type == channel_type,
                    MessageLog.external_id == external_id,
                )
            )
            if duplicate is None:
                logger.exception("nango webhook: failed to log inbound %s", channel_type)
                return {"ok": False, "reason": "failed to persist inbound receipt"}
            metadata = read_dispatch_metadata(duplicate.attachments) or {}
            if (
                not durable_id
                or metadata.get("source") != WEBHOOK_ROUTER_SOURCE
                or metadata.get("nango_webhook") is not True
            ):
                return {**outcome, "duplicate": True}
            durable_receipt_id = duplicate.id
    except Exception:  # noqa: BLE001
        logger.exception("nango webhook: failed to log inbound %s", channel_type)
        return {"ok": False, "reason": "failed to persist inbound receipt"}

    if durable_receipt_id and not await _publish_nango_receipt(
        durable_receipt_id, external_id, dispatch,
    ):
        return {"ok": False, "retryable_enqueue": True}
    return outcome
