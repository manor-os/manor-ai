"""E2E tests: webhook endpoint CRUD, delivery, HMAC signatures."""

import hashlib
import hmac
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.oss_regression


async def _auth(client: AsyncClient, username: str = "hookuser") -> dict:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@test.com",
            "password": "pass123",
            "entity_name": "Hook Corp",
        },
    )
    data = resp.json()
    return {"Authorization": f"Bearer {data['access_token']}"}


@pytest.mark.asyncio
async def test_create_webhook_endpoint(client: AsyncClient):
    """Create an endpoint and verify a secret is auto-generated."""
    headers = await _auth(client)

    resp = await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={
            "url": "https://example.com/webhook",
            "events": ["task.created", "document.uploaded"],
            "description": "Test endpoint",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["url"] == "https://example.com/webhook"
    assert data["events"] == ["task.created", "document.uploaded"]
    assert data["enabled"] is True
    assert data["description"] == "Test endpoint"
    # Secret should be auto-generated (64 hex chars = 32 bytes)
    assert data["secret"] is not None
    assert len(data["secret"]) == 64
    assert data["consecutive_failures"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "example.com/webhook",
        "ftp://example.com/webhook",
        "https:///missing-host",
        "http://",
        "   ",
    ],
)
async def test_create_rejects_non_http_webhook_urls(client: AsyncClient, url: str):
    """Reject malformed/non-HTTP endpoint URLs before persisting an endpoint."""
    headers = await _auth(client, f"hookuser_invalid_{abs(hash(url))}")

    resp = await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={"url": url},
    )

    assert 400 <= resp.status_code < 500


@pytest.mark.asyncio
async def test_update_rejects_invalid_url_without_changing_endpoint(client: AsyncClient):
    headers = await _auth(client, "hookuser_invalid_update")

    create_resp = await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={"url": "https://example.com/original"},
    )
    endpoint_id = create_resp.json()["id"]

    update_resp = await client.put(
        f"/api/v1/webhooks/{endpoint_id}",
        headers=headers,
        json={"url": "not-a-url"},
    )
    assert 400 <= update_resp.status_code < 500

    get_resp = await client.get(f"/api/v1/webhooks/{endpoint_id}", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["url"] == "https://example.com/original"


@pytest.mark.asyncio
async def test_webhook_secret_is_only_returned_on_create(client: AsyncClient):
    headers = await _auth(client, "hookuser_secret_visibility")

    create_resp = await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={"url": "https://example.com/secret"},
    )
    assert create_resp.status_code == 201
    endpoint_id = create_resp.json()["id"]
    assert create_resp.json().get("secret")

    list_resp = await client.get("/api/v1/webhooks", headers=headers)
    get_resp = await client.get(f"/api/v1/webhooks/{endpoint_id}", headers=headers)
    update_resp = await client.put(
        f"/api/v1/webhooks/{endpoint_id}",
        headers=headers,
        json={"description": "updated"},
    )

    for resp in (list_resp, get_resp, update_resp):
        assert resp.status_code == 200
        payload = resp.json()
        entries = payload if isinstance(payload, list) else [payload]
        assert all("secret" not in entry for entry in entries)


@pytest.mark.asyncio
async def test_list_endpoints(client: AsyncClient):
    """Create two endpoints and list them."""
    headers = await _auth(client, "hookuser_list")

    # Create two endpoints
    await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={
            "url": "https://example.com/hook1",
            "events": ["task.created"],
        },
    )
    await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={
            "url": "https://example.com/hook2",
            "events": [],
        },
    )

    resp = await client.get("/api/v1/webhooks", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    urls = {ep["url"] for ep in data}
    assert "https://example.com/hook1" in urls
    assert "https://example.com/hook2" in urls


@pytest.mark.asyncio
async def test_update_endpoint(client: AsyncClient):
    """Create an endpoint, update its URL and events."""
    headers = await _auth(client, "hookuser_update")

    resp = await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={
            "url": "https://example.com/old",
            "events": ["task.created"],
        },
    )
    eid = resp.json()["id"]

    update_resp = await client.put(
        f"/api/v1/webhooks/{eid}",
        headers=headers,
        json={
            "url": "https://example.com/new",
            "events": ["task.created", "task.completed"],
            "enabled": False,
        },
    )
    assert update_resp.status_code == 200
    data = update_resp.json()
    assert data["url"] == "https://example.com/new"
    assert data["events"] == ["task.created", "task.completed"]
    assert data["enabled"] is False


@pytest.mark.asyncio
async def test_delete_endpoint(client: AsyncClient):
    """Create an endpoint, delete it, verify 404 on re-fetch."""
    headers = await _auth(client, "hookuser_delete")

    resp = await client.post(
        "/api/v1/webhooks",
        headers=headers,
        json={
            "url": "https://example.com/todelete",
            "events": [],
        },
    )
    eid = resp.json()["id"]

    # Delete
    del_resp = await client.delete(f"/api/v1/webhooks/{eid}", headers=headers)
    assert del_resp.status_code == 204

    # Should be gone
    get_resp = await client.get(f"/api/v1/webhooks/{eid}", headers=headers)
    assert get_resp.status_code == 404

    # Double delete returns 404
    del_resp2 = await client.delete(f"/api/v1/webhooks/{eid}", headers=headers)
    assert del_resp2.status_code == 404


