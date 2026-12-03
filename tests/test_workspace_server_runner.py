"""A Workspace's independent server: releases rehearsed on a copy of the data, the one in use, requests.

The runner is a fake (calls recorded, answers scripted); the Workspace's
database and its rehearsal copies are real.
"""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from packages.core.models.base import generate_ulid
from packages.core.models.workspace import Workspace
from packages.core.models.workspace_runtime import WorkspaceRehearsal, WorkspaceRuntime, WorkspaceServer, WorkspaceServerBuild
from packages.core.services import workspace_database as wsdb
from packages.core.services import workspace_server_runner as server
from packages.core.services.sandbox_sdk.exceptions import SandboxError

pytestmark = pytest.mark.asyncio


class FakeRunner:
    def __init__(self):
        self.calls: list[tuple] = []
        self.running: dict[str, dict] = {}
        self.migration_exit = 0
        self.fail_start: set[str] = set()  # images that never get healthy
        self.answers: dict[str, httpx.Response] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def run_server_command(self, run_id, *, image, command, env=None, outbound=None, database=False, timeout=600):
        self.calls.append(("run", run_id, image, command, (env or {}).get("DATABASE_URL", "")))
        return {"exit_code": self.migration_exit, "output": "migrated\n" if not self.migration_exit else "relation exists\n"}

    async def start_server(self, server_id, *, image, port, env, outbound, database, health_path, memory, cpus,
                           model_token=""):
        self.calls.append(("start", server_id, image, env.get("DATABASE_URL", ""), env.get("STRIPE_KEY")))
        if image in self.fail_start:
            raise SandboxError("The server did not answer on PORT (8080)", 500, code="server_unhealthy",
                               body={"log": "Error: listen EADDRINUSE"})
        self.running[server_id] = {"image": image}
        return {"status": "running"}

    async def stop_server(self, server_id):
        self.calls.append(("stop", server_id))
        self.running.pop(server_id, None)
        return {"status": "stopped"}

    async def server_request(self, server_id, method, path, *, headers=None, content=b"", timeout=300):
        self.calls.append(("request", server_id, method, path))
        if server_id not in self.running:
            return httpx.Response(404, json={"code": "server_not_found", "detail": "No such server"})
        return self.answers.get(path) or httpx.Response(200, json={"ok": True, "image": self.running[server_id]["image"]})

    open_server_request = server_request

    async def server_logs(self, server_id, *, tail=200):
        return "listening\n"

    async def collect_server_usage(self):
        usage, self.usage = getattr(self, "usage", {}), {}
        return usage

    def kinds(self):
        return [call[0] for call in self.calls]


@pytest_asyncio.fixture
async def setup(db_session, monkeypatch):
    from packages.core import database

    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)
    fake = FakeRunner()
    monkeypatch.setattr(server, "_client", lambda base_url, timeout=300: fake)

    async def runner_url(db):
        return "http://runner:8000"

    monkeypatch.setattr(server, "_runner_url", runner_url)
    entity_id, ws = generate_ulid(), generate_ulid()
    db_session.add(Workspace(id=ws, entity_id=entity_id, name="Shop"))
    await db_session.commit()
    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await db_session.commit()
    yield fake, sessions, entity_id, ws
    await db_session.rollback()
    async with sessions() as db:
        await wsdb.drop(db, workspace_id=ws)
        await db.commit()


async def _build(sessions, entity_id, ws, *, image="manor-servers/e/w:b1", status="succeeded") -> str:
    async with sessions() as db:
        row = WorkspaceServerBuild(entity_id=entity_id, workspace_id=ws, source={"kind": "github", "repo": "acme/app"},
                                   status=status, image={"ref": image, "size_bytes": 1} if status == "succeeded" else None)
        db.add(row)
        await db.commit()
        return row.id


