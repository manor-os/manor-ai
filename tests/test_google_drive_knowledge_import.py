"""Knowledge imports from Google Drive use the server-held Drive connection.

Covers the Picker token endpoint (owner only: a use-grant holder is refused
while server-side imports may use the shared connection; no connection;
server-side refresh; no refresh token or cache in the response) and the
Drive import gate (no browser token, Drive id validation, redirects only to
https Google API/content hosts with the token kept on googleapis.com, at most
three hops, and the same upload security checks as /documents/upload).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

import packages.core.database as db_module
from packages.core.config import get_settings
from packages.core.models.document import Document
from packages.core.models.user import OAuthAccount, UserMembership
from packages.core.services.integration_access import grant_connection_use
from packages.core.services.oauth_account_credentials import lease_oauth_account_tokens
from tests.test_document_permissions import _auth, _create_entity_user

PICKER_TOKEN_URL = "/api/v1/integrations/google-drive/picker-token"
DRIVE_FILE_ID = "1AbCdEfGhIjKlMnOpQrStUv"


@pytest.fixture
def fs_settings(tmp_path):
    settings = get_settings()
    old = (settings.MANOR_FS_ENABLED, settings.MANOR_FS_ROOT, settings.DEPLOYMENT_MODE)
    settings.MANOR_FS_ENABLED = True
    settings.MANOR_FS_ROOT = str(tmp_path)
    settings.DEPLOYMENT_MODE = "oss"
    try:
        yield settings
    finally:
        settings.MANOR_FS_ENABLED, settings.MANOR_FS_ROOT, settings.DEPLOYMENT_MODE = old


@pytest.fixture(autouse=True)
def _no_background_side_effects(monkeypatch):
    from packages.core.services import tool_cache_version
    from packages.core.tasks import ai_tasks

    async def no_op(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tool_cache_version, "bump_tool_cache_version", no_op)
    monkeypatch.setattr(ai_tasks.process_document_embeddings, "delay", lambda *_a, **_k: None)


async def _me(client: AsyncClient, headers: dict) -> dict:
    response = await client.get("/api/v1/auth/me", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _error_body(response: httpx.Response) -> dict:
    """The error envelope without its per-request id."""
    body = dict(response.json())
    body.pop("request_id", None)
    return body


async def _add_drive_account(
    user_id: str,
    *,
    access_token: str = "server-drive-token",
    refresh_token: str | None = "server-refresh-token",
    expires_in: timedelta = timedelta(hours=1),
) -> str:
    async with db_module.async_session() as db:
        account = OAuthAccount(
            user_id=user_id,
            provider="google_drive",
            provider_user_id=f"drive-{user_id}",
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=datetime.now(timezone.utc) + expires_in,
        )
        db.add(account)
        await db.commit()
        return account.id


class DriveStub:
    """Google Drive API stand-in behind the documents router's HTTP client."""

    def __init__(self, *, name="Plan.pdf", mime_type="application/pdf", content=b"%PDF-1.7\n1 0 obj\n"):
        self.name = name
        self.mime_type = mime_type
        self.content = content
        self.modified_time = "2026-11-01T10:00:00.000Z"
        self.requests: list[httpx.Request] = []
        self.media_response: httpx.Response | None = None
        # Responses for redirect targets, by URL without query.
        self.hops: dict[str, httpx.Response] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        hop = self.hops.get(str(request.url.copy_with(query=None)))
        if hop is not None:
            return hop
        if request.url.host != "www.googleapis.com":
            return httpx.Response(200, content=b"bytes from an unexpected host")
        if request.url.params.get("alt") == "media" or request.url.path.endswith("/export"):
            if self.media_response is not None:
                return self.media_response
            return httpx.Response(200, content=self.content)
        return httpx.Response(200, json={
            "id": DRIVE_FILE_ID,
            "name": self.name,
            "mimeType": self.mime_type,
            "size": str(len(self.content)),
            "modifiedTime": self.modified_time,
        })

    def install(self, monkeypatch):
        from apps.api.routers import documents

        monkeypatch.setattr(
            documents,
            "_google_drive_http_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.handler)),
        )
        return self


# ── Picker token ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_picker_token_without_a_drive_connection_asks_to_connect(client: AsyncClient):
    headers = await _auth(client, "drive_picker_none")

    response = await client.post(PICKER_TOKEN_URL, headers=headers)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "integrations.error.oauth_not_connected"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_picker_token_returns_the_owners_access_token_only(client: AsyncClient):
    headers = await _auth(client, "drive_picker_owner")
    me = await _me(client, headers)
    account_id = await _add_drive_account(me["id"])

    response = await client.post(PICKER_TOKEN_URL, headers=headers)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["access_token"] == "server-drive-token"
    assert body["connection_id"] == account_id
    assert "server-refresh-token" not in response.text
    assert "refresh_token" not in body


