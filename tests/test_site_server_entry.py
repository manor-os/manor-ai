"""A site that passes requests to a Workspace's server, and members-only sites.

Public serving goes through the real site-host route; the server's machine
is a fake that records what it was sent. Sign-in passes are kept in a fake
store (Redis' part is a set and a get-and-delete).
"""
from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from apps.api.routers import sites
from packages.core.models import Site
from packages.core.models.base import generate_ulid
from packages.core.models.workspace import Workspace
from packages.core.models.workspace_runtime import WorkspaceServer, WorkspaceServerRelease
from packages.core.services import site_visitors as sv
from packages.core.services import workspace_server_runner as server

pytestmark = pytest.mark.asyncio
SITES_DOMAIN = "sites.test.local"


class FakeStore:
    def __init__(self):
        self.values: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.values[key] = value

    async def getdel(self, key):
        return self.values.pop(key, None)


class FakeMachine:
    def __init__(self):
        self.seen: list[dict] = []
        self.asleep = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def open_server_request(self, server_id, method, path, *, headers=None, content=b"", timeout=300):
        self.seen.append({"server_id": server_id, "method": method, "path": path, "headers": dict(headers or {}),
                          "body": content})
        if self.asleep:
            return httpx.Response(409, json={"code": "server_asleep"})
        return httpx.Response(201, headers=[("content-type", "application/json"), ("set-cookie", "cart=1; Path=/"),
                                            ("set-cookie", f"{sv.SESSION_COOKIE}=forged; Path=/")],
                              json={"ok": True})

    async def start_server(self, server_id, **kwargs):
        self.asleep = False
        return {"status": "running"}

    async def stop_server(self, server_id):
        return {"status": "stopped"}


@pytest.fixture(autouse=True)
def sites_env(monkeypatch):
    from packages.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_SITES_DOMAIN", SITES_DOMAIN)
    monkeypatch.setattr(settings, "APP_URL", "https://app.test.local")
    monkeypatch.setattr(settings, "SITE_SERVER_REQUESTS_PER_MINUTE", 600)
    store = FakeStore()

    async def redis():
        return store

    monkeypatch.setattr(sv, "_redis", redis)
    sv.forget()
    return store