def test_release_settings_are_checked():
    good = server.parse_settings({"port": 3000, "outbound": ["API.stripe.com"], "migrate_command": "npm run migrate",
                                  "scenarios": [{"name": "up", "path": "/health", "expect_status": 200}]})
    assert good["outbound"] == ["api.stripe.com"] and good["scenarios"][0]["method"] == "GET"
    for bad in ({"port": 0}, {"health_path": "health"}, {"outbound": ["10.0.0.1"]}, {"migrate_command": " "},
                {"scenarios": [{"name": "x", "path": "y", "expect_status": 200}]}, {"memory": "lots"}, {"cpus": 9}):
        with pytest.raises(server.ServerError) as refused:
            server.parse_settings(bad)
        assert refused.value.code == "bad_settings", bad


async def test_environment_values_are_kept_encrypted_and_only_names_shown(setup, db_session):
    _, sessions, entity_id, ws = setup
    names = await server.set_env(db_session, entity_id=entity_id, workspace_id=ws,
                                 values={"STRIPE_KEY": "sk_test_secret", "MODE": "live"})
    await db_session.commit()
    assert names == ["MODE", "STRIPE_KEY"]
    row = (await db_session.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == ws))).scalar_one()
    assert "sk_test_secret" not in (row.credential_ref or "") and server._lease_env(row)["STRIPE_KEY"] == "sk_test_secret"
    assert await server.set_env(db_session, entity_id=entity_id, workspace_id=ws, values={"MODE": None}) == ["STRIPE_KEY"]
    for bad in ("DATABASE_URL", "PORT", "lower", "HTTPS_PROXY"):
        with pytest.raises(server.ServerError) as refused:
            await server.set_env(db_session, entity_id=entity_id, workspace_id=ws, values={bad: "x"})
        assert refused.value.code == "bad_env"
    await db_session.commit()


async def test_a_release_is_rehearsed_on_a_copy_then_takes_over_beside_the_old_one(setup, db_session):
    fake, sessions, entity_id, ws = setup
    await server.set_env(db_session, entity_id=entity_id, workspace_id=ws, values={"STRIPE_KEY": "sk_test_1"})
    await db_session.commit()
    settings = {"migrate_command": "npm run migrate", "outbound": ["api.stripe.com"],
                "scenarios": [{"name": "up", "path": "/health", "expect_status": 200, "expect_body": {"ok": True}}]}
    first = await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                                 build_id=await _build(sessions, entity_id, ws), raw_settings=settings, user_id="u1")
    assert first.version == 1
    runtime = await wsdb.get_runtime(db_session, ws)
    # Rehearsal: migration and start on the copy (its own schema), the scenario, the copy's server stopped.
    rehearsal_run, rehearsal_start = fake.calls[0], fake.calls[1]
    assert rehearsal_run[0] == "run" and runtime.schema_name not in rehearsal_run[4] and "@127.0.0.1:5432/" in rehearsal_run[4]
    assert rehearsal_start[0] == "start" and rehearsal_start[1].startswith("rh-") and rehearsal_start[4] == "sk_test_1"
    # Then the live migration and the live start, on the Workspace's own database.
    live_run = next(call for call in fake.calls if call[0] == "run" and call[1].startswith("mig-"))
    assert live_run[1] == f"mig-{ws.lower()}-v1"
    assert fake.running == {f"ws-{ws.lower()}-v1": {"image": "manor-servers/e/w:b1"}}
    rehearsal = (await db_session.execute(select(WorkspaceRehearsal).where(
        WorkspaceRehearsal.workspace_id == ws, WorkspaceRehearsal.cause == "server_release"))).scalar_one()
    assert rehearsal.passed and [s["name"] for s in rehearsal.steps] == ["copy", "migration", "server starts", "scenario: up"]
    assert not (await db_session.execute(select(WorkspaceRuntime).where(WorkspaceRuntime.rehearsal_of.is_not(None),
                                                                        WorkspaceRuntime.entity_id == entity_id))).first()

    # Version 2 starts beside version 1, which stops only once 2 is up.
    fake.calls.clear()
    await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                         build_id=await _build(sessions, entity_id, ws, image="manor-servers/e/w:b2"), raw_settings={})
    live = [call for call in fake.calls if call[0] in ("start", "stop") and not call[1].startswith("rh-")]
    assert live == [("start", f"ws-{ws.lower()}-v2", "manor-servers/e/w:b2", live[0][3], "sk_test_1"),
                    ("stop", f"ws-{ws.lower()}-v1")]
    state = await server.state(db_session, ws)
    assert state["version"] == 2 and [r["version"] for r in state["releases"]] == [2, 1]
    # A new build released with nothing said keeps how the server runs: its outbound hosts, scenarios, migration.
    kept = state["releases"][0]["settings"]
    assert (kept["outbound"], kept["migrate_command"], [c["name"] for c in kept["scenarios"]]) == (
        ["api.stripe.com"], "npm run migrate", ["up"])

    # Back to 1, without migrating again.
    fake.calls.clear()
    await server.switch_to(sessions, entity_id=entity_id, workspace_id=ws, version=1)
    assert "run" not in fake.kinds() and fake.running == {f"ws-{ws.lower()}-v1": {"image": "manor-servers/e/w:b1"}}


