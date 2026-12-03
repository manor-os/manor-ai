"""Builds of a Workspace's independent code server (packages/core/services/workspace_server_builds.py)."""

from __future__ import annotations

import io
import os
import tarfile

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from packages.core.config import get_settings
from packages.core.models.base import generate_ulid
from packages.core.models.workspace import Workspace
from packages.core.models.workspace_runtime import WorkspaceServerBuild
from packages.core.services import workspace_server_builds as builds

pytestmark = pytest.mark.asyncio


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVER_BUILD_POOL", "builders")
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVER_IMAGE_REPO", "registry.example/servers")


async def _workspace(db) -> tuple[str, str]:
    entity_id, workspace_id = generate_ulid(), generate_ulid()
    db.add(Workspace(id=workspace_id, entity_id=entity_id, name="Shop"))
    await db.flush()
    return entity_id, workspace_id


def _github(monkeypatch, *, allowed: bool = True, token: str | None = "gh-token"):
    """A private repository: GitHub gives it only to the requester's connection."""
    from packages.core.ai.runtime import dynamic_mcp
    from packages.core.services import agent_permission_service, github_public

    async def private(repo):
        raise github_public.GitHubReadError("not_readable", f"{repo} is private.")

    monkeypatch.setattr(github_public, "refs", private)

    class Decision:
        def __init__(self):
            self.allowed, self.scope, self.account_id = allowed, "user", "acct1"

    async def can_use(*_, **kwargs):
        assert kwargs["provider"] == "github"
        return Decision()

    async def resolve(**kwargs):
        assert kwargs["server_key"] == "github" and kwargs["integration_account_id"] == "acct1"
        return token

    monkeypatch.setattr(agent_permission_service, "can_use_integration", can_use)
    monkeypatch.setattr(dynamic_mcp, "runtime_resolve_mcp_bearer_token", resolve)


async def test_a_build_starts_only_where_servers_are_on_and_from_a_source_it_can_read(db_session, pool, monkeypatch):
    entity_id, ws = await _workspace(db_session)
    ask = dict(entity_id=entity_id, workspace_id=ws, user_id="u1")

    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVER_BUILD_POOL", "")
    with pytest.raises(builds.ServerBuildError, match="not turned on") as off:
        await builds.request_build(db_session, **ask, source={"kind": "github", "repo": "acme/app"})
    assert off.value.code == "servers_unavailable"
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVER_BUILD_POOL", "builders")

    for bad in ({"kind": "github", "repo": "not a repo"}, {"kind": "github", "repo": "acme/app", "ref": "../x"},
                {"kind": "ftp"}, "acme/app", {"kind": "project"}):
        with pytest.raises(builds.ServerBuildError) as refused:
            await builds.request_build(db_session, **ask, source=bad)
        assert refused.value.code == "bad_source", bad
    with pytest.raises(builds.ServerBuildError) as refused:
        await builds.request_build(db_session, **ask, source={"kind": "github", "repo": "acme/app"}, dockerfile="../x")
    assert refused.value.code == "bad_dockerfile"

    _github(monkeypatch, allowed=False)
    with pytest.raises(builds.ServerBuildError, match="Connect GitHub") as refused:
        await builds.request_build(db_session, **ask, source={"kind": "github", "repo": "acme/app"})
    assert refused.value.code == "github_not_connected"

    from packages.core.ai.runtime import code_projects

    class Project:
        workspace_id, name = "another-workspace", "site"

    async def load_project(db, entity, project_id):
        return Project()

    monkeypatch.setattr(code_projects, "load_project", load_project)
    with pytest.raises(builds.ServerBuildError, match="not one of this Workspace") as refused:
        await builds.request_build(db_session, **ask, source={"kind": "project", "project_id": "p1"})

    _github(monkeypatch)
    row = await builds.request_build(db_session, **ask, source={"kind": "github", "repo": "https://github.com/acme/app.git",
                                                               "ref": "main"})
    assert (row.status, row.source) == ("queued", {"kind": "github", "repo": "acme/app", "ref": "main"})
    await db_session.rollback()


class FakeBuilder:
    def __init__(self, states, *, put_error=None):
        self.states, self.put_error, self.calls = list(states), put_error, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def put_build_source(self, build_id, archive):
        received = b"".join([chunk async for chunk in archive])  # streamed, chunk by chunk
        self.calls.append(("source", build_id, len(received)))
        if self.put_error:
            raise self.put_error

    async def start_build(self, build_id, *, tag, dockerfile):
        self.calls.append(("start", tag, dockerfile))

    async def get_build(self, build_id):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]