@pytest.mark.asyncio
async def test_picker_token_refreshes_an_expiring_token_server_side(client: AsyncClient, monkeypatch):
    from packages.core.tasks import oauth_refresh

    headers = await _auth(client, "drive_picker_refresh")
    me = await _me(client, headers)
    account_id = await _add_drive_account(me["id"], access_token="stale", expires_in=timedelta(seconds=30))
    refreshed_with: list[tuple[str, str]] = []

    async def fake_refresh(provider, refresh_token, db=None, **_kwargs):
        refreshed_with.append((provider, refresh_token))
        return {"access_token": "fresh-drive-token", "expires_in": 3600}

    monkeypatch.setattr(oauth_refresh, "refresh_token_via_provider", fake_refresh)

    response = await client.post(PICKER_TOKEN_URL, headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["access_token"] == "fresh-drive-token"
    assert refreshed_with == [("google_drive", "server-refresh-token")]
    async with db_module.async_session() as db:
        row = await db.get(OAuthAccount, account_id)
        tokens = lease_oauth_account_tokens(row, requester_id="test", reason="test.verify")
        assert tokens["access_token"] == "fresh-drive-token"
        assert tokens["refresh_token"] == "server-refresh-token"
        assert row.token_expires_at > datetime.now(timezone.utc) + timedelta(minutes=30)


@pytest.mark.asyncio
async def test_picker_token_rejected_refresh_asks_to_reconnect(client: AsyncClient, monkeypatch):
    from packages.core.tasks import oauth_refresh

    headers = await _auth(client, "drive_picker_revoked")
    me = await _me(client, headers)
    account_id = await _add_drive_account(me["id"], access_token="stale", expires_in=timedelta(seconds=-60))

    async def rejected(*_args, **_kwargs):
        return {oauth_refresh._PERMANENT_REFRESH_ERROR_KEY: {"error": "invalid_grant"}}

    monkeypatch.setattr(oauth_refresh, "refresh_token_via_provider", rejected)

    response = await client.post(PICKER_TOKEN_URL, headers=headers)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "integrations.error.oauth_reconnect_required"
    assert detail["vars"]["connection_id"] == account_id
    async with db_module.async_session() as db:
        row = await db.get(OAuthAccount, account_id)
        assert row.profile["oauth_refresh"]["reauth_required"] is True


@pytest.mark.asyncio
async def test_picker_token_is_owner_only_while_grantees_import_server_side(
    client: AsyncClient, fs_settings, monkeypatch,
):
    """A grantee never gets the owner's raw token; the server may still use it."""
    owner_headers = await _auth(client, "drive_picker_share_owner")
    owner = await _me(client, owner_headers)
    grantee = await _create_entity_user(owner["entity_id"], "drive_picker_grantee", role="member")
    outsider = await _create_entity_user(owner["entity_id"], "drive_picker_outsider", role="member")
    account_id = await _add_drive_account(owner["id"])
    async with db_module.async_session() as db:
        for member in (grantee, outsider):
            db.add(UserMembership(
                user_id=member["id"], entity_id=owner["entity_id"], role="member", status="active",
            ))
        await db.flush()
        await grant_connection_use(
            db,
            kind="oauth_account",
            connection_id=account_id,
            entity_id=owner["entity_id"],
            owner_user_id=owner["id"],
            grantee_user_id=grantee["id"],
        )
        await db.commit()

    shared = await client.post(PICKER_TOKEN_URL, headers=grantee["headers"])
    explicit = await client.post(
        PICKER_TOKEN_URL, headers=grantee["headers"], params={"connection_id": account_id},
    )
    not_shared = await client.post(PICKER_TOKEN_URL, headers=outsider["headers"])

    for refused in (shared, explicit):
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == "integrations.error.oauth_shared_connection_owner_only"
        assert refused.headers["cache-control"] == "no-store"
        assert "server-drive-token" not in refused.text
    assert not_shared.status_code == 409, not_shared.text
    assert not_shared.json()["detail"]["code"] == "integrations.error.oauth_not_connected"

    drive = DriveStub().install(monkeypatch)
    imported = await client.post(
        "/api/v1/documents/from-google-drive",
        headers=grantee["headers"],
        json={"file_id": DRIVE_FILE_ID},
    )
    assert imported.status_code == 201, imported.text
    assert {r.headers["authorization"] for r in drive.requests} == {"Bearer server-drive-token"}
    assert "server-drive-token" not in imported.text


# ── Import gate ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_drive_import_reads_with_the_server_connection(client: AsyncClient, fs_settings, monkeypatch):
    headers = await _auth(client, "drive_import_ok")
    me = await _me(client, headers)
    await _add_drive_account(me["id"])
    drive = DriveStub().install(monkeypatch)

    response = await client.post(
        "/api/v1/documents/from-google-drive",
        headers=headers,
        # Client-sent details are ignored; Drive's own metadata names the file.
        json={"file_id": DRIVE_FILE_ID, "name": "../evil.exe", "mime_type": "text/plain"},
    )

    assert response.status_code == 201, response.text
    assert response.json()["name"] == "Plan.pdf"
    assert {r.headers["authorization"] for r in drive.requests} == {"Bearer server-drive-token"}
    assert all(r.url.host == "www.googleapis.com" for r in drive.requests)
    with open(os.path.join(fs_settings.MANOR_FS_ROOT, me["entity_id"], "Plan.pdf"), "rb") as file:
        assert file.read() == drive.content
    async with db_module.async_session() as db:
        doc = await db.get(Document, response.json()["id"])
        assert doc.source == "google_drive"
        assert doc.metadata_["external"]["google_drive"] == {
            "file_id": DRIVE_FILE_ID,
            "modified_time": drive.modified_time,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"file_id": DRIVE_FILE_ID, "access_token": "browser-token"}, 422),
        ({"file_id": "../../files/other?alt=media"}, 400),
    ],
    ids=["browser-token-retired", "invalid-file-id"],
)
async def test_drive_import_rejects_browser_tokens_and_bad_ids_before_any_drive_call(
    client: AsyncClient, fs_settings, monkeypatch, body, status,
):
    headers = await _auth(client, f"drive_import_reject_{status}")
    me = await _me(client, headers)
    await _add_drive_account(me["id"])
    drive = DriveStub().install(monkeypatch)

    response = await client.post("/api/v1/documents/from-google-drive", headers=headers, json=body)

    assert response.status_code == status, response.text
    if status == 422:
        assert "no longer accepted" in response.text
    assert drive.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "location"),
    [
        ("other_host", "https://attacker.example/steal"),
        ("plain_http", "http://doc-0-1-docs.googleusercontent.com/file"),
        ("other_port", "https://doc-0-1-docs.googleusercontent.com:8443/file"),
        ("lookalike_content", "https://googleusercontent.com.attacker.example/file"),
        ("lookalike_api", "https://googleapis.com.attacker.example/file"),
    ],
    ids=["other_host", "plain_http", "other_port", "lookalike_content", "lookalike_api"],
)
async def test_drive_import_never_follows_a_redirect_off_google_hosts(
    client: AsyncClient, fs_settings, monkeypatch, case, location,
):
    headers = await _auth(client, f"drive_import_redirect_{case}")
    me = await _me(client, headers)
    await _add_drive_account(me["id"])
    drive = DriveStub().install(monkeypatch)
    drive.media_response = httpx.Response(302, headers={"location": location})

    response = await client.post(
        "/api/v1/documents/from-google-drive", headers=headers, json={"file_id": DRIVE_FILE_ID},
    )

    assert response.status_code == 502, response.text
    assert all(r.url.host == "www.googleapis.com" for r in drive.requests)
    async with db_module.async_session() as db:
        assert (await db.execute(select(Document).where(Document.entity_id == me["entity_id"]))).first() is None