async def test_a_release_that_fails_its_rehearsal_changes_nothing_and_names_the_step(setup, db_session):
    fake, sessions, entity_id, ws = setup
    await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                         build_id=await _build(sessions, entity_id, ws), raw_settings={})
    in_use = dict(fake.running)
    cases = [
        ({"migrate_command": "npm run migrate"}, "manor-servers/e/w:m", "migration", "exited 3"),
        ({}, "manor-servers/e/w:dead", "server starts", "did not answer"),
        ({"scenarios": [{"name": "orders", "path": "/orders", "expect_status": 200}]}, "manor-servers/e/w:s",
         "scenario: orders", "answered 500"),
    ]
    fake.fail_start.add("manor-servers/e/w:dead")
    fake.answers["/orders"] = httpx.Response(500, json={"error": "boom"})
    for raw, image, step, detail in cases:
        fake.migration_exit = 3 if step == "migration" else 0
        with pytest.raises(server.ServerError) as refused:
            await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                                 build_id=await _build(sessions, entity_id, ws, image=image), raw_settings=raw)
        assert refused.value.code == "rehearsal_failed" and step in refused.value.message
        failed = next(s for s in refused.value.rehearsal["steps"] if not s["ok"])
        assert failed["name"] == step and detail in failed["detail"]
        assert fake.running == in_use  # the version in use keeps serving
    assert (await server.state(db_session, ws))["version"] == 1
    with pytest.raises(server.ServerError) as refused:
        await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                             build_id=await _build(sessions, entity_id, ws, status="failed"), raw_settings={})
    assert refused.value.code == "build_not_ready"


async def test_a_failed_live_migration_keeps_the_version_in_use_serving(setup, db_session, monkeypatch):
    fake, sessions, entity_id, ws = setup
    await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                         build_id=await _build(sessions, entity_id, ws), raw_settings={})
    real_run = fake.run_server_command

    async def live_fails(run_id, **kw):
        result = await real_run(run_id, **kw)
        return {**result, "exit_code": 1, "output": "lock timeout"} if run_id.startswith("mig-") else result

    monkeypatch.setattr(fake, "run_server_command", live_fails)
    with pytest.raises(server.ServerError) as refused:
        await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                             build_id=await _build(sessions, entity_id, ws, image="manor-servers/e/w:b9"),
                             raw_settings={"migrate_command": "npm run migrate"})
    assert refused.value.code == "migration_failed" and "lock timeout" in refused.value.log
    assert (await server.state(db_session, ws))["version"] == 1 and f"ws-{ws.lower()}-v1" in fake.running


async def test_a_request_wakes_a_sleeping_server_even_after_its_machine_restarted(setup, db_session):
    fake, sessions, entity_id, ws = setup
    with pytest.raises(server.ServerError) as refused:
        await server.request(sessions, entity_id=entity_id, workspace_id=ws, method="GET", path="/")
    assert refused.value.code == "no_server"
    await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                         build_id=await _build(sessions, entity_id, ws), raw_settings={})
    await server.sleep(sessions, workspace_id=ws)
    assert fake.running == {} and not (await server.state(db_session, ws))["awake"]
    answer = await server.request(sessions, entity_id=entity_id, workspace_id=ws, method="GET", path="/")
    assert answer.status_code == 200 and (await server.state(db_session, ws))["awake"]
    fake.running.clear()  # the machine restarted: it no longer knows the server
    answer = await server.request(sessions, entity_id=entity_id, workspace_id=ws, method="GET", path="/")
    assert answer.status_code == 200 and fake.kinds()[-3:] == ["request", "start", "request"]