async def _queued(db_session, source=None) -> str:
    entity_id, ws = await _workspace(db_session)
    row = WorkspaceServerBuild(entity_id=entity_id, workspace_id=ws, source=source or {"kind": "github",
                               "repo": "acme/app", "ref": "main"}, status="queued", requested_by="u1")
    db_session.add(row)
    await db_session.commit()
    return row.id


def _wire(monkeypatch, fake, *, builder_url="http://builder:8000"):
    from packages.core.services import sandbox_session_service

    class FromFile(builds.PreparedSource):
        def open(self):  # the GitHub download stands in as a local archive
            import contextlib

            @contextlib.asynccontextmanager
            async def chunks():
                yield builds._within_limit(builds._file_chunks(self.archive_path), "The repository")
            return chunks()

        def cleanup(self):
            pass

    async def prepare(db, row):
        return FromFile(source={**row.source, "sha": "c" * 40}, archive_path=str(archive))

    archive = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"server-build-test-{generate_ulid()}.tar.gz")
    with open(archive, "wb") as out:
        out.write(b"tar-bytes" * 100)

    async def url(db):
        if builder_url is None:
            raise builds.ServerBuildError("no_builder", "No build machine is available right now. Try again shortly.")
        return builder_url

    monkeypatch.setattr(builds, "_prepare_source", prepare)
    monkeypatch.setattr(builds, "_builder_url", url)
    monkeypatch.setattr(builds, "POLL_SECONDS", 0)
    monkeypatch.setattr(sandbox_session_service, "sandbox_runner_client", lambda base_url, timeout=None: fake)


async def test_a_build_runs_on_a_build_machine_and_keeps_what_it_made(db_session, pool, monkeypatch):
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    build_id = await _queued(db_session)
    fake = FakeBuilder([
        {"status": "building"}, {"status": "pushing"},
        {"status": "succeeded", "image": {"ref": "x", "id": "sha256:1", "size_bytes": 120_000_000, "archive_bytes": 9},
         "refused": [], "log_tail": "#5 DONE\n", "generated_dockerfile": None},
    ])
    _wire(monkeypatch, fake)
    assert await builds.run_build(build_id, session_factory=sessions) == "succeeded"
    row = await db_session.get(WorkspaceServerBuild, build_id, populate_existing=True)
    assert row.status == "succeeded" and row.image["size_bytes"] == 120_000_000 and row.log_tail == "#5 DONE\n"
    assert row.source["sha"] == "c" * 40  # the commit that was built, not just the branch
    assert ("source", build_id, 900) in fake.calls
    start = next(call for call in fake.calls if call[0] == "start")
    assert start[1] == f"registry.example/servers/{row.entity_id.lower()}/{row.workspace_id.lower()}:{build_id.lower()}"
    assert builds.view(row)["status"] == "succeeded" and "log_tail" not in builds.view(row)


async def test_a_build_that_cannot_run_says_why(db_session, pool, monkeypatch):
    from packages.core.services.sandbox_sdk.exceptions import SandboxError, SandboxRunnerOutdatedError

    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    lost = SandboxError("gone")
    lost.status_code = 404
    for fake, url, code in (
        (FakeBuilder([{"status": "building"}], put_error=lost), "http://b", "builder_lost"),
        (FakeBuilder([{"status": "building"}], put_error=SandboxRunnerOutdatedError("old", missing=["builder"])),
         "http://b", "builder_outdated"),
        (FakeBuilder([{"status": "building"}]), None, "no_builder"),
        (FakeBuilder([{"status": "failed", "error": "The build failed; see the end of its log", "error_code": "build_failed",
                       "refused": [{"host": "example.com", "why": "builds may not reach example.com"}], "log_tail": "x"}]),
         "http://b", "build_failed"),
    ):
        build_id = await _queued(db_session)
        _wire(monkeypatch, fake, builder_url=url)
        assert await builds.run_build(build_id, session_factory=sessions) == "failed"
        row = await db_session.get(WorkspaceServerBuild, build_id, populate_existing=True)
        assert (row.status, row.error_code) == ("failed", code), code
        assert row.error and row.finished_at is not None
    assert row.refused[0]["host"] == "example.com"