@pytest.mark.asyncio
async def test_drive_download_redirect_to_google_content_drops_the_token(
    client: AsyncClient, fs_settings, monkeypatch,
):
    headers = await _auth(client, "drive_import_content_hop")
    me = await _me(client, headers)
    await _add_drive_account(me["id"])
    drive = DriveStub().install(monkeypatch)
    content_url = "https://doc-0-1-docs.googleusercontent.com/docs/securesc/abc/file"
    drive.media_response = httpx.Response(302, headers={"location": f"{content_url}?e=download"})
    drive.hops[content_url] = httpx.Response(200, content=drive.content)

    response = await client.post(
        "/api/v1/documents/from-google-drive", headers=headers, json={"file_id": DRIVE_FILE_ID},
    )

    assert response.status_code == 201, response.text
    content_hops = [r for r in drive.requests if r.url.host.endswith(".googleusercontent.com")]
    assert len(content_hops) == 1
    assert "authorization" not in content_hops[0].headers
    api_calls = [r for r in drive.requests if r.url.host == "www.googleapis.com"]
    assert api_calls and all(r.headers["authorization"] == "Bearer server-drive-token" for r in api_calls)
    with open(os.path.join(fs_settings.MANOR_FS_ROOT, me["entity_id"], "Plan.pdf"), "rb") as file:
        assert file.read() == drive.content