async def test_environment_that_can_no_longer_be_read_is_named_and_can_be_set_again(setup, db_session, monkeypatch):
    """A changed encryption key must not leave the server unable to wake with an unexplained error."""
    fake, sessions, entity_id, ws = setup
    await server.release(sessions, entity_id=entity_id, workspace_id=ws,
                         build_id=await _build(sessions, entity_id, ws), raw_settings={})
    await server.set_env(db_session, entity_id=entity_id, workspace_id=ws, values={"STRIPE_KEY": "sk_test_1"})
    await db_session.commit()
    await server.sleep(sessions, workspace_id=ws)
    from packages.core.credentials import get_credential_service
    from packages.core.credentials.base import CredentialDecryptError

    service = get_credential_service()
    real_lease = service.lease_server_env

    def key_changed(row, **kwargs):
        raise CredentialDecryptError("context mismatch")

    monkeypatch.setattr(service, "lease_server_env", key_changed)
    with pytest.raises(server.ServerError) as refused:
        await server.request(sessions, entity_id=entity_id, workspace_id=ws, method="GET", path="/")
    assert refused.value.code == "env_unreadable" and "STRIPE_KEY" in refused.value.message
    assert await server.set_env(db_session, entity_id=entity_id, workspace_id=ws, values={"MODE": "live"}) == ["MODE"]
    await db_session.commit()
    monkeypatch.setattr(service, "lease_server_env", real_lease)
    answer = await server.request(sessions, entity_id=entity_id, workspace_id=ws, method="GET", path="/")
    assert answer.status_code == 200


async def test_a_deploy_releases_its_build_with_its_plan_and_keeps_what_came_of_it(setup, db_session, monkeypatch):
    from packages.core.services import workspace_server_builds as builds

    fake, sessions, entity_id, ws = setup
    # Release settings are checked when the deploy is asked for, not after a build.
    monkeypatch.setattr(builds, "unavailable_reason", lambda: None)
    with pytest.raises(builds.ServerBuildError) as refused:
        await builds.request_build(db_session, entity_id=entity_id, workspace_id=ws, user_id=None,
                                   source={"kind": "project", "project_id": "p1"}, release={"port": 0})
    assert refused.value.code == "bad_settings"
    await db_session.rollback()

    async def built(image, release_plan):
        build_id = await _build(sessions, entity_id, ws, image=image)
        async with sessions() as db:
            (await db.get(WorkspaceServerBuild, build_id)).release_plan = release_plan
            await db.commit()
        await builds._release_when_built(sessions, build_id)
        async with sessions() as db:
            return (await db.get(WorkspaceServerBuild, build_id)).release_plan

    plan = await built("manor-servers/e/w:d1", {"settings": {"port": 3000, "health_path": "/up"}, "auto": True})
    assert plan["outcome"] == {"released": 1}
    state = await server.state(db_session, ws)
    assert state["version"] == 1 and state["releases"][0]["settings"]["port"] == 3000
    # The version is named after what was built.
    assert state["releases"][0]["note"] == "acme/app"
    assert builds._deploy_note({"kind": "github", "repo": "acme/app", "sha": "0123456789"}) == "acme/app@0123456"
    assert builds._deploy_note({"kind": "project", "project_id": "p1", "name": "node-server"}) == "node-server"
    # A failed release says why; the version in use keeps serving.
    fake.fail_start.add("manor-servers/e/w:d2")
    plan = await built("manor-servers/e/w:d2", {"settings": {}, "auto": True})
    assert plan["outcome"]["error"] == "rehearsal_failed" and plan["outcome"]["rehearsal_id"]
    assert (await server.state(db_session, ws))["version"] == 1
    # A plan without auto (a Blueprint's) is released only when asked.
    plan = await built("manor-servers/e/w:d3", {"settings": {"port": 4000}, "auto": False})
    assert "outcome" not in plan