async def test_the_code_comes_from_github_at_one_commit_and_streams_within_the_limit(db_session, pool, monkeypatch):
    _github(monkeypatch)
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("authorization")))
        if request.url.path == "/repos/acme/app/commits/main":
            return httpx.Response(200, json={"sha": "d" * 40})
        if request.url.path == f"/repos/acme/app/tarball/{'d' * 40}":
            return httpx.Response(200, content=b"x" * 3 * 1024 * 1024)
        if request.url.path == "/repos/acme/private/commits/HEAD":
            return httpx.Response(404, json={})
        return httpx.Response(500)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    row = WorkspaceServerBuild(entity_id="e", workspace_id="w", source={"kind": "github", "repo": "acme/app", "ref": "main"},
                               requested_by="u1")
    prepared = await builds._prepare_source(db_session, row)
    assert prepared.source["sha"] == "d" * 40  # resolved before anything is fetched
    async with prepared.open() as chunks:
        received = [chunk async for chunk in chunks]
    assert sum(map(len, received)) == 3 * 1024 * 1024 and len(received) > 1  # in chunks, not one buffer
    assert all(auth == "Bearer gh-token" for _, auth in seen)
    # The limit is a setting; past it the transfer stops.
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVER_SOURCE_MAX_MB", 2)
    with pytest.raises(builds.ServerBuildError, match="larger than 2 MB"):
        async with prepared.open() as chunks:
            async for _ in chunks:
                pass
    row.source = {"kind": "github", "repo": "acme/private"}
    with pytest.raises(builds.ServerBuildError, match="did not give acme/private") as refused:
        await builds._prepare_source(db_session, row)
    assert refused.value.code == "source_unreachable"


def test_a_code_project_is_sent_as_its_files(tmp_path):
    root = tmp_path / "Workspaces" / "shop" / "code" / "server"
    (root / "src").mkdir(parents=True)
    (root / "Dockerfile").write_text("FROM x\n")
    (root / "src" / "app.py").write_text("print(1)\n")
    (root / ".env").write_text("SECRET=1\n")  # dot-files stay out, as everywhere for code projects
    path = builds._project_archive(str(tmp_path), "Workspaces/shop/code/server")
    with tarfile.open(path, mode="r:gz") as tar:
        assert sorted(tar.getnames()) == ["Dockerfile", "src/app.py"]
    prepared = builds.PreparedSource(source={"kind": "project"}, archive_path=path)
    prepared.cleanup()
    assert not os.path.exists(path)  # the packed copy goes once it is sent


async def test_routes_start_a_build_audit_it_and_show_it(client, db_session, pool, monkeypatch):
    from packages.core.models.audit import AuditLog
    from tests.test_workspace_database import _signed_in

    _github(monkeypatch)
    queued = []
    monkeypatch.setattr(builds, "enqueue", queued.append)
    headers = await _signed_in(client, "serverbuilder")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Shop"})).json()["id"]
    base = f"/api/v1/workspaces/{ws}/server/builds"
    started = await client.post(base, headers=headers, json={"source": {"kind": "github", "repo": "acme/app"}})
    assert started.status_code == 202, started.text
    build_id = started.json()["build_id"]
    assert queued == [build_id] and started.json()["status"] == "queued"
    assert (await client.post(base, headers=headers, json={"source": {"kind": "svn"}})).status_code == 422
    listed = (await client.get(base, headers=headers)).json()["builds"]
    assert [b["build_id"] for b in listed] == [build_id]
    one = (await client.get(f"{base}/{build_id}", headers=headers)).json()
    assert one["log_tail"] == "" and one["source"]["repo"] == "acme/app"
    assert (await client.get(f"{base}/nope", headers=headers)).status_code == 404
    audited = (await db_session.execute(select(AuditLog).where(
        AuditLog.action == "workspace_database.server_build_requested", AuditLog.resource_id == ws))).scalars().all()
    assert len(audited) == 1 and audited[0].details["source"]["repo"] == "acme/app"


async def test_a_source_over_the_limit_fails_the_build_while_it_is_sent(db_session, pool, monkeypatch):
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    build_id = await _queued(db_session)
    fake = FakeBuilder([{"status": "building"}])
    _wire(monkeypatch, fake)
    monkeypatch.setattr(builds, "source_max_bytes", lambda: 100)  # the fake source is 900 bytes
    assert await builds.run_build(build_id, session_factory=sessions) == "failed"
    row = await db_session.get(WorkspaceServerBuild, build_id, populate_existing=True)
    assert (row.status, row.error_code) == ("failed", "source_too_large")
    assert not any(call[0] == "start" for call in fake.calls)  # nothing was built
