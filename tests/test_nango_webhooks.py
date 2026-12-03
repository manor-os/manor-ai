from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import select

from apps.api.routers import nango_webhooks
from packages.core.ai.mcp import nango
from packages.core.services import nango_bootstrap


class _FakeAdapter:
    def __init__(self, external_message_id: str | None = "evt-1") -> None:
        self.calls: list[str] = []
        self.external_message_id = external_message_id

    async def parse_inbound(self, cc, *, headers, query, body):
        self.calls.append(cc.id)
        return SimpleNamespace(
            source_id="U123",
            reply_to="D123",
            content="hello",
            external_message_id=self.external_message_id,
            message_type="text",
            sender_name="Tester",
        )


class _SessionContext:
    def __init__(self, db_session) -> None:
        self.db_session = db_session

    async def __aenter__(self):
        return self.db_session

    async def __aexit__(self, exc_type, _exc, _traceback):
        if exc_type is not None:
            await self.db_session.rollback()
        return False


@pytest.mark.asyncio
async def test_nango_proxy_rejects_unknown_connection_before_upstream_request(
    monkeypatch,
) -> None:
    nango.set_call_context({
        "entity_id": "entity-a",
        "user_id": "user-b",
        "nango_allowed_connection_ids": [
            "entity-a--user-a--gmail--allowed",
        ],
    })

    class _UnexpectedClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("unauthorized connection reached Nango")

    monkeypatch.setattr(nango.httpx, "AsyncClient", _UnexpectedClient)
    try:
        with pytest.raises(PermissionError, match="connection_not_authorized"):
            await nango._proxy(
                {
                    "provider_config_key": "gmail",
                    "connection_id": "entity-a--user-a--gmail--unknown",
                    "method": "GET",
                    "endpoint": "/v1/users/me",
                },
                "secret",
            )
    finally:
        nango.clear_call_context()


@pytest.mark.asyncio
async def test_nango_connection_list_filters_cross_user_connections(monkeypatch) -> None:
    nango.set_call_context({
        "entity_id": "entity-a",
        "user_id": "user-b",
        "nango_allowed_connection_ids": [
            "entity-a--user-a--gmail--allowed",
        ],
    })

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def get(self, url, **kwargs):
            request = __import__("httpx").Request("GET", url)
            return __import__("httpx").Response(
                200,
                json={"connections": [
                    {
                        "connection_id": "entity-a--user-a--gmail--allowed",
                        "provider_config_key": "gmail",
                    },
                    {
                        "connection_id": "entity-a--user-a--gmail--hidden",
                        "provider_config_key": "gmail",
                    },
                    {
                        "connection_id": "entity-b--user-c--gmail--other",
                        "provider_config_key": "gmail",
                    },
                ]},
                request=request,
            )

    monkeypatch.setattr(nango.httpx, "AsyncClient", _Client)
    try:
        result = await nango._list_connections({}, "secret")
    finally:
        nango.clear_call_context()

    assert result["count"] == 1
    assert result["connections"][0]["connection_id"] == (
        "entity-a--user-a--gmail--allowed"
    )


def _patch_nango_dispatch_dependencies(
    monkeypatch, db_session, adapter, dispatch_calls: list[dict] | None = None,
):
    import packages.core.database as db_module
    from packages.core.services import channels

    monkeypatch.setattr(
        nango_webhooks,
        "async_session",
        lambda: _SessionContext(db_session),
    )
    monkeypatch.setattr(channels, "get_adapter", lambda _channel_type: adapter)
    monkeypatch.setattr(
        nango_webhooks.dispatch_inbound_task,
        "delay",
        lambda **kwargs: dispatch_calls.append(kwargs)
        if dispatch_calls is not None
        else None,
    )
    # Keep the module-level database override explicit in case this test is
    # run without the client fixture having imported the API app first.
    monkeypatch.setattr(db_module, "async_session", lambda: _SessionContext(db_session))