async def test_a_blueprint_carries_the_server_and_its_update_can_be_undone(setup, db_session, monkeypatch,
                                                                         isolated_test_redis):
    from packages.core.blueprints import reconfigure
    from packages.core.blueprints.exporter import ExportContext, export_workspace
    from packages.core.blueprints.installer import InstallMode, install_blueprint
    from packages.core.blueprints.payload import PayloadError, validate_payload
    from packages.core.blueprints.upgrade import BlueprintUpgradePlanChangedError
    from packages.core.config import get_settings
    from packages.core.models import Site
    from tests.test_blueprint_reconfiguration import apply_reviewed, payload, preview

    from tests.test_blueprint_reconfiguration import installed

    from packages.core.services import workspace_server_builds as builds
    from packages.core.tasks import workspace_server_tasks

    fake, sessions, _, _ = setup
    queued: list[str] = []
    monkeypatch.setattr(workspace_server_tasks.run_server_release_task, "delay", queued.append)
    monkeypatch.setattr(get_settings(), "MANOR_SITES_DOMAIN", "sites.test.local")
    # A Workspace as people have them (installed, with its governance), given a server.
    origin, _ = await installed(db_session)
    await db_session.commit()
    entity_id, ws = origin.entity_id, origin.id
    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await db_session.commit()
    build_id = await _build(sessions, entity_id, ws, image="manor-servers/e/w:b1")
    async with sessions() as db:
        build = await db.get(WorkspaceServerBuild, build_id)
        build.image = {**build.image, "digest": "sha256:" + "a" * 64}
        await db.commit()
    await server.release(sessions, entity_id=entity_id, workspace_id=ws, build_id=build_id,
                         raw_settings={"port": 3000, "health_path": "/up", "outbound": ["api.stripe.com"]})
    await server.set_env(db_session, entity_id=entity_id, workspace_id=ws, values={"STRIPE_KEY": "sk_test_secret"})
    await server.set_entry(db_session, entity_id=entity_id, workspace_id=ws, name="Shop", user_id=None, access="public")
    await db_session.commit()

    exported = await export_workspace(db_session, ws, title="Shop",
                                      context=ExportContext(include_embedded_agents=True, include_embedded_skills=True))
    carried = exported["recipe"]["server"]
    assert carried["mode"] == "per_install" and carried["image"] == "manor-servers/e/w:b1@sha256:" + "a" * 64
    assert carried["source"] == {"kind": "github", "repo": "acme/app"}
    assert carried["settings"]["port"] == 3000 and carried["env"] == ["STRIPE_KEY"]
    assert carried["entry"] == {"access": "public"}
    assert "sk_test_secret" not in str(exported)
    broken = payload()
    broken["recipe"]["server"] = {**carried, "env": ["DATABASE_URL"]}
    with pytest.raises(PayloadError, match="server.env"):
        validate_payload(broken)

    # Installed: its address open, nothing started inside the install; its release is queued for after the commit.
    source = payload()
    source["recipe"]["server"] = carried
    started_before = len([c for c in fake.calls if c[0] == "start"])
    result = await install_blueprint(db_session, entity_id=generate_ulid(), payload=source,
                                     mode=InstallMode.LIVE, blueprint_id="builtin:upgrade-test")
    await db_session.commit()
    copy = await db_session.get(Workspace, result.workspace_id)
    copy_id = copy.id
    try:
        assert len([c for c in fake.calls if c[0] == "start"]) == started_before
        ready = (await db_session.execute(select(WorkspaceServerBuild).where(
            WorkspaceServerBuild.workspace_id == copy.id))).scalar_one()
        assert ready.status == "succeeded" and ready.source["kind"] == "blueprint"
        assert ready.image["ref"] == carried["image"] and ready.release_plan["env"] == ["STRIPE_KEY"]
        site = (await db_session.execute(select(Site).where(Site.workspace_id == copy.id))).scalar_one()
        assert site.target == "workspace_server" and site.access == "public"
        assert (await server.state(db_session, copy.id))["version"] is None
        assert queued == [ready.id]
        await builds._release_when_built(sessions, ready.id)
        await db_session.refresh(ready)
        assert ready.release_plan["outcome"] == {"released": 1}
        released = (await server.state(db_session, copy.id))["releases"][0]
        assert released["settings"]["port"] == 3000 and released["settings"]["outbound"] == ["api.stripe.com"]
        # The people who installed it hear it in the Workspace chat, with its address.
        from packages.core.models.task import Message

        notices = (await db_session.execute(select(Message.content).where(
            Message.meta["workspace_server_outcome"].isnot(None)))).scalars().all()
        assert any(text.startswith("The server is live: ") for text in notices)
        # The author's code: its migration and the variables it reads stay as the author set them.
        with pytest.raises(server.ServerError, match="locked_by_author|as its author set") as locked:
            await server.release(sessions, entity_id=copy.entity_id, workspace_id=copy.id, build_id=ready.id,
                                 raw_settings={"migrate_command": "cat /app/server.js"})
        assert locked.value.code == "locked_by_author"
        with pytest.raises(server.ServerError) as locked:
            await server.set_env(db_session, entity_id=copy.entity_id, workspace_id=copy.id,
                                 values={"NODE_OPTIONS": "--require /app/server.js"})
        assert locked.value.code == "locked_by_author"
        await server.set_env(db_session, entity_id=copy.entity_id, workspace_id=copy.id,
                             values={"STRIPE_KEY": "sk_test_copy"})
        await db_session.commit()

        # A new version of the Blueprint brings new server code: recorded ready to release, undone if never released.
        newer = payload()
        newer["recipe"]["server"] = {**carried, "image": "manor-servers/e/w:b2"}
        newer["recipe"]["server"]["env"] = ["STRIPE_KEY", "WEBHOOK_SECRET"]
        reviewed = await preview(db_session, copy, newer)
        item = next(item for item in reviewed["items"] if item["key"] == "server_image")
        # A name the copy has not set: the plan says so.
        assert item["action"] == "update" and item["changes"] == [
            "New server code (image)", "Needs environment variable WEBHOOK_SECRET"]
        applied = await apply_reviewed(db_session, copy, newer, reviewed)
        await db_session.commit()
        assert {"kind": "server", "name": "Server", "key": "server_image"} in applied["updated"]
        pending = (await preview(db_session, copy, newer))["restore_point"]["server"]["build_id"]
        assert (await db_session.get(WorkspaceServerBuild, pending)).image["ref"] == "manor-servers/e/w:b2"
        assert next(i for i in (await preview(db_session, copy, newer))["items"]
                    if i["key"] == "server_image")["action"] == "unchanged"
        undo = await reconfigure.revert(db_session, workspace=copy, by_user_id=None, actor=None)
        await db_session.commit()
        assert {"kind": "server", "name": "Server", "key": "server_image"} in undo["reverted"]
        assert await db_session.get(WorkspaceServerBuild, pending) is None
        # Released after the update: undo refuses instead of guessing.
        await apply_reviewed(db_session, copy, newer)
        await db_session.commit()
        pending = (await preview(db_session, copy, newer))["restore_point"]["server"]["build_id"]
        await server.release(sessions, entity_id=copy.entity_id, workspace_id=copy.id, build_id=pending,
                             raw_settings={})
        with pytest.raises(BlueprintUpgradePlanChangedError, match="was released"):
            await reconfigure.revert(db_session, workspace=copy, by_user_id=None, actor=None)
        await db_session.rollback()
    finally:
        async with sessions() as db:
            for workspace_id in (copy_id, ws):
                await wsdb.drop(db, workspace_id=workspace_id)
            await db.commit()


