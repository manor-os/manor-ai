"""Running a Workspace's own service: release, wake, call, sleep, recover, go back.

The sandbox is stood in for by a folder per container and local processes:
the real skeleton and the real ``manor_call.py`` run, against the Workspace's
real database, exactly as they would inside a container.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from packages.core.config import get_settings
from packages.core.models.base import generate_ulid
from packages.core.models.workspace_runtime import WorkspaceServiceRelease
from packages.core.services import workspace_database as wsdb
from packages.core.services import workspace_service_runner as runner
from packages.core.services.sandbox_session_service import SandboxSession
from packages.core.services.sandbox_sdk.exceptions import SandboxNotFoundError
from packages.core.services.workspace_service_runner import WorkspaceServiceError

pytestmark = pytest.mark.asyncio

HANDLERS = '''
from manor_service import HTTPError, app


@app.endpoint("list_courses", "GET", "/courses")
def list_courses(request):
    with app.tx() as cur:
        cur.execute("SELECT title, seats FROM courses ORDER BY id")
        return {"courses": cur.fetchall(), "version": VERSION}


@app.endpoint("add_course", "POST", "/courses", effect="write")
def add_course(request):
    with app.tx() as cur:
        return app.once(cur, request.headers.get("idempotency-key") or request.json["title"], lambda: _add(cur, request))


def _add(cur, request):
    cur.execute("INSERT INTO courses (title, seats) VALUES (%s, %s) RETURNING id",
                (request.json["title"], request.json["seats"]))
    return 201, {"id": cur.fetchone()["id"]}


@app.endpoint("course", "GET", "/courses/{title}")
def course(request):
    with app.tx() as cur:
        cur.execute("SELECT title, seats FROM courses WHERE title = %s", (request.params["title"],))
        row = cur.fetchone()
    if row is None:
        raise HTTPError(404, "no_such_course")
    return row

VERSION = 1
'''

ENDPOINTS = [
    {"name": "list_courses", "method": "GET", "path": "/courses", "effect": "read", "summary": "All courses"},
    {"name": "add_course", "method": "POST", "path": "/courses", "effect": "write", "summary": "Add a course"},
    {"name": "course", "method": "GET", "path": "/courses/{title}", "effect": "read", "summary": "One course"},
]


def service(version=1, *, handlers=None):
    return {"files": {"handlers.py": (handlers or HANDLERS).replace("VERSION = 1", f"VERSION = {version}")},
            "endpoints": ENDPOINTS}


class FakeRunner:
    """Containers are folders; commands run as local processes in them."""

    def __init__(self, root: Path):
        self.root, self.admitted, self.discarded, self.lost = root, [], [], set()
        self.admissions = 0

    async def admit(self, *, owner, bundle, binding):
        self.admissions += 1
        await asyncio.sleep(0.2)  # admission is never instant
        sandbox_id = f"sbx-{len(self.admitted) + 1}"
        folder = self.root / sandbox_id
        folder.mkdir()
        for name, content in bundle.files.items():
            (folder / name).write_text(content)
        self.admitted.append(sandbox_id)
        return SandboxSession(sandbox_id=sandbox_id, base_url="fake", created_at=0, last_acquired_at=0,
                              workdir=str(folder))

    async def client_for(self, sandbox_id):
        if sandbox_id in self.lost or sandbox_id in self.discarded:
            raise SandboxNotFoundError("gone", status_code=404)
        return _FakeClient(self)

    async def _unused(self, sandbox_id):
        if sandbox_id in self.lost or sandbox_id in self.discarded:
            raise SandboxNotFoundError("gone", status_code=404)
        return _FakeClient(self)

    def stop(self, sandbox_id):
        pid_file = self.root / sandbox_id / "manor-service.pid"
        if pid_file.exists():
            try:
                os.killpg(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass

    async def discard(self, sandbox_id, *, db=None):
        self.discarded.append(sandbox_id)
        self.stop(sandbox_id)
        return "destroyed"

    def running(self):
        return [sandbox_id for sandbox_id in self.admitted if sandbox_id not in self.discarded and sandbox_id not in self.lost]


class _FakeClient:
    def __init__(self, fake):
        self.fake = fake

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def status(self, sandbox_id):
        if sandbox_id in self.fake.lost or sandbox_id in self.fake.discarded:
            raise SandboxNotFoundError("gone", status_code=404)
        return {"sandbox_id": sandbox_id}

    async def exec(self, sandbox_id, command, *, timeout, workdir, env=None, **_):
        if sandbox_id in self.fake.lost:
            raise SandboxNotFoundError("gone", status_code=404)
        folder = Path(workdir)
        # Each container has its own loopback in real life; here each gets its own port.
        port = 20000 + int(sandbox_id.split("-")[1]) + (os.getpid() % 2000) * 10
        environment = {**(env or {}), "PATH": os.environ["PATH"], "PORT": str(port),
                       "MANOR_SERVICE_STATE": str(folder), "MANOR_SERVICE_LOG": str(folder / "service.log")}
        command = command.replace("python3 ", f"{sys.executable} ", 1).replace(runner.LOG_PATH, str(folder / "service.log"))
        process = await asyncio.create_subprocess_shell(
            command, cwd=folder, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        return type("Result", (), {"stdout": stdout.decode(), "stderr": stderr.decode(), "exit_code": process.returncode})()


@pytest_asyncio.fixture
async def setup(db_session, tmp_path, monkeypatch):
    fake = FakeRunner(tmp_path)
    monkeypatch.setattr(runner, "admit_sandbox", fake.admit)
    monkeypatch.setattr(runner, "sandbox_client_for", fake.client_for)
    monkeypatch.setattr(runner, "discard_one_shot_sandbox", fake.discard)
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVICE_RUNNER_POOL", "workspace-services")
    # The fake runner runs services as local processes, with no channels to give them.
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVICE_CHANNELS", False)
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    # Rehearsals started from inside a Blueprint upgrade use the app's sessions.
    from packages.core import database

    monkeypatch.setattr(database, "async_session", sessions)
    entity_id, ws = generate_ulid(), generate_ulid()
    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[wsdb.Migration(
        1, "courses", "CREATE TABLE courses (id serial PRIMARY KEY, title text UNIQUE NOT NULL, seats integer NOT NULL)",
        "DROP TABLE courses",
    )])
    await wsdb.write(db_session, workspace_id=ws, sql="INSERT INTO courses (title, seats) VALUES ('Pottery', 12)")
    await db_session.commit()
    yield fake, sessions, entity_id, ws
    for sandbox_id in fake.admitted:
        fake.stop(sandbox_id)
    await db_session.rollback()
    async with sessions() as db:
        await runner.remove(db, workspace_id=ws)
        await wsdb.drop(db, workspace_id=ws)
        await db.commit()


async def _live(sessions, ws):
    async with sessions() as db:
        instance = (await wsdb.get_runtime(db, ws)).service_instance
    return instance["sandbox_id"] if instance else None


async def test_a_release_runs_only_once_healthy_and_calls_wake_it_when_asleep(setup, monkeypatch):
    fake, sessions, entity_id, ws = setup
    with pytest.raises(WorkspaceServiceError) as missing:
        await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")
    assert missing.value.code == "no_service"

    release = await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1), note="first")
    # The rehearsal's container is gone; only the release's own runs.
    assert release.version == 1 and fake.running() == [await _live(sessions, ws)]

    first = await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")
    assert (first.status, first.body, first.version, first.woke) == (
        200, {"courses": [{"title": "Pottery", "seats": 12}], "version": 1}, 1, False,
    )
    made = await runner.call(sessions, workspace_id=ws, endpoint_name="add_course",
                             body={"title": "Baking", "seats": 8}, idempotency_key="req-1")
    again = await runner.call(sessions, workspace_id=ws, endpoint_name="add_course",
                              body={"title": "Baking", "seats": 8}, idempotency_key="req-1")
    assert made.status == again.status == 201 and made.body == again.body
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="course", params={"title": "Baking"})).body == {
        "title": "Baking", "seats": 8}
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="course", params={"title": "Nope"})).status == 404
    # A value with spaces, slashes or other scripts reaches the handler exactly as given.
    for title in ("周末 烘焙", "A/B & C?"):
        await runner.call(sessions, workspace_id=ws, endpoint_name="add_course", body={"title": title, "seats": 3})
        assert (await runner.call(sessions, workspace_id=ws, endpoint_name="course", params={"title": title})).body == {
            "title": title, "seats": 3}
    for unusable in ({}, {"title": ".."}, {"title": ""}):
        with pytest.raises(WorkspaceServiceError, match="usable value"):
            await runner.call(sessions, workspace_id=ws, endpoint_name="course", params=unusable)
    with pytest.raises(WorkspaceServiceError) as unknown:
        await runner.call(sessions, workspace_id=ws, endpoint_name="drop_everything")
    assert unknown.value.code == "no_such_endpoint"

    # Put to sleep, it wakes on the next call, with the rows where they were.
    assert await runner.sleep(sessions, workspace_id=ws) is True
    woken = await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")
    assert woken.woke is True and [course["title"] for course in woken.body["courses"]] == [
        "Pottery", "Baking", "周末 烘焙", "A/B & C?"]
    awake = await _live(sessions, ws)
    assert fake.running() == [awake]

    # The runner reclaimed the container behind the platform's back: asked, the runner says so ...
    fake.lost.add(awake)
    assert await runner.is_awake(sessions, workspace_id=ws) is False
    async with sessions() as db:
        assert (await wsdb.get_runtime(db, ws)).service_instance is None
    # ... and the next call still goes through.
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).woke is True
    awake = await _live(sessions, ws)
    assert fake.running() == [awake]

    # The process inside died: the call script starts it again.
    fake.stop(awake)
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).status == 200
    assert fake.running() == [awake]

    # A newer platform skeleton replaces the running container at the next call; nothing is released.
    monkeypatch.setattr(runner, "skeleton_digest", lambda: "newer-skeleton")
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).woke is True
    assert fake.running() == [await _live(sessions, ws)] and awake in fake.discarded
    async with sessions() as db:
        assert [release.version for release in await runner.list_releases(db, ws)] == [1]

    log = await runner.read_log(sessions, workspace_id=ws)
    assert any(line.get("event") == "request" and line.get("endpoint") == "list_courses" for line in log)
    # The log is the platform's: it is still there with the service asleep, and each line is kept once.
    await runner.sleep(sessions, workspace_id=ws)
    kept = await runner.read_log(sessions, workspace_id=ws, limit=1000)
    assert [line["ts"] for line in kept] == sorted(line["ts"] for line in kept)
    requests = [line for line in kept if line["event"] == "request"]
    assert len({(line["ts"], line["endpoint"]) for line in requests}) == len(requests)
    assert any(line["endpoint"] == "add_course" and line["status"] == 201 and line["text"] == "POST /courses" for line in requests)


async def test_a_broken_release_never_takes_over_and_an_earlier_one_can_come_back(setup):
    fake, sessions, entity_id, ws = setup
    await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))

    for broken, says in (
        (service(2, handlers=HANDLERS + "\nraise RuntimeError('boom at import')\n"), "boom at import"),
        (service(2, handlers=HANDLERS + '\n@app.endpoint("extra", "GET", "/extra")\ndef extra(request):\n    return {}\n'),
         "registered but not declared: extra"),
    ):
        with pytest.raises(WorkspaceServiceError) as refused:
            await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=broken)
        # Stopped at rehearsal, on a copy, before anything started beside the running release.
        assert refused.value.code == "rehearsal_failed" and says in refused.value.log
        assert [step["name"] for step in refused.value.rehearsal["steps"]] == ["copy", "service starts"]
    # Why a release was refused stays readable afterwards, as the Workspace's own, marked as a rehearsal.
    kept = await runner.read_log(sessions, workspace_id=ws, limit=1000)
    assert any(line["event"] == "refused_to_start" and "extra" in (line["text"] or "") and line["run"] == "rehearsal"
               for line in kept)
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["version"] == 1
    assert fake.running() == [await _live(sessions, ws)]  # the rehearsal containers were put away

    # The same code again is the same release.
    assert (await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))).version == 1

    second = await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(2))
    assert second.version == 2
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["version"] == 2
    assert await runner.switch_to(sessions, workspace_id=ws, version=1) == 1
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["version"] == 1
    async with sessions() as db:
        assert [release.version for release in await runner.list_releases(db, ws)] == [2, 1]
    assert len(fake.running()) == 1


async def test_many_calls_to_a_sleeping_service_start_one_container(setup):
    fake, sessions, entity_id, ws = setup
    await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))
    await runner.sleep(sessions, workspace_id=ws)
    before = fake.admissions

    answers = await asyncio.gather(*(
        runner.call(sessions, workspace_id=ws, endpoint_name="list_courses") for _ in range(6)
    ))
    assert {answer.status for answer in answers} == {200}
    assert fake.admissions == before + 1 and len(fake.running()) == 1


async def test_without_its_own_pool_there_is_no_service(setup, monkeypatch):
    _, sessions, entity_id, ws = setup
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVICE_RUNNER_POOL", "")
    with pytest.raises(WorkspaceServiceError) as off:
        await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))
    assert off.value.code == "service_not_configured"

    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVICE_RUNNER_POOL", "workspace-services")
    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    monkeypatch.delenv("WORKSPACE_DATA_DATABASE_URL", raising=False)
    assert "cluster of its own" in runner.unavailable_reason()


async def test_removing_the_workspace_stops_its_service_and_forgets_its_releases(setup):
    fake, sessions, entity_id, ws = setup
    await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))
    async with sessions() as db:
        await runner.remove(db, workspace_id=ws)
        await db.commit()
        assert await runner.list_releases(db, ws) == []
    assert fake.running() == []
    assert WorkspaceServiceRelease.__tablename__ == "workspace_service_releases"


# ── What the Workspace's AI staff can do with it ──


async def _tool(handler, entity_id, workspace_id, **arguments):
    import json

    return json.loads(await handler(entity_id=entity_id, workspace_id=workspace_id, **arguments))


async def test_each_tool_reaches_only_the_endpoints_declared_with_its_effect(setup, db_session, monkeypatch):
    from packages.core import database
    from packages.core.ai.tools import workspace_service_tools as tools
    from packages.core.models.workspace import Workspace

    fake, sessions, entity_id, ws = setup
    monkeypatch.setattr(database, "async_session", sessions)
    db_session.add(Workspace(id=ws, entity_id=entity_id, name="Courses"))
    await db_session.commit()
    read, write, external = tools._workspace_service_read, tools._workspace_service_write, tools._workspace_service_external
    try:
        assert (await _tool(read, entity_id, ws))["error"]["code"] == "no_service"
        await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))

        listed = await _tool(read, entity_id, ws)
        assert {(entry["name"], entry["call_with"]) for entry in listed["endpoints"]} == {
            ("list_courses", "workspace_service_read"), ("add_course", "workspace_service_write"),
            ("course", "workspace_service_read"),
        }
        assert (await _tool(read, entity_id, ws, endpoint="list_courses"))["body"]["courses"][0]["title"] == "Pottery"
        assert (await _tool(read, entity_id, ws, endpoint="course", path_values={"title": "Pottery"}))["body"]["seats"] == 12

        # The read tool cannot reach a write endpoint, and the external tool cannot either.
        for handler in (read, external):
            refused = await _tool(handler, entity_id, ws, endpoint="add_course", body={"title": "X", "seats": 1})
            assert refused["error"]["code"] == "wrong_tool" and "workspace_service_write" in refused["error"]["message"]
        assert (await _tool(write, entity_id, ws, endpoint="list_courses"))["error"]["code"] == "wrong_tool"
        assert (await _tool(write, entity_id, ws))["error"]["code"] == "bad_arguments"

        # The same tool call, retried, changes nothing the second time.
        call = {"endpoint": "add_course", "body": {"title": "Baking", "seats": 8}, "_runtime_tool_call_id_from_context": "call-7"}
        first, again = await _tool(write, entity_id, ws, **call), await _tool(write, entity_id, ws, **call)
        assert first["status"] == again["status"] == 201 and first["body"] == again["body"]
        listed = (await _tool(read, entity_id, ws, endpoint="list_courses"))["body"]["courses"]
        assert [course["title"] for course in listed] == ["Pottery", "Baking"]

        assert (await _tool(read, generate_ulid(), ws, endpoint="list_courses"))["error"]["code"] == "missing_workspace_context"
    finally:
        await db_session.rollback()
        await db_session.delete(await db_session.get(Workspace, ws))
        await db_session.commit()


async def test_only_a_workspace_with_a_service_lends_its_tools_and_changes_ask_by_their_effect(setup, db_session):
    from packages.core.ai.runtime.approval_classifier import RuntimeToolEffect, classify_runtime_tool
    from packages.core.governance.action_effects import ACTION_EFFECTS
    from packages.core.models.workspace import Workspace
    from packages.core.services.workspace_runtime import _resolve_workspace_operation_tool_scope as scope

    fake, sessions, entity_id, ws = setup
    db_session.add(Workspace(id=ws, entity_id=entity_id, name="Courses"))
    await db_session.commit()

    async def tools(**overrides):
        arguments = {"workspace_id": ws, "agent_id": None, "agent_subscription_id": None, "is_master": True, "task": None}
        async with sessions() as db:
            return (await scope(db, **{**arguments, **overrides}))[0]

    try:
        assert await tools() == {"workspace_data_read", "workspace_data_write"}
        await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))
        assert await tools() == {"workspace_data_read", "workspace_data_write", "workspace_service_read",
                                 "workspace_service_write", "workspace_service_external"}
        assert await tools(allow_workspace_ledger_writes=False) == {"workspace_data_read", "workspace_service_read"}
        assert await tools(inherit_workspace_ledger_tools=False) == set()
    finally:
        await db_session.rollback()
        await db_session.delete(await db_session.get(Workspace, ws))
        await db_session.commit()

    assert classify_runtime_tool("workspace_service_read", {"endpoint": "list_courses"}).effect is RuntimeToolEffect.READ_ONLY
    write = classify_runtime_tool("workspace_service_write", {"endpoint": "add_course"})
    external = classify_runtime_tool("workspace_service_external", {"endpoint": "send_receipt"})
    assert write.action.action_key == "workspace.data.update"
    assert external.action.action_key == "workspace.service.external"
    assert ACTION_EFFECTS["workspace.service.external"].impact == "external"



# ── The routes people and coding tools use ──


async def test_routes_release_inspect_call_and_go_back(setup, client, db_session, monkeypatch):
    from sqlalchemy import select

    from packages.core import database
    from packages.core.models.audit import AuditLog
    from packages.core.models.workspace_runtime import WorkspaceRuntime
    from tests.test_workspace_database import _signed_in

    fake, sessions, _, provisioned = setup
    monkeypatch.setattr(database, "async_session", sessions)
    headers = await _signed_in(client, "servicebuilder")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Course sign-ups"})).json()["id"]
    base = f"/api/v1/workspaces/{ws}"
    try:
        assert (await client.get(f"{base}/service", headers=headers)).json()["version"] is None
        # Without its own database there is nothing for a service to run on.
        no_db = await client.post(f"{base}/service/releases", headers=headers, json={"service": service(1)})
        assert no_db.status_code == 409 and no_db.json()["detail"]["code"] == "no_database"

        await client.post(f"{base}/database", headers=headers)
        await client.post(f"{base}/database/migrations", headers=headers, json={"migrations": [{
            "version": 1, "name": "courses",
            "up_sql": "CREATE TABLE courses (id serial PRIMARY KEY, title text UNIQUE NOT NULL, seats integer NOT NULL)",
            "down_sql": "DROP TABLE courses"}]})

        bad = await client.post(f"{base}/service/releases", headers=headers, json={"service": {"files": {}}})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "bad_service"
        broken = await client.post(f"{base}/service/releases", headers=headers, json={
            "service": service(1, handlers=HANDLERS + "\nraise RuntimeError('boom at import')\n")})
        assert broken.status_code == 422 and broken.json()["detail"]["code"] == "rehearsal_failed"
        assert "boom at import" in broken.json()["detail"]["log"]

        made = await client.post(f"{base}/service/releases", headers=headers, json={"service": service(1), "note": "first"})
        assert made.status_code == 201, made.text
        state = made.json()
        assert (state["released"], state["version"], state["awake"]) == (1, 1, True)
        assert [endpoint["name"] for endpoint in state["endpoints"]] == ["list_courses", "add_course", "course"]

        called = await client.post(f"{base}/service/call", headers=headers, json={
            "endpoint": "add_course", "body": {"title": "Pottery", "seats": 12}})
        assert called.status_code == 200 and called.json()["status"] == 201
        listed = (await client.post(f"{base}/service/call", headers=headers, json={"endpoint": "list_courses"})).json()
        assert listed["body"]["courses"] == [{"title": "Pottery", "seats": 12}]
        assert any(line.get("endpoint") == "add_course" for line in
                   (await client.get(f"{base}/service/log", headers=headers)).json()["lines"])

        await client.post(f"{base}/service/releases", headers=headers, json={"service": service(2)})
        back = await client.post(f"{base}/service/switch", headers=headers, json={"version": 1})
        assert back.json()["version"] == 1 and [r["version"] for r in back.json()["releases"]] == [2, 1]
        assert (await client.post(f"{base}/service/sleep", headers=headers)).json()["awake"] is False

        outsider = await _signed_in(client, "serviceoutsider")
        assert (await client.get(f"{base}/service", headers=outsider)).status_code in {403, 404}
        assert (await client.post(f"{base}/service/call", headers=outsider, json={"endpoint": "list_courses"})).status_code in {403, 404}

        actions = sorted((await db_session.execute(select(AuditLog.action).where(
            AuditLog.resource_id == ws, AuditLog.action.like("workspace_database.service_%")))).scalars())
        assert actions == ["workspace_database.service_called", "workspace_database.service_called",
                           "workspace_database.service_released", "workspace_database.service_released",
                           "workspace_database.service_switched"]
    finally:
        for sandbox_id in fake.admitted:
            fake.stop(sandbox_id)
        await db_session.rollback()
        async with sessions() as db:
            if await db.scalar(select(WorkspaceRuntime.id).where(WorkspaceRuntime.workspace_id == ws)):
                await runner.remove(db, workspace_id=ws)
                await wsdb.drop(db, workspace_id=ws)
            await db.commit()



# ── Travelling in a Blueprint ──


async def test_a_blueprint_carries_the_service_and_its_upgrade_and_undo_switch_releases(setup, db_session, isolated_test_redis):
    from packages.core.blueprints import reconfigure
    from packages.core.blueprints.exporter import ExportContext, export_workspace
    from packages.core.blueprints.payload import PayloadError, validate_payload
    from packages.core.blueprints.upgrade import BlueprintUpgradePlanChangedError, BlueprintUpgradeRehearsalFailedError
    from tests.test_blueprint_reconfiguration import apply_reviewed, installed, payload, preview

    fake, sessions, _, _ = setup
    courses = {"version": 1, "name": "courses",
               "up_sql": "CREATE TABLE courses (id serial PRIMARY KEY, title text UNIQUE NOT NULL, seats integer NOT NULL)",
               "down_sql": "DROP TABLE courses"}

    # A service the platform could not trust never gets into a Blueprint.
    broken = payload()
    broken["recipe"]["service"] = {"files": {"handlers.py": ""}, "endpoints": [{**ENDPOINTS[1], "method": "GET"}]}
    with pytest.raises(PayloadError, match="only reads"):
        validate_payload(broken)

    original = payload()
    original["recipe"]["database_migrations"] = [courses]
    original["recipe"]["service"] = service(1)
    from packages.core.blueprints.installer import InstallMode, install_blueprint
    from packages.core.models.workspace import Workspace

    from sqlalchemy import select

    from packages.core.blueprints.installer import InstallRehearsalFailedError
    from packages.core.models.workspace_runtime import WorkspaceRehearsal, WorkspaceRuntime

    async def copies():
        async with sessions() as db:
            return set((await db.execute(select(WorkspaceRuntime.workspace_id)
                                         .where(WorkspaceRuntime.rehearsal_of.is_not(None)))).scalars())

    copies_before = await copies()

    # A Blueprint whose service fails on an empty database installs nothing, in either mode.
    unfit = dict(original, recipe={**original["recipe"], "service": with_scenarios(
        service(1), {"name": "has a course", "endpoint": "course", "path_values": {"title": "Pottery"},
                     "expect_status": 200, "on_install": True},
    )})
    # A check written against real rows is not run on the empty database: the install goes through.
    needs_rows = dict(original, recipe={**original["recipe"], "service": with_scenarios(
        service(1), {"name": "has a course", "endpoint": "course", "path_values": {"title": "Pottery"},
                     "expect_status": 200},
    )})
    tried = await install_blueprint(db_session, entity_id=generate_ulid(), payload=needs_rows,
                                    mode=InstallMode.SIMULATE, blueprint_id="builtin:upgrade-test")
    kept = (await db_session.execute(select(WorkspaceRehearsal).where(
        WorkspaceRehearsal.workspace_id == tried.workspace_id))).scalar_one()
    assert kept.passed and [step["name"] for step in kept.steps] == [
        "empty database", "structure changes", "service starts", "other scenarios"]
    await db_session.rollback()
    for mode in (InstallMode.SIMULATE, InstallMode.LIVE):
        with pytest.raises(InstallRehearsalFailedError, match="has a course") as refused:
            await install_blueprint(db_session, entity_id=generate_ulid(), payload=unfit, mode=mode,
                                    blueprint_id="builtin:upgrade-test")
        await db_session.rollback()
        assert [step["name"] for step in refused.value.rehearsal["steps"]] == [
            "empty database", "structure changes", "service starts", "scenario: has a course"]
    # Its scratch databases are gone.
    assert await copies() <= copies_before
    assert len(fake.discarded) == fake.admissions == 3

    first = await install_blueprint(db_session, entity_id=generate_ulid(), payload=original,
                                    mode=InstallMode.LIVE, blueprint_id="builtin:upgrade-test")
    await db_session.commit()
    workspace = await db_session.get(Workspace, first.workspace_id)
    ws = workspace.id
    try:
        # Rehearsed in a container of its own, then installed asleep: the Workspace's service has not started.
        assert len(fake.discarded) == fake.admissions == 4
        async with sessions() as db:
            runtime = await wsdb.get_runtime(db, ws)
            assert (runtime.service_version, runtime.service_instance) == (1, None)
            kept = (await db.execute(select(WorkspaceRehearsal).where(WorkspaceRehearsal.workspace_id == ws))).scalars().all()
            assert [(r.cause, r.passed) for r in kept] == [("blueprint_install", True)]
        woke = await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")
        assert (woke.status, woke.woke, woke.body["version"]) == (200, True, 1)

        exported = await export_workspace(db_session, ws, title="Courses",
                                          context=ExportContext(include_embedded_agents=True, include_embedded_skills=True))
        assert exported["recipe"]["service"] == parse_service_dict(service(1))
        assert exported["recipe"]["database_migrations"] == [courses]

        # A new version of the Blueprint brings a new release of the service.
        source = dict(original, recipe={**original["recipe"], "service": service(2)})
        reviewed = await preview(db_session, workspace, source)
        item = next(item for item in reviewed["items"] if item["key"] == "service_code")
        assert item["action"] == "update" and item["changes"] == ["code changed: handlers.py"]
        result = await apply_reviewed(db_session, workspace, source, reviewed)
        await db_session.commit()
        assert {"kind": "service", "name": "Service code", "key": "service_code"} in result["updated"]
        assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["version"] == 2
        assert all(item["action"] == "unchanged" for item in (await preview(db_session, workspace, source))["items"])
        assert (await preview(db_session, workspace, source))["restore_point"]["service"] == {"before": 1, "after": 2}

        # Undo brings release 1 back; the next call runs it.
        undo = await reconfigure.revert(db_session, workspace=workspace, by_user_id=None, actor=None)
        await db_session.commit()
        assert {"kind": "service", "name": "Service code", "key": "service_code"} in undo["reverted"]
        assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["version"] == 1

        # Released again after an upgrade: undo refuses instead of guessing.
        await apply_reviewed(db_session, workspace, source)
        await db_session.commit()
        await runner.deploy(sessions, workspace_id=ws, entity_id=workspace.entity_id, raw_spec=service(3))
        with pytest.raises(BlueprintUpgradePlanChangedError, match="released again"):
            await reconfigure.revert(db_session, workspace=workspace, by_user_id=None, actor=None)
        await db_session.rollback()
        await db_session.refresh(workspace)

        # A version whose service fails on a copy of the data is not applied at all.
        failing = dict(original, recipe={**original["recipe"], "service": with_scenarios(
            service(4), {"name": "reports version 99", "endpoint": "list_courses", "expect_status": 200,
                         "expect_body": {"version": 99}},
        )})
        with pytest.raises(BlueprintUpgradeRehearsalFailedError, match="reports version 99"):
            await apply_reviewed(db_session, workspace, failing)
        await db_session.rollback()
        assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["version"] == 3
        from packages.core.services.workspace_runtime_rehearsal import list_rehearsals

        async with sessions() as db:
            latest = (await list_rehearsals(db, ws))[0]
            assert (latest.cause, latest.passed) == ("blueprint_upgrade", False)
    finally:
        await db_session.rollback()
        async with sessions() as db:
            await runner.remove(db, workspace_id=ws)
            await wsdb.drop(db, workspace_id=ws)
            await db.commit()


def parse_service_dict(raw):
    from packages.core.workspace_service.spec import parse_service_spec

    return parse_service_spec(raw).as_dict()



async def test_log_lines_are_kept_seven_days_and_go_with_the_workspace(setup, db_session):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import func, select

    from packages.core.models.workspace_runtime import WorkspaceServiceLog

    fake, sessions, entity_id, ws = setup
    await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))
    await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")
    async with sessions() as db:
        db.add(WorkspaceServiceLog(entity_id=entity_id, workspace_id=ws, version=1, event="print", text="old",
                                   at=datetime.now(timezone.utc) - timedelta(days=8)))
        await db.commit()
        before = await db.scalar(select(func.count()).select_from(WorkspaceServiceLog).where(WorkspaceServiceLog.workspace_id == ws))
        assert await runner.prune_logs(db) >= 1
        await db.commit()
        after = await db.scalar(select(func.count()).select_from(WorkspaceServiceLog).where(WorkspaceServiceLog.workspace_id == ws))
        assert after == before - 1 and after > 0
        await runner.remove(db, workspace_id=ws)
        await db.commit()
        assert await db.scalar(select(func.count()).select_from(WorkspaceServiceLog).where(WorkspaceServiceLog.workspace_id == ws)) == 0



# ── Rehearsal on a copy of the data ──


def with_scenarios(spec, *scenarios):
    return {**spec, "scenarios": list(scenarios)}


async def test_a_copy_has_the_workspaces_structure_and_rows_and_is_its_own(setup, db_session):
    fake, sessions, entity_id, ws = setup
    async with sessions() as db:
        await wsdb.apply_migrations(db, workspace_id=ws, migrations=[
            wsdb.Migration(1, "courses", "CREATE TABLE courses (id serial PRIMARY KEY, title text UNIQUE NOT NULL, seats integer NOT NULL)",
                           "DROP TABLE courses"),
            wsdb.Migration(2, "signups", "CREATE TABLE signups (id serial PRIMARY KEY, course_id integer NOT NULL REFERENCES courses(id), email text)",
                           "DROP TABLE signups"),
        ])
        await wsdb.write(db, workspace_id=ws, sql="INSERT INTO signups (course_id, email) VALUES (1, 'a@example.com')")
        await db.commit()
        copy_id, with_rows = await wsdb.make_copy(db, workspace_id=ws)
        await db.commit()
    try:
        assert with_rows is True
        async with sessions() as db:
            assert [t["name"] for t in await wsdb.list_tables(db, workspace_id=copy_id)] == ["courses", "signups"]
            assert (await wsdb.read(db, workspace_id=copy_id, sql="SELECT title FROM courses"))["rows"] == [["Pottery"]]
            # New rows in the copy get fresh ids, and never reach the Workspace.
            made = await wsdb.write(db, workspace_id=copy_id, sql="INSERT INTO courses (title, seats) VALUES ('Baking', 3) RETURNING id")
            assert made["rows"] == [[2]]
            assert (await wsdb.read(db, workspace_id=ws, sql="SELECT count(*) FROM courses"))["rows"] == [[1]]
            assert (await wsdb.get_runtime(db, copy_id)).rehearsal_of == ws
    finally:
        async with sessions() as db:
            await wsdb.drop(db, workspace_id=copy_id)
            await db.commit()


async def test_a_copy_too_large_for_its_rows_keeps_only_the_structure(setup, monkeypatch):
    fake, sessions, entity_id, ws = setup
    monkeypatch.setattr(wsdb, "COPY_ROWS_MAX_BYTES", 0)
    async with sessions() as db:
        copy_id, with_rows = await wsdb.make_copy(db, workspace_id=ws)
        await db.commit()
        try:
            assert with_rows is False
            assert (await wsdb.read(db, workspace_id=copy_id, sql="SELECT count(*) FROM courses"))["rows"] == [[0]]
        finally:
            await wsdb.drop(db, workspace_id=copy_id)
            await db.commit()


async def test_a_release_whose_scenarios_fail_never_reaches_the_workspace(setup):
    from packages.core.services.workspace_runtime_rehearsal import list_rehearsals

    fake, sessions, entity_id, ws = setup
    first = with_scenarios(
        service(1),
        {"name": "a new course can be added", "endpoint": "add_course", "body": {"title": "Baking", "seats": 8},
         "expect_status": 201},
        {"name": "the existing course is there", "endpoint": "course", "path_values": {"title": "Pottery"},
         "expect_status": 200, "expect_body": {"seats": 12}},
    )
    assert (await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=first)).version == 1
    # The scenario's write happened on the copy only.
    listed = (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["courses"]
    assert [course["title"] for course in listed] == ["Pottery"]

    wrong = with_scenarios(service(2), {"name": "pottery has 99 seats", "endpoint": "course",
                                        "path_values": {"title": "Pottery"}, "expect_status": 200,
                                        "expect_body": {"seats": 99}})
    with pytest.raises(WorkspaceServiceError) as refused:
        await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=wrong)
    assert refused.value.code == "rehearsal_failed"
    assert "pottery has 99 seats" in refused.value.message and "expected 99" in refused.value.message
    assert (await runner.call(sessions, workspace_id=ws, endpoint_name="list_courses")).body["version"] == 1

    async with sessions() as db:
        rehearsals = await list_rehearsals(db, ws)
        assert [(r.cause, r.passed, r.with_data) for r in rehearsals] == [
            ("service_release", False, True), ("service_release", True, True)]
        # No copy is left behind.
        from sqlalchemy import select

        from packages.core.models.workspace_runtime import WorkspaceRuntime

        assert (await db.execute(select(WorkspaceRuntime.id).where(WorkspaceRuntime.rehearsal_of == ws))).first() is None
    assert len(fake.running()) == 1


async def test_a_structure_change_that_breaks_the_running_service_is_stopped_at_rehearsal(setup, client, db_session, monkeypatch):
    from packages.core import database
    from tests.test_workspace_database import _signed_in

    fake, sessions, _, _ = setup
    monkeypatch.setattr(database, "async_session", sessions)
    headers = await _signed_in(client, "rehearsalbuilder")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Courses"})).json()["id"]
    base = f"/api/v1/workspaces/{ws}"
    courses = {"version": 1, "name": "courses",
               "up_sql": "CREATE TABLE courses (id serial PRIMARY KEY, title text UNIQUE NOT NULL, seats integer NOT NULL)",
               "down_sql": "DROP TABLE courses"}
    try:
        await client.post(f"{base}/database", headers=headers)
        assert (await client.post(f"{base}/database/migrations", headers=headers, json={"migrations": [courses]})).status_code == 200
        await client.post(f"{base}/service/call", headers=headers, json={"endpoint": "x"})  # no service yet: harmless
        spec = with_scenarios(service(1), {"name": "courses list", "endpoint": "list_courses", "expect_status": 200})
        assert (await client.post(f"{base}/service/releases", headers=headers, json={"service": spec})).status_code == 201
        await client.post(f"{base}/service/call", headers=headers, json={"endpoint": "add_course",
                                                                       "body": {"title": "Pottery", "seats": 12}})

        # Renaming a column the service reads: the structure change itself is fine, the service is not.
        rename = {"version": 2, "name": "rename seats", "up_sql": "ALTER TABLE courses RENAME COLUMN seats TO places",
                  "down_sql": "ALTER TABLE courses RENAME COLUMN places TO seats"}
        refused = await client.post(f"{base}/database/migrations", headers=headers, json={"migrations": [courses, rename]})
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "rehearsal_failed" and "courses list" in detail["message"]
        assert [step["name"] for step in detail["rehearsal"]["steps"]] == ["copy", "structure changes", "service starts", "scenario: courses list"]
        # The Workspace is as it was: old structure, old rows, service still answering.
        state = (await client.get(f"{base}/database", headers=headers)).json()
        assert state["schema_version"] == 1 and [c["name"] for c in state["tables"][0]["columns"]] == ["id", "title", "seats"]
        assert (await client.post(f"{base}/service/call", headers=headers, json={"endpoint": "list_courses"})).json()["body"]["courses"] == [
            {"title": "Pottery", "seats": 12}]

        # A change that does not break it goes through.
        note = {"version": 2, "name": "add note", "up_sql": "ALTER TABLE courses ADD COLUMN note text",
                "down_sql": "ALTER TABLE courses DROP COLUMN note"}
        assert (await client.post(f"{base}/database/migrations", headers=headers, json={"migrations": [courses, note]})).json()["applied"] == [2]
    finally:
        for sandbox_id in fake.admitted:
            fake.stop(sandbox_id)
        await db_session.rollback()
        async with sessions() as db:
            await runner.remove(db, workspace_id=ws)
            await wsdb.drop(db, workspace_id=ws)
            await db.commit()



async def test_a_service_without_scenarios_is_still_guarded_by_replaying_its_real_reads(setup):
    from packages.core.services.workspace_runtime_rehearsal import rehearse

    fake, sessions, entity_id, ws = setup
    await runner.deploy(sessions, workspace_id=ws, entity_id=entity_id, raw_spec=service(1))  # no scenarios
    await runner.call(sessions, workspace_id=ws, endpoint_name="course", params={"title": "Pottery"})
    await runner.call(sessions, workspace_id=ws, endpoint_name="course", params={"title": "Nope"})  # 404: not replayed
    await runner.call(sessions, workspace_id=ws, endpoint_name="add_course", body={"title": "Baking", "seats": 8})  # not a read

    courses = wsdb.Migration(1, "courses", "CREATE TABLE courses (id serial PRIMARY KEY, title text UNIQUE NOT NULL, seats integer NOT NULL)",
                             "DROP TABLE courses")
    rename = wsdb.Migration(2, "rename seats", "ALTER TABLE courses RENAME COLUMN seats TO places",
                            "ALTER TABLE courses RENAME COLUMN places TO seats")
    report = await rehearse(sessions, workspace_id=ws, cause="structure_change", migrations=[courses, rename])
    assert report.passed is False
    replays = [step for step in report.steps if step["name"].startswith("replay: ")]
    assert replays and replays[-1]["ok"] is False and "answered 500" in replays[-1]["detail"]
    assert all("Nope" not in step["name"] for step in replays)
    # What the copy's service said is kept with the Workspace's log, marked as a rehearsal, and is never replayed itself.
    kept = await runner.read_log(sessions, workspace_id=ws, limit=1000)
    assert any(line["run"] == "rehearsal" and line["event"] == "request" and line["status"] == 500 for line in kept)

    note = wsdb.Migration(2, "add note", "ALTER TABLE courses ADD COLUMN note text", "ALTER TABLE courses DROP COLUMN note")
    passed = await rehearse(sessions, workspace_id=ws, cause="structure_change", migrations=[courses, note])
    assert passed.passed is True and [s["name"] for s in passed.steps if s["name"].startswith("replay")] == [
        "replay: GET /courses/Pottery"]
    async with sessions() as db:
        assert (await wsdb.get_runtime(db, ws)).schema_version == 1  # rehearsals never touch the Workspace


# ── Deploying from a repository ──


async def test_a_workspace_key_checks_deploys_and_is_stopped_by_a_failing_rehearsal(setup, client, db_session, monkeypatch):
    """CI with a key for one Workspace: check a file, deploy it, and a version that would break is not applied."""
    import json

    from sqlalchemy import select

    from apps.api.mcp import transfers
    from packages.core import database
    from packages.core.models.workspace_runtime import WorkspaceRuntime
    from tests.test_mcp_endpoint import _call
    from tests.test_workspace_database import _signed_in

    fake, sessions, _, _ = setup
    monkeypatch.setattr(database, "async_session", sessions)
    headers = await _signed_in(client, "deployer")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Course sign-ups"})).json()["id"]
    base = f"/api/v1/workspaces/{ws}"
    courses = {"version": 1, "name": "courses",
               "up_sql": "CREATE TABLE courses (id serial PRIMARY KEY, title text UNIQUE NOT NULL, seats integer NOT NULL)",
               "down_sql": "DROP TABLE courses"}
    try:
        assert (await client.post(f"{base}/database", headers=headers)).status_code == 201
        exported = await client.post(f"{base}/export-blueprint-payload", headers=headers, json={})
        assert exported.status_code == 200, exported.text
        source = exported.json()
        source["recipe"]["database_migrations"] = [courses]
        source["recipe"]["service"] = with_scenarios(service(1), {
            "name": "a course can be added", "endpoint": "add_course",
            "body": {"title": "Pottery", "seats": 12}, "expect_status": 201})
        key = (await client.post("/api/v1/oauth/personal-tokens", headers=headers,
                                 json={"name": "CI", "workspace_id": ws})).json()["token"]

        async def upload(payload):
            slot = await transfers.create(kind=transfers.UPLOAD, user_id=me["id"], entity_id=me["entity_id"],
                                          filename="blueprint.json", content_type="application/json")
            await transfers.store_upload(slot, json.dumps(payload).encode(), "application/json")
            return slot.id

        # Checking writes nothing: the release it would be, and a passing rehearsal on a copy.
        result, checked = await _call(client, "deploy_workspace", {
            "workspace_id": ws, "upload_id": await upload(source), "check_only": True, "adopt": True}, token=key)
        assert not result["isError"], checked
        assert checked["check_only"] is True and checked["rehearsal"]["passed"] is True
        assert (await client.get(f"{base}/database", headers=headers)).json()["schema_version"] == 0

        result, deployed = await _call(client, "deploy_workspace", {
            "workspace_id": ws, "upload_id": await upload(source), "adopt": True, "release_notes": "first"}, token=key)
        assert not result["isError"], deployed
        assert deployed["deployed"] is True
        assert (await client.get(f"{base}/database", headers=headers)).json()["schema_version"] == 1
        assert (await client.get(f"{base}/service", headers=headers)).json()["version"] == 1
        called = await client.post(f"{base}/service/call", headers=headers, json={"endpoint": "list_courses"})
        assert called.json()["body"]["courses"] == []  # the scenario's write stayed on the copy

        # A version whose scenario fails is published but not applied, and the result says where it stopped.
        source["recipe"]["service"] = with_scenarios(service(2), {
            "name": "reports version 99", "endpoint": "list_courses", "expect_status": 200,
            "expect_body": {"version": 99}})
        result, text = await _call(client, "deploy_workspace", {
            "workspace_id": ws, "upload_id": await upload(source)}, token=key)
        assert result["isError"]
        stopped = json.loads(text)
        assert (stopped["deployed"], stopped["stage"], stopped["status"]) == (False, "apply", 422)
        assert stopped["error"]["code"] == "rehearsal_failed" and "reports version 99" in stopped["error"]["message"]
        assert (await client.get(f"{base}/service", headers=headers)).json()["version"] == 1
    finally:
        for sandbox_id in fake.admitted:
            fake.stop(sandbox_id)
        await db_session.rollback()
        async with sessions() as db:
            if await db.scalar(select(WorkspaceRuntime.id).where(WorkspaceRuntime.workspace_id == ws)):
                await runner.remove(db, workspace_id=ws)
                await wsdb.drop(db, workspace_id=ws)
            await db.commit()



# ── No network: only its database and the domains it declared ──


async def test_a_service_container_has_no_network_only_its_database_and_declared_domains(db_session, monkeypatch):
    from packages.core.services.sandbox_isolation import resolve_isolation_ref
    from packages.core.workspace_service.spec import ServiceSpecError, parse_service_spec

    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVICE_CHANNELS", True)
    spec = parse_service_spec({**service(1), "outbound": ["API.Stripe.com", "*.feishu.cn"]})
    assert spec.as_dict()["outbound"] == ["*.feishu.cn", "api.stripe.com"]
    assert "outbound" not in parse_service_spec(service(1)).as_dict()  # older services read back unchanged
    for bad in ("10.0.0.1", "db.internal", "localhost", "x.com:443"):
        with pytest.raises(ServiceSpecError, match="outbound"):
            parse_service_spec({**service(1), "outbound": [bad]})

    bundle = runner._bundle("ws1", spec)
    assert bundle.isolation_key.startswith("workspace-channels:")
    created_with = await resolve_isolation_ref(bundle.isolation_ref)
    assert created_with == {"channels": {"database": True, "outbound": ["*.feishu.cn", "api.stripe.com"]}}

    entity_id, ws = generate_ulid(), generate_ulid()
    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await db_session.commit()
    try:
        url = (await runner._environment(db_session, ws))["DATABASE_URL"]
        assert "@127.0.0.1:5432/" in url  # its database channel, whatever the real address is
        # A runner that cannot isolate it refuses with a reason; no networked container instead.
        async def outdated(**_):
            from packages.core.services.sandbox_session_service import SandboxSessionError
            return SandboxSessionError.of("create_failed", "refused", cause="runner_outdated")
        monkeypatch.setattr(runner, "admit_sandbox", outdated)
        with pytest.raises(runner.WorkspaceServiceError, match="cannot isolate"):
            await runner._admit(entity_id=entity_id, workspace_id=ws, spec=spec, version=1)
    finally:
        await wsdb.drop(db_session, workspace_id=ws)
        await db_session.commit()

    before = parse_service_spec(service(1))
    assert runner.describe_change(before, spec)[-1] == "outbound domains added: *.feishu.cn, api.stripe.com"