@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_receipt", [False, True], ids=["new", "legacy"])
async def test_nango_dispatch_passes_durable_receipt_to_worker(
    db_session, monkeypatch, legacy_receipt,
):
    from packages.core.models.base import generate_ulid
    from packages.core.models.channel import ChannelConfig, MessageLog
    from packages.core.services.channel_inbound_receipts import read_dispatch_metadata

    entity_id = "entity-nango-receipt-old" if legacy_receipt else "entity-nango-receipt"
    connection_id = "conn-receipt-old" if legacy_receipt else "conn-receipt"
    config = ChannelConfig(
        id=generate_ulid(),
        entity_id=entity_id,
        owner_user_id="user-a",
        channel_type="slack",
        provider="slack",
        config={"nango": {"connection_id": connection_id}},
        credentials={},
        status="active",
    )
    config_id = config.id
    db_session.add(config)
    if legacy_receipt:
        db_session.add(MessageLog(
            entity_id=entity_id,
            channel_config_id=config_id,
            direction="inbound",
            channel_type="slack",
            external_id="evt-1",
            status="received",
        ))
    await db_session.commit()

    adapter = _FakeAdapter()
    calls: list[dict] = []
    _patch_nango_dispatch_dependencies(monkeypatch, db_session, adapter, calls)

    result = await nango_webhooks._try_dispatch_to_channel(
        provider="slack",
        entity_id=entity_id,
        inner_payload={"event": "message"},
        envelope={"connectionId": connection_id},
    )

    assert result["ok"] is True
    receipt = await db_session.scalar(
        select(MessageLog).where(MessageLog.channel_config_id == config_id)
    )
    if legacy_receipt:
        assert result["duplicate"] is True
        assert calls == []
        assert receipt.status == "received"
        assert read_dispatch_metadata(receipt.attachments) is None
    else:
        publish, = calls
        assert publish["inbound_message_log_id"] == receipt.id
        metadata = read_dispatch_metadata(receipt.attachments)
        assert publish["dispatch_claim_id"] == metadata["claim_id"]
        assert metadata["published_at"]