@pytest.mark.asyncio
async def test_webhook_signature(client: AsyncClient):
    """Verify HMAC-SHA256 signature computation matches expected output."""
    from packages.core.services.webhook_service import _sign_payload

    secret = "my-test-secret"
    payload = json.dumps({"event": "task.created", "data": {"id": "123"}}).encode()

    signature = _sign_payload(payload, secret)

    # Compute expected signature independently
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

    assert signature == expected
    # Sanity: it should be a 64-char hex string
    assert len(signature) == 64
    assert all(c in "0123456789abcdef" for c in signature)


@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "http://example.com/hook", "https://127.0.0.1/hook",
    "https://169.254.169.254/latest/meta-data", "https://[::1]/hook",
    "https://service.internal/hook", "https://user:password@example.com/hook",
])
def test_webhook_rejects_non_public_or_credentialed_endpoint(url):
    from packages.core.services import webhook_service

    with pytest.raises(ValueError, match="public HTTPS"):
        webhook_service._validate_webhook_url(url)


@pytest.fixture
def webhook_http(monkeypatch):
    """Replace the network boundary, not URL/DNS policy or delivery bookkeeping."""
    from packages.core.services import dashboard_http, webhook_service

    calls, options, targets = [], [], []
    state = SimpleNamespace(status=200, body=b"accepted", headers={}, error=None, chunks=0)

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for offset in range(0, len(state.body), 256):
                state.chunks += 1
                yield state.body[offset:offset + 256]

    async def respond(request):
        calls.append(request)
        if state.error:
            raise state.error
        return httpx.Response(state.status, headers=state.headers, stream=Body())

    def transport(target):
        targets.append(target)
        return httpx.MockTransport(respond)

    original_client = httpx.AsyncClient

    def client(**kwargs):
        options.append(dict(kwargs))
        kwargs.setdefault("transport", httpx.MockTransport(respond))
        return original_client(**kwargs)

    def resolve(host, port, **kwargs):
        ip = "10.0.0.7" if host == "private.example.com" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(dashboard_http.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(webhook_service, "create_public_https_transport", transport, raising=False)
    monkeypatch.setattr(webhook_service.httpx, "AsyncClient", client)
    monkeypatch.setattr(webhook_service, "release_read_transaction", AsyncMock())
    endpoint = SimpleNamespace(
        id="synthetic-webhook", url="https://hooks.example.com/events", secret="synthetic-signing-key",
        headers={"X-Source": "synthetic"}, consecutive_failures=0, enabled=True,
    )
    db = SimpleNamespace(add=Mock(), flush=AsyncMock())
    monkeypatch.setattr(webhook_service, "get_endpoint", AsyncMock(return_value=endpoint))

    async def deliver(mode):
        if mode == "test":
            await webhook_service.test_endpoint(db, endpoint.id, "synthetic-entity")
        else:
            await webhook_service._deliver_to_endpoint(db, endpoint, "task.completed", {"ok": True})
        return db.add.call_args.args[0]

    return SimpleNamespace(
        state=state, calls=calls, options=options, targets=targets, endpoint=endpoint, deliver=deliver,
    )


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("mode,url", [
    ("test", "https://169.254.169.254/latest/meta-data"),
    ("event", "https://169.254.169.254/latest/meta-data"),
    ("test", "https://private.example.com/events"),
    ("event", "https://private.example.com/events"),
])
async def test_webhook_revalidates_stored_targets_before_delivery(webhook_http, mode, url):
    webhook_http.endpoint.url = url
    receipt = await webhook_http.deliver(mode)
    assert receipt.status == "failed"
    assert webhook_http.endpoint.consecutive_failures == 1
    assert webhook_http.calls == []


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["test", "event"])
async def test_webhook_public_delivery_is_pinned_signed_and_bounded(webhook_http, mode):
    webhook_http.state.body = b"a" * 100_000
    receipt = await webhook_http.deliver(mode)
    assert receipt.status == "success"
    assert receipt.response_body == "a" * 1000
    assert webhook_http.state.chunks <= 4
    assert len(webhook_http.calls) == 1
    request = webhook_http.calls[0]
    assert request.headers["X-Manor-Signature"] == hmac.new(
        b"synthetic-signing-key", request.content, hashlib.sha256,
    ).hexdigest()
    assert request.headers["X-Source"] == "synthetic"
    assert webhook_http.options[0]["trust_env"] is False
    assert webhook_http.options[0]["follow_redirects"] is False
    assert webhook_http.targets[0].addresses == ("93.184.216.34",)
    assert webhook_http.targets[0].hostname == "hooks.example.com"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["test", "event"])