@pytest.mark.asyncio
async def test_drive_download_follows_at_most_three_redirects(client: AsyncClient, fs_settings, monkeypatch):
    headers = await _auth(client, "drive_import_redirect_loop")
    me = await _me(client, headers)
    await _add_drive_account(me["id"])
    drive = DriveStub().install(monkeypatch)
    hops = [f"https://doc-{index}.googleusercontent.com/file" for index in range(4)]
    drive.media_response = httpx.Response(302, headers={"location": hops[0]})
    for current, following in zip(hops, hops[1:]):
        drive.hops[current] = httpx.Response(302, headers={"location": following})
    drive.hops[hops[-1]] = httpx.Response(200, content=drive.content)

    response = await client.post(
        "/api/v1/documents/from-google-drive", headers=headers, json={"file_id": DRIVE_FILE_ID},
    )

    assert response.status_code == 502, response.text
    # Media request plus three followed hops; the fourth redirect is refused.
    assert [r.url.host for r in drive.requests if r.url.host != "www.googleapis.com"] == [
        "doc-0.googleusercontent.com", "doc-1.googleusercontent.com", "doc-2.googleusercontent.com",
    ]


@pytest.mark.asyncio
async def test_drive_import_applies_the_upload_gate_like_documents_upload(
    client: AsyncClient, fs_settings, monkeypatch,
):
    """Executables and an unavailable required AV scan fail exactly as /upload does."""
    headers = await _auth(client, "drive_import_gate")
    me = await _me(client, headers)
    await _add_drive_account(me["id"])
    executable = b"MZ\x90\x00" + b"\x00" * 64

    DriveStub(name="notes.txt", mime_type="text/plain", content=executable).install(monkeypatch)
    drive_exe = await client.post(
        "/api/v1/documents/from-google-drive", headers=headers, json={"file_id": DRIVE_FILE_ID},
    )
    upload_exe = await client.post(
        "/api/v1/documents/upload", headers=headers, files={"file": ("notes.txt", executable, "text/plain")},
    )
    assert drive_exe.status_code == upload_exe.status_code == 400
    assert _error_body(drive_exe) == _error_body(upload_exe)
    assert _error_body(drive_exe)["detail"] == "Executable files are not accepted"

    monkeypatch.setenv("UPLOAD_AV_REQUIRED", "true")
    monkeypatch.delenv("CLAMAV_HOST", raising=False)
    DriveStub().install(monkeypatch)
    drive_unscanned = await client.post(
        "/api/v1/documents/from-google-drive", headers=headers, json={"file_id": DRIVE_FILE_ID},
    )
    upload_unscanned = await client.post(
        "/api/v1/documents/upload", headers=headers, files={"file": ("Plan.pdf", b"%PDF-1.7\n", "application/pdf")},
    )
    assert drive_unscanned.status_code == upload_unscanned.status_code == 503
    assert _error_body(drive_unscanned) == _error_body(upload_unscanned)

    async with db_module.async_session() as db:
        assert (await db.execute(select(Document).where(Document.entity_id == me["entity_id"]))).first() is None


@pytest.mark.asyncio
async def test_drive_import_without_a_connection_asks_to_connect(client: AsyncClient, fs_settings, monkeypatch):
    headers = await _auth(client, "drive_import_none")
    drive = DriveStub().install(monkeypatch)

    response = await client.post(
        "/api/v1/documents/from-google-drive", headers=headers, json={"file_id": DRIVE_FILE_ID},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "integrations.error.oauth_not_connected"
    assert drive.requests == []


@pytest.mark.asyncio
async def test_drive_sync_uses_the_stored_file_id(client: AsyncClient, fs_settings, monkeypatch):
    headers = await _auth(client, "drive_sync_file_id")
    me = await _me(client, headers)
    await _add_drive_account(me["id"])
    drive = DriveStub().install(monkeypatch)
    created = await client.post(
        "/api/v1/documents/from-google-drive", headers=headers, json={"file_id": DRIVE_FILE_ID},
    )
    assert created.status_code == 201, created.text
    document_id = created.json()["id"]
    drive.requests.clear()

    other_file = await client.post(
        f"/api/v1/documents/{document_id}/sync-google-drive",
        headers=headers,
        json={"file_id": "0ZyXwVuTsRqPoNmLkJiH"},
    )
    unchanged = await client.post(f"/api/v1/documents/{document_id}/sync-google-drive", headers=headers)

    assert other_file.status_code == 400, other_file.text
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json() == {"status": "up_to_date"}
    # Only the metadata check ran; an unchanged file is not downloaded again.
    assert [dict(r.url.params) for r in drive.requests] == [
        {"fields": "id,name,mimeType,size,modifiedTime,trashed", "supportsAllDrives": "true"},
    ]