@pytest.mark.asyncio
async def test_nango_dispatch_rolls_back_receipt_when_queue_is_unavailable(
    db_session, monkeypatch,
):
    import packages.core.database as db_module
    from packages.core.models.base import generate_ulid
    from packages.core.models.channel import ChannelConfig, MessageLog
    from packages.core.services import channels

    entity_id = "entity-nango-queue-failure"
    config = ChannelConfig(
        id=generate_ulid(),
        entity_id=entity_id,
        owner_user_id="user-a",
        channel_type="slack",
        provider="slack",
        config={"nango": {"connection_id": "conn-queue-failure"}},
        credentials={},
        status="active",
    )
    db_session.add(config)
    await db_session.commit()
    config_id = config.id

    adapter = _FakeAdapter(external_message_id=None)
    monkeypatch.setattr(
        nango_webhooks,
        "async_session",
        lambda: _SessionContext(db_session),
    )
    monkeypatch.setattr(channels, "get_adapter", lambda _channel_type: adapter)
    monkeypatch.setattr(
        db_module, "async_session", lambda: _SessionContext(db_session),
    )

    def fail_queue(**_kwargs):
        raise RuntimeError("broker unavailable")

    monkeypatch.setattr(nango_webhooks.dispatch_inbound_task, "delay", fail_queue)

    result = await nango_webhooks._try_dispatch_to_channel(
        provider="slack",
        entity_id=entity_id,
        inner_payload={"event": "message"},
        envelope={"connectionId": "conn-queue-failure"},
    )

    assert result["ok"] is False
    assert "queue" in result["reason"]
    rows = (await db_session.execute(
        select(MessageLog).where(MessageLog.channel_config_id == config_id)
    )).scalars().all()
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["publish_timeout", "confirmation_lost"])
async def test_nango_webhook_retries_the_same_committed_receipt(db_session, monkeypatch, fault):
    from packages.core.models.base import generate_ulid
    from packages.core.models.channel import ChannelConfig, MessageLog
    from packages.core.models.document import Integration
    from packages.core.models.nango_webhook_event import NangoWebhookEvent
    from packages.core.services.channel_inbound_receipts import read_dispatch_metadata

    entity_id = "nango-http-retry"
    connection_id = f"nango-http-retry-{fault}"
    config_id = generate_ulid()
    metadata = {"nango": {"connection_id": connection_id}}
    db_session.add_all([
        Integration(entity_id=entity_id, provider="slack", config=metadata),
        ChannelConfig(
            id=config_id,
            entity_id=entity_id,
            channel_type="slack",
            provider="slack",
            config=metadata,
            status="active",
        ),
    ])
    await db_session.commit()
    monkeypatch.setenv("NANGO_CONNECT_HMAC_KEY", "c" * 64)
    calls: list[dict] = []
    _patch_nango_dispatch_dependencies(monkeypatch, db_session, _FakeAdapter())
    original_mark_published = nango_webhooks.mark_inbound_dispatch_published

    def publish(**kwargs):
        calls.append(kwargs)
        if fault == "publish_timeout" and len(calls) == 1:
            raise RedisTimeoutError("synthetic timeout after possible acceptance")

    async def lose_confirmation(**kwargs):
        assert await original_mark_published(**kwargs)
        raise RuntimeError("synthetic error after confirmation commit")

    monkeypatch.setattr(nango_webhooks.dispatch_inbound_task, "delay", publish)
    if fault == "confirmation_lost":
        monkeypatch.setattr(nango_webhooks, "mark_inbound_dispatch_published", lose_confirmation)

    receipts = select(MessageLog).where(MessageLog.channel_config_id == config_id)
    audit_events = select(NangoWebhookEvent).where(
        NangoWebhookEvent.connection_id == connection_id,
    )
    app = FastAPI()
    app.include_router(nango_webhooks.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        request = {
            "params": {"nango_webhook_token": nango_bootstrap._derive_webhook_token()},
            "json": {
                "type": "forward",
                "provider": "slack",
                "connectionId": connection_id,
                "payload": {"event": "message"},
            },
        }
        failed = await client.post("/api/v1/nango/webhook", **request)
        assert failed.status_code == 503
        assert failed.json() == {"detail": "Webhook dispatch temporarily unavailable"}
        first_audit = (await db_session.scalars(audit_events)).one()
        assert first_audit.processing_status == "unhandled"
        assert first_audit.processing_detail == "temporary_enqueue_failure"
        receipt = (await db_session.scalars(receipts)).one()
        first_publish, = calls
        assert first_publish["inbound_message_log_id"] == receipt.id
        first_claim_id = first_publish["dispatch_claim_id"]
        assert first_claim_id
        receipt_id = receipt.id
        if fault == "publish_timeout":
            assert receipt.status == "received"
            assert not read_dispatch_metadata(receipt.attachments).get("claim_id")
        else:
            assert receipt.status == "queued"
            assert read_dispatch_metadata(receipt.attachments)["published_at"]

        replay = await client.post("/api/v1/nango/webhook", **request)
        duplicate = await client.post("/api/v1/nango/webhook", **request)
        assert replay.status_code == duplicate.status_code == 200
        assert replay.json()["dispatched"] and duplicate.json()["dispatched"]
    assert len(calls) == (2 if fault == "publish_timeout" else 1)
    if fault == "publish_timeout":
        assert calls[1]["inbound_message_log_id"] == receipt_id
        assert calls[1]["dispatch_claim_id"] != first_claim_id
    final_receipt = (await db_session.scalars(receipts)).one()
    assert final_receipt.id == receipt_id
    assert read_dispatch_metadata(final_receipt.attachments)["published_at"]


def test_nango_036_bare_post_accepts_derived_query_token_without_header(monkeypatch) -> None:
    monkeypatch.setenv("NANGO_CONNECT_HMAC_KEY", "a" * 64)
    monkeypatch.setenv("NANGO_SECRET_KEY", "fresh-nango-secret")

    assert nango_webhooks._verify_webhook_token(
        nango_bootstrap._derive_webhook_token()
    ) is True


def test_nango_webhook_token_rejects_missing_or_wrong_value_and_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("NANGO_CONNECT_HMAC_KEY", "a" * 64)
    assert nango_webhooks._verify_webhook_token(None) is False
    assert nango_webhooks._verify_webhook_token("wrong") is False

    monkeypatch.delenv("NANGO_CONNECT_HMAC_KEY", raising=False)
    monkeypatch.delenv("NANGO_SECRET_KEY", raising=False)

    assert nango_webhooks._verify_webhook_token("anything") is False


def test_nango_webhook_token_rejects_non_ascii_value(monkeypatch) -> None:
    monkeypatch.setenv("NANGO_CONNECT_HMAC_KEY", "a" * 64)

    assert nango_webhooks._verify_webhook_token("invalid-\N{SNOWMAN}") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "expected_status"),
    [
        pytest.param(("valid",), 200, id="single"),
        pytest.param(("wrong", "valid"), 403, id="wrong-first"),
        pytest.param(("valid", "wrong"), 403, id="wrong-last"),
        pytest.param(("valid", "valid"), 403, id="identical"),
    ],
)
async def test_nango_webhook_rejects_duplicate_authentication_query(
    db_session, monkeypatch, values, expected_status,
):
    from packages.core.models.nango_webhook_event import NangoWebhookEvent

    monkeypatch.setenv("NANGO_CONNECT_HMAC_KEY", "d" * 64)
    monkeypatch.setattr(nango_webhooks, "async_session", lambda: _SessionContext(db_session))
    token = nango_bootstrap._derive_webhook_token()
    assert token
    before = set((await db_session.scalars(select(NangoWebhookEvent.id))).all())
    app = FastAPI()
    app.include_router(nango_webhooks.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/nango/webhook",
            params=[("nango_webhook_token", token if item == "valid" else "wrong-fixture") for item in values],
            json={"type": "auth"},
        )
    assert response.status_code == expected_status
    rows = (await db_session.scalars(
        select(NangoWebhookEvent).where(NangoWebhookEvent.id.not_in(before)),
    )).all()
    event, = rows
    if expected_status == 403:
        assert response.json() == {"detail": "Bad webhook token"}
        assert event.processing_status == "rejected"
        assert set(event.payload) == {"raw_len"}
    else:
        assert response.json()["event_id"] == event.id
        assert event.processing_status == "dispatched"