async def _register(client, username: str) -> tuple[dict, str, str]:
    resp = await client.post("/api/v1/auth/register", json={
        "username": username, "email": f"{username}@test.com", "password": "pass123-long-enough", "entity_name": f"{username} Co",
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["entity_id"], ""


@pytest_asyncio.fixture
async def app_site(client, db_session, monkeypatch):
    """A Workspace with a released server and a members-only address. Returns (headers, site, machine)."""
    from packages.core import database

    from sqlalchemy.ext.asyncio import async_sessionmaker

    headers, entity_id, _ = await _register(client, "appowner")
    ws = generate_ulid()
    db_session.add(Workspace(id=ws, entity_id=entity_id, name="Shop"))
    db_session.add(WorkspaceServer(entity_id=entity_id, workspace_id=ws, version=1,
                                   instance={"base_url": "http://runner", "server_id": f"ws-{ws.lower()}-v1"},
                                   env_names=[]))
    db_session.add(WorkspaceServerRelease(entity_id=entity_id, workspace_id=ws, version=1, build_id=generate_ulid(),
                                          image="manor-servers/shop:b1", settings=server.parse_settings({})))
    site = Site(entity_id=entity_id, name="Shop", slug="shop-app1", status="active", revision=1, entry="",
                source_path=f"{server.ENTRY_SOURCE}{ws}", workspace_id=ws, target="workspace_server",
                access="members", connections={})
    db_session.add(site)
    await db_session.commit()
    machine = FakeMachine()
    monkeypatch.setattr(server, "_client", lambda base_url, timeout=300: machine)

    async def runner_url(db):
        return "http://runner"

    monkeypatch.setattr(server, "_runner_url", runner_url)
    monkeypatch.setattr(database, "async_session", async_sessionmaker(db_session.bind, expire_on_commit=False))
    return headers, site, machine


def _host(site) -> dict:
    return {"host": f"{site.slug}.{SITES_DOMAIN}", "x-forwarded-proto": "https"}


async def _sign_in(client, headers, site) -> str:
    """Sign in through a pass; the session cookie (``name=value``) the site's host set."""
    passed = await client.post(f"/api/v1/sites/{site.id}/pass", headers=headers,
                               json={"host": f"{site.slug}.{SITES_DOMAIN}", "next": "/orders?x=1"})
    assert passed.status_code == 200, passed.text
    code = httpx.URL(passed.json()["url"]).params["code"]
    back = await client.get(f"/api/v1/site-host/__manor/access?code={code}&next=/orders%3Fx%3D1", headers=_host(site))
    assert back.status_code == 303 and back.headers["location"] == "/orders?x=1"
    assert "httponly" in back.headers["set-cookie"].lower() and "secure" in back.headers["set-cookie"].lower()
    # A pass is taken once.
    again = await client.get(f"/api/v1/site-host/__manor/access?code={code}", headers=_host(site))
    assert again.status_code == 400
    # The test client speaks plain http, where a Secure cookie is not sent back by itself.
    return back.headers["set-cookie"].split(";", 1)[0]


async def test_members_only_server_asks_for_sign_in_then_passes_who_the_visitor_is(client, app_site):
    headers, site, machine = app_site
    page = await client.get("/api/v1/site-host/orders?x=1", headers={**_host(site), "accept": "text/html"})
    assert page.status_code == 302
    assert page.headers["location"].startswith("https://app.test.local/site-access?")
    assert httpx.URL(page.headers["location"]).params["next"] == "/orders?x=1"
    api_call = await client.post("/api/v1/site-host/api/orders", headers=_host(site), json={"n": 1})
    assert api_call.status_code == 401 and api_call.json()["code"] == "sign_in_required"
    assert machine.seen == []

    session = await _sign_in(client, headers, site)
    answer = await client.post(
        "/api/v1/site-host/api/orders%2F1?q=a%20b", headers={
            **_host(site), "x-manor-user-id": "forged", "cookie": f"theme=dark; {session}",
        }, json={"n": 1},
    )
    assert answer.status_code == 201 and answer.json() == {"ok": True}
    sent = machine.seen[-1]
    assert sent["method"] == "POST" and sent["path"] == "/api/orders%2F1?q=a%20b"
    assert sent["body"] == b'{"n":1}'
    assert sent["headers"]["x-manor-user-id"] != "forged"
    assert sent["headers"]["x-manor-user-email"] == "appowner@test.com"
    assert sent["headers"]["x-manor-access"] == "members"
    # The visitor's own cookies reach the server; their Manor session does not.
    assert sent["headers"]["cookie"] == "theme=dark"
    assert "x-manor-sandbox-token" not in sent["headers"] and "host" not in sent["headers"]
    # The server may set its cookies, never the visitor's Manor session.
    cookies = answer.headers.get_list("set-cookie")
    assert any(c.startswith("cart=1") for c in cookies)
    assert not any(c.startswith(sv.SESSION_COOKIE) for c in cookies)


async def test_an_installs_address_reaches_the_server_its_author_runs_for_everyone_saying_which_company(
        client, app_site, db_session):
    from packages.core.models.blueprint import WorkspaceBlueprint

    _, author_site, machine = app_site
    author_ws = author_site.workspace_id
    listing = WorkspaceBlueprint(entity_id=author_site.entity_id, slug="shop-hosted", title="Shop",
                                 source_workspace_id=author_ws, status="published",
                                 payload={"recipe": {"server": {"mode": "author_hosted"}}})
    _, buyer_entity, _ = await _register(client, "buyerco")
    buyer_ws = generate_ulid()
    db_session.add_all([listing, Workspace(id=buyer_ws, entity_id=buyer_entity, name="My shop")])
    await db_session.flush()
    site = await server.open_hosted_entry(db_session, entity_id=buyer_entity, workspace_id=buyer_ws,
                                          blueprint_id=listing.id, name="My shop", user_id=None, access="public")
    await db_session.commit()
    assert (await server.state(db_session, buyer_ws))["hosted_by_author"] is True

    answer = await client.get("/api/v1/site-host/orders", headers={**_host(site), "x-manor-company": "forged"})
    assert answer.status_code == 201
    sent = machine.seen[-1]
    # The author's server answers, told which company's address it came through; a visitor cannot say otherwise.
    assert sent["server_id"] == f"ws-{author_ws.lower()}-v1"
    assert (sent["headers"]["x-manor-company"], sent["headers"]["x-manor-workspace"]) == (buyer_entity, buyer_ws)

    # Exported again as one server per company (or taken off the Marketplace): installs no longer reach it.
    listing.payload = {"recipe": {"server": {"mode": "per_install"}}}
    await db_session.commit()
    gone = await client.get("/api/v1/site-host/orders", headers=_host(site))
    assert gone.status_code == 503 and len(machine.seen) == 1
    # An address is opened only for an install of a published listing that hosts its server.
    with pytest.raises(server.ServerError) as refused:
        await server.open_hosted_entry(db_session, entity_id=buyer_entity, workspace_id=generate_ulid(),
                                       blueprint_id=listing.id, name="x", user_id=None, access=None)
    assert refused.value.code == "not_hosted"


async def test_only_members_get_a_pass(client, app_site):
    _, site, _ = app_site
    stranger, _, _ = await _register(client, "stranger")
    refused = await client.post(f"/api/v1/sites/{site.id}/pass", headers=stranger,
                                json={"host": f"{site.slug}.{SITES_DOMAIN}"})
    assert refused.status_code == 403
    # And a forged session cookie does not open the site.
    forged = await client.get("/api/v1/site-host/", headers={
        **_host(site), "cookie": f"{sv.SESSION_COOKIE}=" + sv.sign_session(site_id="other", user_id="x", token_version=0),
    })
    assert forged.status_code == 401


async def test_public_server_wakes_when_asleep_and_limits_each_visitor(client, app_site, db_session, monkeypatch):
    _, site, machine = app_site
    site.access = "public"
    await db_session.commit()
    machine.asleep = True
    answer = await client.get("/api/v1/site-host/", headers=_host(site))
    assert answer.status_code == 201
    # A server that sets no policy of its own gets the website policy, not the API's "default-src 'none'".
    assert answer.headers.get_list("content-security-policy") == [sites._site_content_security_policy()]
    assert "x-manor-user-id" not in machine.seen[-1]["headers"]
    assert len(machine.seen) == 2  # asleep, then woken and asked again

    from packages.core.config import get_settings

    monkeypatch.setattr(get_settings(), "SITE_SERVER_REQUESTS_PER_MINUTE", 1)
    first = await client.get("/api/v1/site-host/a", headers={**_host(site), "x-forwarded-for": "203.0.113.9"})
    second = await client.get("/api/v1/site-host/a", headers={**_host(site), "x-forwarded-for": "203.0.113.9"})
    assert first.status_code == 201 and second.status_code == 429


async def test_members_only_applies_to_published_files_too(client, db_session, tmp_path, monkeypatch):
    from packages.core.config import get_settings

    monkeypatch.setattr(get_settings(), "MANOR_FS_ROOT", str(tmp_path))
    monkeypatch.setattr(get_settings(), "MANOR_FS_ENABLED", True)
    headers, entity_id, _ = await _register(client, "filesowner")
    (tmp_path / entity_id / "s").mkdir(parents=True)
    (tmp_path / entity_id / "s" / "index.html").write_bytes(b"<html>hi</html>")
    published = await client.post("/api/v1/sites/publish", headers=headers, json={"path": "s", "name": "Notes"})
    assert published.status_code == 200, published.text
    site = (await db_session.execute(select(Site).where(Site.id == published.json()["id"]))).scalar_one()
    site.access = "members"
    await db_session.commit()

    assert (await client.get("/api/v1/site-host/", headers=_host(site))).status_code == 401
    session = await _sign_in(client, headers, site)
    page = await client.get("/api/v1/site-host/", headers={**_host(site), "cookie": session})
    assert page.status_code == 200 and "hi" in page.text
    # Published files take no writes.
    assert (await client.post("/api/v1/site-host/", headers={**_host(site), "cookie": session})).status_code == 405


async def test_workspace_server_address_opens_members_only(client, db_session, monkeypatch):
    from packages.core.services import company_rules

    async def allowed(*args, **kwargs):
        return None

    monkeypatch.setattr(company_rules, "require_level", allowed)
    headers, entity_id, _ = await _register(client, "entryowner")
    workspaces = await client.get("/api/v1/workspaces", headers=headers)
    ws = generate_ulid()
    db_session.add(Workspace(id=ws, entity_id=entity_id, name="Bookings"))
    await db_session.commit()
    assert workspaces.status_code == 200
    opened = await client.put(f"/api/v1/workspaces/{ws}/server/entry", headers=headers, json={})
    assert opened.status_code == 200, opened.text
    entry = opened.json()
    assert entry["access"] == "members" and entry["online"] and entry["url"].endswith(f".{SITES_DOMAIN}")
    changed = await client.put(f"/api/v1/workspaces/{ws}/server/entry", headers=headers,
                               json={"access": "public", "custom_domain": "book.example.com"})
    assert changed.json()["access"] == "public" and changed.json()["domain_status"] == "pending"
    assert changed.json()["site_id"] == entry["site_id"]
    state = await client.get(f"/api/v1/workspaces/{ws}/server", headers=headers)
    assert state.json()["entry"]["custom_domain"] == "book.example.com"