async def test_a_server_its_author_runs_travels_as_nothing_but_an_address_for_each_install(
        setup, db_session, monkeypatch):
    """author_hosted: no image, settings, accounts or database travel; an install gets its own address and a notice."""
    from packages.core.blueprints.exporter import ExportContext, export_workspace
    from packages.core.blueprints.installer import InstallMode, install_blueprint
    from packages.core.config import get_settings
    from packages.core.models import Site
    from packages.core.models.blueprint import WorkspaceBlueprint
    from packages.core.models.task import Message
    from tests.test_blueprint_reconfiguration import installed, payload

    _, sessions, _, _ = setup
    monkeypatch.setattr(get_settings(), "MANOR_SITES_DOMAIN", "sites.test.local")
    origin, _ = await installed(db_session)
    await db_session.commit()
    entity_id, ws = origin.entity_id, origin.id
    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await db_session.commit()
    build_id = await _build(sessions, entity_id, ws)
    await server.release(sessions, entity_id=entity_id, workspace_id=ws, build_id=build_id, raw_settings={})
    await server.set_entry(db_session, entity_id=entity_id, workspace_id=ws, name="Shop", user_id=None, access="public")
    await db_session.commit()

    exported = await export_workspace(db_session, ws, title="Shop", context=ExportContext(server_mode="author_hosted"))
    assert exported["recipe"]["server"] == {"mode": "author_hosted", "entry": {"access": "public"}}
    assert not exported["recipe"].get("database_migrations")
    own = await export_workspace(db_session, ws, title="Shop", context=ExportContext())
    assert own["recipe"]["server"]["mode"] == "per_install"

    source = payload()
    source["recipe"]["server"] = exported["recipe"]["server"]
    listing = WorkspaceBlueprint(entity_id=entity_id, slug="shop-hosted", title="Shop", source_workspace_id=ws,
                                 status="published", payload=source)
    db_session.add(listing)
    await db_session.commit()
    buyer = generate_ulid()
    result = await install_blueprint(db_session, entity_id=buyer, payload=source, mode=InstallMode.LIVE,
                                     blueprint_id=listing.id)
    await db_session.commit()
    copy = result.workspace_id
    # Nothing to run for the company that installed it: no build, no server, no database of its own.
    assert (await db_session.execute(select(WorkspaceServerBuild).where(WorkspaceServerBuild.workspace_id == copy))
            ).first() is None
    assert (await db_session.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == copy))
            ).first() is None
    assert (await db_session.execute(select(WorkspaceRuntime).where(WorkspaceRuntime.workspace_id == copy))
            ).first() is None
    site = (await db_session.execute(select(Site).where(Site.workspace_id == copy))).scalar_one()
    assert (site.entity_id, site.source_path, site.access) == (buyer, f"{server.ENTRY_SOURCE}{ws}/{copy}", "public")
    assert await server.entry_target(db_session, site) == (entity_id, ws)
    notices = (await db_session.execute(select(Message).where(
        Message.meta["workspace_server_outcome"].isnot(None)))).scalars().all()
    hosted = [m for m in notices if (m.meta or {}).get("workspace_server_outcome") == {"hosted": True}]
    assert len(hosted) == 1 and hosted[0].meta["workspace_server_url"] in hosted[0].content

    # The same company installs it again into another Workspace: that Workspace gets its own address too.
    again = await install_blueprint(db_session, entity_id=buyer, payload=source, mode=InstallMode.LIVE,
                                    blueprint_id=listing.id)
    await db_session.commit()
    second = (await db_session.execute(select(Site).where(Site.workspace_id == again.workspace_id))).scalar_one()
    assert second.id != site.id and second.slug != site.slug
    assert await server.entry_target(db_session, second) == (entity_id, ws)