@pytest.mark.asyncio
async def test_nango_mapped_provider_resolves_registered_channel_adapter(
    db_session,
    monkeypatch,
) -> None:
    from packages.core.models.base import generate_ulid
    from packages.core.models.channel import ChannelConfig

    entity_id = "entity-nango-adapter"
    connection_id = "entity-nango-adapter--user-a--slack"
    config = ChannelConfig(
        id=generate_ulid(),
        entity_id=entity_id,
        owner_user_id="user-a",
        channel_type="slack",
        provider="slack",
        config={"nango": {"connection_id": connection_id}},
        credentials={},
        status="active",
    )
    db_session.add(config)
    await db_session.commit()

    adapter = _FakeAdapter()
    _patch_nango_dispatch_dependencies(monkeypatch, db_session, adapter)

    result = await nango_webhooks._try_dispatch_to_channel(
        provider="slack",
        entity_id=entity_id,
        inner_payload={"event": "message"},
        envelope={"connectionId": connection_id},
    )

    assert result["ok"] is True
    assert result["channel_config_id"] == config.id
    assert adapter.calls == [config.id]


@pytest.mark.asyncio
async def test_nango_dispatch_selects_exact_connection_without_cross_account_fallback(
    db_session,
    monkeypatch,
) -> None:
    from packages.core.models.base import generate_ulid
    from packages.core.models.channel import ChannelConfig

    entity_id = "entity-nango-routing"
    first = ChannelConfig(
        id=generate_ulid(),
        entity_id=entity_id,
        owner_user_id="user-a",
        channel_type="slack",
        provider="slack",
        config={"connection_id": "conn-first"},
        credentials={},
        status="active",
    )
    second = ChannelConfig(
        id=generate_ulid(),
        entity_id=entity_id,
        owner_user_id="user-b",
        channel_type="slack",
        provider="slack",
        config={"nango": {"connection_id": "conn-second"}},
        credentials={},
        status="active",
    )
    db_session.add_all([first, second])
    await db_session.commit()

    adapter = _FakeAdapter()
    _patch_nango_dispatch_dependencies(monkeypatch, db_session, adapter)

    matching = await nango_webhooks._try_dispatch_to_channel(
        provider="slack",
        entity_id=entity_id,
        inner_payload={"event": "message"},
        envelope={"connectionId": "conn-second"},
    )

    assert matching["ok"] is True
    assert matching["channel_config_id"] == second.id

    unmatched = await nango_webhooks._try_dispatch_to_channel(
        provider="slack",
        entity_id=entity_id,
        inner_payload={"event": "message"},
        envelope={"connectionId": "conn-missing"},
    )

    assert unmatched["ok"] is False
    assert "connection" in unmatched["reason"]
    assert adapter.calls == [second.id]


@pytest.mark.asyncio
async def test_nango_auth_events_open_and_close_the_connection_incident(client, db_session, monkeypatch):
    import packages.core.database as db_module
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import Integration
    from packages.core.services.account_incidents import INCIDENT_KEY

    monkeypatch.setenv("NANGO_CONNECT_HMAC_KEY", "a" * 64)
    monkeypatch.setattr(nango_webhooks, "async_session", db_module.async_session)
    integration = Integration(
        id=generate_ulid(),
        entity_id="entity-nango-incident",
        provider="slack",
        config={"nango": {"connection_id": "conn-incident"}},
        credentials={},
    )
    db_session.add(integration)
    await db_session.commit()
    token = nango_bootstrap._derive_webhook_token()

    async def post(**fields):
        response = await client.post(
            f"/api/v1/nango/webhook?nango_webhook_token={token}",
            json={"type": "auth", "connectionId": "conn-incident", "provider": "slack", **fields},
        )
        assert response.status_code == 200
        await db_session.refresh(integration)

    await post(success=False, operation="refresh", error={"type": "refresh_token_external_error"})
    incident = integration.config[INCIDENT_KEY]
    assert incident["reason"] == "refresh_token_external_error"
    assert integration.config["nango"] == {"connection_id": "conn-incident"}

    await post(success=True, operation="refresh")
    assert INCIDENT_KEY not in integration.config

    # A failed reconnect attempt leaves the old credentials as they were.
    for operation in ("override", "creation"):
        await post(success=False, operation=operation, error={"type": "oauth_error"})
        assert INCIDENT_KEY not in integration.config

    # The incident write never turns a received webhook into a 500.
    async def broken(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(nango_webhooks, "_apply_auth_outcome", broken)
    await post(success=False, operation="refresh")