async def test_webhook_redirect_is_not_followed(webhook_http, mode):
    webhook_http.state.status = 307
    webhook_http.state.headers = {"Location": "https://169.254.169.254/latest/meta-data"}
    receipt = await webhook_http.deliver(mode)
    assert receipt.status == "failed"
    assert receipt.status_code == 307
    assert receipt.error == "HTTP 307"
    assert len(webhook_http.calls) == 1


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{"Host": "localhost"}, {"x-manor-signature": "forged"}])
async def test_webhook_stored_headers_cannot_override_delivery_authority(webhook_http, headers):
    webhook_http.endpoint.headers = headers
    receipt = await webhook_http.deliver("event")
    assert receipt.status == "failed"
    assert webhook_http.calls == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_webhook_failure_does_not_store_transport_exception_secrets(webhook_http):
    webhook_http.state.error = httpx.ConnectError("https://hooks.example.com/?token=synthetic-secret")
    receipt = await webhook_http.deliver("test")
    assert receipt.status == "failed"
    assert "synthetic-secret" not in receipt.error


@pytest.mark.unit
def test_new_event_families_reach_only_endpoints_that_name_them_and_their_workspaces():
    # Catches: an old "every event" endpoint suddenly receiving run and approval events (R9),
    # or a Workspace-limited endpoint hearing another Workspace.
    from packages.core.services.webhook_event_catalog import endpoint_subscribes

    legacy_all = SimpleNamespace(events=[], workspace_ids=[])
    named = SimpleNamespace(events=["workflow_run.failed"], workspace_ids=["ws_a"])
    assert endpoint_subscribes(legacy_all, "task.created", "ws_a") is True
    assert endpoint_subscribes(legacy_all, "workflow_run.failed", "ws_a") is False
    assert endpoint_subscribes(named, "workflow_run.failed", "ws_a") is True
    assert endpoint_subscribes(named, "workflow_run.failed", "ws_b") is False
    assert endpoint_subscribes(named, "workflow_run.failed", None) is False
    assert endpoint_subscribes(named, "workflow_run.completed", "ws_a") is False


@pytest.mark.unit
def test_only_new_family_names_are_checked_against_the_catalog():
    # Catches: a name the web app offers missing from the catalog, or a legacy/custom name rejected.
    import re
    from pathlib import Path

    from packages.core.services.webhook_event_catalog import EVENT_CATALOG, unknown_event_names

    # The names the webhook editor offers, read from its source so a new one is caught here.
    source = (Path(__file__).resolve().parents[1] / "apps/web/src/pages/WebhookManager.tsx").read_text()
    block = re.search(r"const EVENTS = \[(.*?)\];", source, re.S)
    assert block, "WebhookManager.tsx no longer declares its EVENTS list"
    ui_names = re.findall(r'"([a-z_]+\.[a-z_]+)"', block.group(1))
    assert ui_names and set(ui_names) <= set(EVENT_CATALOG)
    assert unknown_event_names([*ui_names, "my.custom", "workflow_run.failed"]) == []
    assert unknown_event_names(["workflow_run.exploded", "approval.maybe", "delivery_rollout.paused"]) == [
        "workflow_run.exploded", "approval.maybe",
    ]


@pytest.mark.asyncio
async def test_an_endpoint_can_be_limited_to_workspaces_its_owner_reads(client: AsyncClient):
    # Catches: following another account's Workspace, an unknown new-family name being saved,
    # a legacy/custom name being refused, or /event-types swallowed by /{endpoint_id}.
    headers = await _auth(client, "hookws")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Hooks"})).json()["id"]
    ok = await client.post("/api/v1/webhooks", headers=headers, json={
        "url": "https://hooks.example.com/a", "events": ["workflow_run.failed"], "workspace_ids": [ws],
    })
    assert ok.status_code == 201 and ok.json()["workspace_ids"] == [ws]
    other = await client.post("/api/v1/webhooks", headers=headers, json={
        "url": "https://hooks.example.com/b", "workspace_ids": ["01JNOTMYWORKSPACE000000000"],
    })
    assert other.status_code == 422
    unknown = await client.post("/api/v1/webhooks", headers=headers, json={
        "url": "https://hooks.example.com/c", "events": ["workflow_run.exploded"],
    })
    assert unknown.status_code == 422
    legacy = await client.post("/api/v1/webhooks", headers=headers, json={
        "url": "https://hooks.example.com/d", "events": ["task.created", "my.custom"],
    })
    assert legacy.status_code == 201
    moved = await client.put(f"/api/v1/webhooks/{legacy.json()['id']}", headers=headers, json={
        "workspace_ids": ["01JNOTMYWORKSPACE000000000"],
    })
    assert moved.status_code == 422
    catalog = (await client.get("/api/v1/webhooks/event-types", headers=headers)).json()
    assert "workflow_run.paused" in {item["name"] for item in catalog}