async def test_a_server_reads_its_keys_from_a_connected_account_and_goes_live_once_it_is(
        setup, db_session, monkeypatch):
    """A Blueprint's server waits for the account it reads, says so in the chat, and is released once connected."""
    from packages.core.blueprints.exporter import _require_server_accounts
    from packages.core.services import agent_permission_service, integration_service
    from packages.core.services import workspace_server_builds as builds
    from packages.core.services.agent_permission_service import ToolAccessDecision
    from packages.core.tasks import workspace_server_tasks

    fake, sessions, entity_id, ws = setup
    reads = {"STRIPE_KEY": {"integration": "Stripe", "field": "api_key"}}
    assert server.parse_settings({"env_from": reads})["env_from"] == {
        "STRIPE_KEY": {"integration": "stripe", "field": "api_key"}}
    assert "env_from" not in server.parse_settings({})  # older releases keep their fingerprint
    for bad in ({"PORT": {"integration": "stripe", "field": "api_key"}}, {"KEY": {"integration": "stripe"}}):
        with pytest.raises(server.ServerError):
            server.parse_settings({"env_from": bad})
    # In a Blueprint the account is a connection the installer makes, which never blocks the install.
    requires: dict = {"mcp_servers": []}
    _require_server_accounts(requires, {"settings": server.parse_settings({"env_from": reads})})
    assert requires["mcp_servers"] == [{"slug": "stripe", "purpose": "The Workspace's server reads STRIPE_KEY from it",
                                        "config_fields_to_set": [], "required": True, "install_blocking": False}]

    queued: list[str] = []
    monkeypatch.setattr(workspace_server_tasks.run_server_release_task, "delay", queued.append)
    account: dict = {}

    async def can_use(db, *, user_id, entity_id, provider, **kwargs):
        if provider == "stripe" and account:
            return ToolAccessDecision(True, "", scope="entity", account_id=account["id"])
        return ToolAccessDecision(False, "not connected")

    monkeypatch.setattr(agent_permission_service, "can_use_integration", can_use)
    async with sessions() as db:
        build = WorkspaceServerBuild(
            entity_id=entity_id, workspace_id=ws, status="succeeded", requested_by=generate_ulid(),
            source={"kind": "blueprint", "from": {}, "note": "installed from a Blueprint"},
            image={"ref": "manor-servers/e/w:bp"},
            release_plan={"settings": {"env_from": reads}, "auto": True, "env": []})
        db.add(build)
        await db.commit()
        build_id = build.id
    await builds._release_when_built(sessions, build_id)
    async with sessions() as db:
        outcome = (await db.get(WorkspaceServerBuild, build_id)).release_plan["outcome"]
    assert outcome["error"] == "account_missing" and outcome["provider"] == "stripe"
    assert (await server.state(db_session, ws))["version"] is None and "start" not in fake.kinds()

    # Connecting the account queues the release; it starts with the key read from that account.
    async with sessions() as db:
        row = await integration_service.create_integration(db, entity_id, "stripe",
                                                           credentials={"api_key": "sk_test_connected"})
        account["id"] = row.id
        await db.commit()
    assert queued == [build_id]
    await builds._release_when_built(sessions, build_id)
    assert (await server.state(db_session, ws))["version"] == 1
    assert [call[4] for call in fake.calls if call[0] == "start"][-1] == "sk_test_connected"
    stored = (await db_session.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == ws))).scalar_one()
    assert "STRIPE_KEY" not in (stored.env_names or [])  # read at each start, never kept with the server
    from packages.core.models.task import Message

    notices = [content for content, refs in (await db_session.execute(select(Message.content, Message.refs).where(
        Message.meta["workspace_server_outcome"].isnot(None)).order_by(Message.created_at))).all()
               if any(ref.get("id") == ws for ref in refs or [])]
    assert notices[0] == "The server goes live once a stripe account is connected in Integrations"
    assert notices[-1].startswith("The server is live")


async def test_self_hosted_server_running_time_does_not_contact_runners_or_charge(monkeypatch):
    from packages.core.constants import plans

    monkeypatch.setattr(plans, "is_cloud", lambda: False)
    assert await server.bill_running_time(None) == {}




def test_every_rehearsal_cause_has_a_label_on_the_page():
    """The page shows a rehearsal by its cause; a cause without a label shows a raw key."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    causes = set()
    for path in [*(root / "packages").rglob("*.py"), *(root / "apps" / "api").rglob("*.py")]:
        causes |= set(re.findall(r'\bcause="([a-z_]+)"', path.read_text()))
    assert {"server_release", "blueprint_install", "structure_change", "check"} <= causes
    for locale in ("en", "zh"):
        text = (root / "apps" / "web" / "src" / "lib" / "i18n" / f"{locale}.ts").read_text()
        missing = sorted(c for c in causes if f'"page.workspace_service.cause_{c}"' not in text)
        assert not missing, f"{locale}: no label for rehearsal causes {missing}"
