"""A Workspace's independent server: releases, their rehearsal, the one in use, and requests to it.

A release is a successful build (services/workspace_server_builds.py) and how
it runs: port, health path, a migration command, the domains it may reach,
acceptance scenarios, memory and CPU. Releasing rehearses it first, exactly as
a Workspace service release is rehearsed:

1. a copy of the Workspace's database, when it has one;
2. the migration command, run once on the copy in the server's image;
3. the server started on the copy, healthy on its port;
4. each scenario (a request and the status and JSON fields it must answer).

Only a passing rehearsal lets it take over. Taking over starts the new
version beside the one in use (its own server id), runs the migration on the
live database first, and stops the old one only once the new one is healthy,
so a failed start leaves the old one serving. Going back to an earlier
version starts it the same way, without running migrations again.

Servers run on the machines that run Workspace services
(``WORKSPACE_SERVICE_RUNNER_POOL``; locally the one configured sandbox
service), with no network but their channels (sandbox/servers.py). Their
environment is the Workspace's, kept encrypted (``set_env``); ``DATABASE_URL``
is Manor's. A sleeping server (idle, or its machine restarted) is woken by the
next request.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.config import get_settings
from packages.core.models.workspace_runtime import (
    WorkspaceRehearsal,
    WorkspaceServer,
    WorkspaceServerBuild,
    WorkspaceServerRelease,
)

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
RESERVED_ENV = frozenset({"PORT", "DATABASE_URL", "MANOR_CHANNELS", "MANOR_INBOUND", "MANOR_COMMAND", "HTTP_PROXY",
                          "HTTPS_PROXY", "NO_PROXY", "NODE_USE_ENV_PROXY"})
MAX_ENV = 50
MAX_ENV_FROM = 20
# How a Blueprint's server reaches the companies that install it. "per_install": each gets its own
# server, database and address from the Blueprint's image, run and paid for by that company.
# "author_hosted": everyone uses the author's server; each company gets its own address, whose requests
# reach the author's server saying which company they come from. The author pays for it and keeps the data.
SERVER_MODES = ("per_install", "author_hosted")
MAX_SCENARIOS = 30
BODY_LIMIT = 64 * 1024


class ServerError(Exception):
    """A release, switch or request Manor refuses or that failed; ``code`` says which."""

    def __init__(self, code: str, message: str, *, log: str = "", rehearsal: dict | None = None,
                 provider: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.log = log
        self.rehearsal = rehearsal
        self.provider = provider  # account_missing: the connection the server waits for


async def require_credits(entity_id: str, workspace_id: str) -> None:
    """Refuse to start a server the Workspace's company cannot pay for (cloud only, as for AI calls)."""
    from packages.core.ai.llm_client import CreditCheckUnavailableError, CreditExhaustedError
    from packages.core.ai.runtime.billing import runtime_assert_credit_available

    try:
        await runtime_assert_credit_available(entity_id, source="workspace_server", workspace_id=workspace_id,
                                              platform_key=True)
    except CreditExhaustedError as exc:
        raise ServerError("credits_exhausted", "The server is not started: this Workspace's credits are used up. "
                          f"{exc}") from None
    except CreditCheckUnavailableError:
        raise ServerError("credit_check_unavailable", "The server is not started: credits could not be checked "
                          "right now. Try again in a moment.") from None


# ── settings of a release ──


def parse_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """How a release runs, checked: port, health path, migration, outbound, scenarios, memory, CPU."""
    from packages.core.workspace_service.spec import normalize_domain

    port = raw.get("port", 8080)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ServerError("bad_settings", "port must be the port the server listens on (1-65535).")
    health = str(raw.get("health_path") or "/")
    if not health.startswith("/") or any(c in health for c in " \r\n") or len(health) > 200:
        raise ServerError("bad_settings", "health_path must be a path such as /health.")
    migrate = raw.get("migrate_command")
    if migrate is not None and (not isinstance(migrate, str) or not migrate.strip() or len(migrate) > 4000):
        raise ServerError("bad_settings", "migrate_command must be one command line (or left out).")
    outbound = raw.get("outbound") or []
    if not isinstance(outbound, list) or len(outbound) > 20:
        raise ServerError("bad_settings", "outbound must list at most 20 domains.")
    try:
        outbound = sorted({normalize_domain(domain) for domain in outbound})
    except ValueError as exc:
        raise ServerError("bad_settings", f"outbound: {exc}") from None
    scenarios = raw.get("scenarios") or []
    if not isinstance(scenarios, list) or len(scenarios) > MAX_SCENARIOS:
        raise ServerError("bad_settings", f"scenarios must be a list of at most {MAX_SCENARIOS}.")
    checked = []
    for index, entry in enumerate(scenarios):
        if not isinstance(entry, dict) or not str(entry.get("name") or "").strip():
            raise ServerError("bad_settings", f"scenario {index} needs a name.")
        method = str(entry.get("method") or "GET").upper()
        path = str(entry.get("path") or "")
        status = entry.get("expect_status")
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not path.startswith("/"):
            raise ServerError("bad_settings", f"scenario {entry['name']!r} needs a method and a path starting with /.")
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise ServerError("bad_settings", f"scenario {entry['name']!r} needs expect_status.")
        if entry.get("expect_body") is not None and not isinstance(entry["expect_body"], dict):
            raise ServerError("bad_settings", f"scenario {entry['name']!r}: expect_body must be an object.")
        checked.append({"name": str(entry["name"])[:120], "method": method, "path": path, "body": entry.get("body"),
                        "expect_status": status, "expect_body": entry.get("expect_body") or {}})
    memory = str(raw.get("memory") or "512m")
    if not re.fullmatch(r"\d+[mg]", memory):
        raise ServerError("bad_settings", "memory must be like 512m or 1g.")
    cpus = raw.get("cpus", 0.5)
    if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not 0 < float(cpus) <= 4:
        raise ServerError("bad_settings", "cpus must be between 0 and 4.")
    models = raw.get("models", True)
    if not isinstance(models, bool):
        raise ServerError("bad_settings", "models must be true or false.")
    settings = {"port": port, "health_path": health, "migrate_command": migrate, "outbound": outbound,
                "scenarios": checked, "memory": memory, "cpus": float(cpus), "models": models}
    env_from = _parse_env_from(raw.get("env_from"))
    if env_from:
        # Left out when empty, so releases from before it keep their fingerprint.
        settings["env_from"] = env_from
    return settings


def _parse_env_from(raw: Any) -> dict[str, dict[str, str]]:
    """Variables whose value comes from a connected account: ``{"STRIPE_KEY": {"integration": "stripe", "field": "api_key"}}``.

    The value is read from the Workspace company's connection at each start,
    so it is never typed, stored with the server or carried in a Blueprint.
    """
    from packages.core.services.provider_keys import canonical_provider_key

    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_ENV_FROM:
        raise ServerError("bad_settings", f"env_from maps at most {MAX_ENV_FROM} variable names to a connected account.")
    checked: dict[str, dict[str, str]] = {}
    for name, source in raw.items():
        if not isinstance(name, str) or not ENV_NAME.match(name) or name in RESERVED_ENV:
            raise ServerError("bad_settings", f"env_from: {name!r} cannot be set: use UPPER_CASE names Manor does not set itself.")
        provider = canonical_provider_key(source.get("integration")) if isinstance(source, dict) else ""
        field = str(source.get("field") or "").strip() if isinstance(source, dict) else ""
        if not provider or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", field):
            raise ServerError("bad_settings", f"env_from.{name} needs an integration and the field of its credentials.")
        checked[name] = {"integration": provider, "field": field}
    return checked


# ── where servers run, and what they are given ──


async def _runner_url(db: AsyncSession) -> str:
    settings = get_settings()
    if settings.SANDBOX_COORDINATION_MODE != "external-runner":
        return settings.SANDBOX_SERVICE_URL
    from packages.core.models.runtime_run import SandboxRunner, SandboxRunnerStatus
    from packages.core.services.sandbox_queue_service import normalize_runner_pool

    runner = (await db.execute(
        select(SandboxRunner).where(SandboxRunner.pool == normalize_runner_pool(settings.WORKSPACE_SERVICE_RUNNER_POOL),
                                    SandboxRunner.status == SandboxRunnerStatus.HEALTHY.value)
        .order_by(SandboxRunner.active_count).limit(1)
    )).scalar_one_or_none()
    if runner is None:
        raise ServerError("no_runner", "No machine to run the server is available right now. Try again shortly.")
    return runner.base_url


_model_ready: dict[str, tuple[float, bool]] = {}
MODEL_TOKEN_DAYS = 30
REHEARSAL_TOKEN_MINUTES = 30


async def _model_token(client, base_url: str, *, settings: dict, entity_id: str, workspace_id: str,
                       user_id: str | None, version: int) -> str:
    """The server's model channel token, when its release wants one and its machine has the channel.

    The runner keeps it and adds it to each model call; the container never
    sees it. Version 0 is a rehearsal (short-lived). Empty = no model channel.
    """
    if not settings.get("models", True):
        return ""
    return ""


def _client(base_url: str, timeout: float = 300):
    from packages.core.services.sandbox_session_service import sandbox_runner_client

    return sandbox_runner_client(base_url, timeout=timeout)


async def _server_row(db: AsyncSession, *, entity_id: str, workspace_id: str, lock: bool = False) -> WorkspaceServer:
    query = select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id)
    row = (await db.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
    if row is None:
        row = WorkspaceServer(entity_id=entity_id, workspace_id=workspace_id, env_names=[])
        db.add(row)
        await db.flush()
    return row


def _lease_env(row: WorkspaceServer) -> dict[str, str]:
    """The server's environment values. Raises ``env_unreadable`` when the saved values cannot be decrypted."""
    from packages.core.credentials import Requester, get_credential_service
    from packages.core.credentials.base import CredentialDecryptError

    if not row.credential_ref:
        return {}
    try:
        return get_credential_service().lease_server_env(
            row, requester=Requester(kind="system", id=row.workspace_id), reason="workspace_server.start")
    except CredentialDecryptError:
        logger.warning("[server] environment of workspace %s cannot be decrypted", row.workspace_id)
        raise ServerError("env_unreadable", "The server's saved environment variables can no longer be read "
                          f"({', '.join(row.env_names or [])}). Set them again; the server starts with them.") from None


async def _database_env(db: AsyncSession, workspace_id: str) -> dict[str, str]:
    """``DATABASE_URL`` as the server sees it (its database channel), when the Workspace has a database."""
    from sqlalchemy.engine import make_url

    from packages.core.services import workspace_database
    from packages.core.workspace_service import channels

    runtime = await workspace_database.get_runtime(db, workspace_id)
    if runtime is None or runtime.status != "ready":
        return {}
    url = make_url(await workspace_database.service_connection_url(db, workspace_id=workspace_id))
    url = url.set(host=channels.LOCAL_DATABASE_HOST, port=channels.LOCAL_DATABASE_PORT)
    return {"DATABASE_URL": url.render_as_string(hide_password=False)}


async def _integration_env(
    db: AsyncSession, *, entity_id: str, workspace_id: str, user_id: str | None, settings: dict[str, Any],
) -> dict[str, str]:
    """The values of ``settings.env_from``, read from the company's connected accounts for this start.

    The account is the one the person who put the server live may use, the
    same check an agent's tool call makes. Raises ``account_missing`` (with
    ``provider``) when there is none yet.
    """
    wanted = settings.get("env_from") or {}
    if not wanted:
        return {}
    from packages.core.credentials import Requester, get_credential_service
    from packages.core.models.document import Integration
    from packages.core.services.agent_permission_service import can_use_integration
    from packages.core.services.workspace_integration_scope import load_disabled_workspace_providers

    disabled = await load_disabled_workspace_providers(db, workspace_id=workspace_id, entity_id=entity_id)
    leased: dict[str, dict] = {}
    env: dict[str, str] = {}
    for name, source in sorted(wanted.items()):
        provider = source["integration"]
        if provider not in leased:
            decision = None
            if user_id and provider not in disabled:
                decision = await can_use_integration(db, user_id=user_id, entity_id=entity_id, provider=provider,
                                                     allow_env_fallback=False, require_online=False)
            row = await db.get(Integration, decision.account_id) if decision and decision.allowed and decision.account_id else None
            if row is None or row.entity_id != entity_id:
                raise ServerError("account_missing", f"The server needs a connected {provider} account. "
                                  "Connect it in Integrations; the server goes live once it is.", provider=provider)
            if not (row.credentials or row.credential_ref):
                raise ServerError("account_unusable", f"The connected {provider} account signs in through the "
                                  "provider and holds no key a server can use.", provider=provider)
            leased[provider] = get_credential_service().lease_integration(
                row, requester=Requester(kind="system", id=workspace_id), reason="workspace_server.start")
            if leased[provider].get("via") == "nango":
                raise ServerError("account_unusable", f"The connected {provider} account signs in through the "
                                  "provider and holds no key a server can use.", provider=provider)
        value = leased[provider].get(source["field"])
        if not isinstance(value, str) or not value:
            raise ServerError("account_unusable", f"The connected {provider} account has no {source['field']}; "
                              f"{name} cannot be set from it.", provider=provider)
        env[name] = value
    return env


async def blueprint_plan(db: AsyncSession, workspace_id: str) -> dict[str, Any] | None:
    """The release plan of the Blueprint server this Workspace runs (or will run first); None for its own code.

    A server installed from a Blueprint runs its author's code, so how it
    runs (migration, accounts) and which variables it takes are the author's.
    """
    row = (await db.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id))
           ).scalar_one_or_none()
    build = None
    if row is not None and row.version is not None:
        in_use = (await db.execute(select(WorkspaceServerRelease).where(
            WorkspaceServerRelease.workspace_id == workspace_id, WorkspaceServerRelease.version == row.version,
        ))).scalar_one_or_none()
        build = await db.get(WorkspaceServerBuild, in_use.build_id) if in_use else None
    else:
        build = (await db.execute(select(WorkspaceServerBuild).where(
            WorkspaceServerBuild.workspace_id == workspace_id, WorkspaceServerBuild.status == "succeeded",
        ).order_by(WorkspaceServerBuild.created_at.desc()).limit(1))).scalar_one_or_none()
    if build is None or (build.source or {}).get("kind") != "blueprint":
        return None
    return dict(build.release_plan or {})


async def set_env(db: AsyncSession, *, entity_id: str, workspace_id: str, values: dict[str, str | None]) -> list[str]:
    """Set (a value) or remove (None) environment variables; the next start uses them. Returns the names."""
    from packages.core.credentials import get_credential_service

    for name, value in values.items():
        if not ENV_NAME.match(name) or name in RESERVED_ENV:
            raise ServerError("bad_env", f"{name} cannot be set: use UPPER_CASE names Manor does not set itself.")
        if value is not None and (not isinstance(value, str) or len(value) > 8000):
            raise ServerError("bad_env", f"{name} must be text (at most 8000 characters).")
    plan = await blueprint_plan(db, workspace_id)
    if plan is not None:
        # Variables change how the author's code runs (NODE_OPTIONS can print it): only the ones it declares.
        declared = set(plan.get("env") or [])
        refused = sorted(name for name, value in values.items() if value is not None and name not in declared)
        if refused:
            raise ServerError("locked_by_author", f"This server comes from a Blueprint and takes only the variables "
                              f"its author declared; {', '.join(refused)} is not one of them.")
    row = await _server_row(db, entity_id=entity_id, workspace_id=workspace_id, lock=True)
    try:
        current = _lease_env(row)
    except ServerError:
        # Values that cannot be read are gone either way: start again from what is set now.
        current = {}
    for name, value in values.items():
        if value is None:
            current.pop(name, None)
        else:
            current[name] = value
    if len(current) > MAX_ENV:
        raise ServerError("bad_env", f"A server has at most {MAX_ENV} environment variables.")
    get_credential_service().store_server_env(row, current)
    row.env_names = sorted(current)
    await db.flush()
    return row.env_names


# ── rehearsal ──


def _contains(expected: dict, actual: Any) -> str | None:
    if not isinstance(actual, dict):
        return "the answer is not a JSON object"
    for key, value in expected.items():
        if actual.get(key) != value:
            return f"{key} is {json.dumps(actual.get(key))[:80]}, expected {json.dumps(value)[:80]}"
    return None


async def _scenario_steps(client, server_id: str, scenarios: list[dict]) -> list[dict]:
    steps = []
    for scenario in scenarios:
        body = scenario.get("body")
        answer = await client.server_request(
            server_id, scenario["method"], scenario["path"],
            headers={"Content-Type": "application/json"} if body is not None else {},
            content=json.dumps(body).encode() if body is not None else b"", timeout=60)
        problem = None
        if answer.status_code != scenario["expect_status"]:
            problem = f"answered {answer.status_code}, expected {scenario['expect_status']}"
        elif scenario["expect_body"]:
            try:
                problem = _contains(scenario["expect_body"], answer.json())
            except ValueError:
                problem = "the answer is not JSON"
        steps.append({"name": f"scenario: {scenario['name']}", "ok": problem is None, **({"detail": problem} if problem else {})})
        if problem:
            break
    return steps


async def rehearse(
    session_factory: SessionFactory, *, entity_id: str, workspace_id: str, image: str, settings: dict[str, Any],
    requested_by: str | None = None,
) -> dict[str, Any]:
    """Run a release on a copy of the Workspace's data; the report (also kept as a WorkspaceRehearsal)."""
    from packages.core.services import workspace_database
    from packages.core.services.sandbox_sdk.exceptions import SandboxError

    await require_credits(entity_id, workspace_id)
    async with session_factory() as db:
        record = WorkspaceRehearsal(entity_id=entity_id, workspace_id=workspace_id, cause="server_release",
                                    requested_by=requested_by)
        db.add(record)
        runtime = await workspace_database.get_runtime(db, workspace_id)
        base_url = await _runner_url(db)
        row = await _server_row(db, entity_id=entity_id, workspace_id=workspace_id)
        env = {**_lease_env(row), **await _integration_env(db, entity_id=entity_id, workspace_id=workspace_id,
                                                           user_id=requested_by, settings=settings)}
        await db.commit()
        rehearsal_id = record.id
    steps: list[dict] = []
    copy_id: str | None = None
    server_id = f"rh-{rehearsal_id.lower()}"
    try:
        database_env: dict[str, str] = {}
        if runtime is not None and runtime.status == "ready":
            async with session_factory() as db:
                copy_id, with_data = await workspace_database.make_copy(db, workspace_id=workspace_id)
                await db.commit()
                database_env = await _database_env(db, copy_id)
            steps.append({"name": "copy", "ok": True,
                          "detail": "rows copied" if with_data else "too large to copy rows: structure only"})
        async with _client(base_url) as client:
            if settings.get("migrate_command"):
                ran = await client.run_server_command(
                    f"rhm-{rehearsal_id.lower()}", image=image, command=settings["migrate_command"],
                    env={**env, **database_env}, outbound=settings["outbound"], database=bool(database_env))
                ok = ran["exit_code"] == 0
                steps.append({"name": "migration", "ok": ok, **({} if ok else {
                    "detail": f"exited {ran['exit_code']}", "log": ran["output"][-2000:]})})
            if all(step["ok"] for step in steps):
                try:
                    await client.start_server(
                        server_id, image=image, port=settings["port"], env={**env, **database_env},
                        outbound=settings["outbound"], database=bool(database_env), health_path=settings["health_path"],
                        memory=settings["memory"], cpus=settings["cpus"],
                        model_token=await _model_token(client, base_url, settings=settings, entity_id=entity_id,
                                                       workspace_id=workspace_id, user_id=requested_by, version=0))
                    steps.append({"name": "server starts", "ok": True})
                except SandboxError as exc:
                    steps.append({"name": "server starts", "ok": False, "detail": str(exc)[:500],
                                  "log": str(exc.body.get("log") or "")[-2000:]})
            if all(step["ok"] for step in steps):
                steps.extend(await _scenario_steps(client, server_id, settings["scenarios"]))
            try:
                await client.stop_server(server_id)
            except SandboxError:
                pass
    except SandboxError as exc:
        steps.append({"name": "run", "ok": False, "detail": f"The machine running it failed: {str(exc)[:300]}"})
    finally:
        if copy_id is not None:
            try:
                async with session_factory() as db:
                    await workspace_database.drop(db, workspace_id=copy_id)
                    await db.commit()
            except Exception:  # noqa: BLE001 - the nightly sweep removes a copy left behind
                logger.warning("[server] rehearsal copy %s not removed", copy_id, exc_info=True)
        passed = bool(steps) and all(step["ok"] for step in steps)
        async with session_factory() as db:
            record = await db.get(WorkspaceRehearsal, rehearsal_id)
            record.passed, record.with_data, record.steps = passed, copy_id is not None, steps
            record.finished_at = datetime.now(timezone.utc)
            await db.commit()
    return {"id": rehearsal_id, "passed": passed, "steps": steps}


# ── releasing, switching, waking ──


async def release(
    session_factory: SessionFactory, *, entity_id: str, workspace_id: str, build_id: str, raw_settings: dict[str, Any],
    user_id: str | None = None, note: str | None = None,
) -> WorkspaceServerRelease:
    """Rehearse a build with these settings and, if it passes, make it the version in use.

    Settings not given come from the build's release plan (a deploy's, or the
    Blueprint's it came from), then the version in use (a new build of the
    same server keeps how it runs: its outbound hosts, scenarios, models),
    then the defaults.
    """
    from packages.core.services.company_rules import CompanyRuleError, require_level

    async with session_factory() as db:
        try:
            await require_level(db, entity_id=entity_id, level=2, workspace_id=workspace_id)
        except CompanyRuleError as exc:
            raise ServerError(exc.code, exc.message) from None
        build = await db.get(WorkspaceServerBuild, build_id)
        if build is None or build.workspace_id != workspace_id:
            raise ServerError("build_not_found", "That build is not one of this Workspace's.")
        if build.status != "succeeded" or not build.image:
            raise ServerError("build_not_ready", "Only a build that succeeded can be released.")
        image = build.image["ref"]
        planned = (build.release_plan or {}).get("settings") or {}
        from_blueprint = (build.source or {}).get("kind") == "blueprint"
        live = await db.scalar(select(WorkspaceServerRelease.settings).join(
            WorkspaceServer, (WorkspaceServer.workspace_id == WorkspaceServerRelease.workspace_id)
            & (WorkspaceServer.version == WorkspaceServerRelease.version),
        ).where(WorkspaceServerRelease.workspace_id == workspace_id)) or {}
    if from_blueprint:
        # The author's code: how it migrates and which accounts it reads stay as the author set them.
        changed = sorted(key for key in ("migrate_command", "env_from")
                         if key in raw_settings and raw_settings[key] != planned.get(key))
        if changed:
            raise ServerError("locked_by_author", "This server comes from a Blueprint; its "
                              f"{' and '.join(changed)} stay as its author set them.")
    settings = parse_settings({**live, **planned, **raw_settings})
    report = await rehearse(session_factory, entity_id=entity_id, workspace_id=workspace_id, image=image,
                            settings=settings, requested_by=user_id)
    if not report["passed"]:
        failed = next(step for step in report["steps"] if not step["ok"])
        raise ServerError("rehearsal_failed", f"Not released. Rehearsal failed at {failed['name']}: "
                          f"{failed.get('detail') or 'see the report'}", rehearsal=report)
    async with session_factory() as db:
        await _server_row(db, entity_id=entity_id, workspace_id=workspace_id, lock=True)
        version = (await db.scalar(select(func.max(WorkspaceServerRelease.version))
                                   .where(WorkspaceServerRelease.workspace_id == workspace_id)) or 0) + 1
        record = WorkspaceServerRelease(entity_id=entity_id, workspace_id=workspace_id, version=version,
                                        build_id=build_id, image=image, settings=settings, note=note,
                                        created_by=user_id)
        db.add(record)
        await db.commit()
    await switch_to(session_factory, entity_id=entity_id, workspace_id=workspace_id, version=version, migrate=True)
    return record


async def switch_to(
    session_factory: SessionFactory, *, entity_id: str, workspace_id: str, version: int, migrate: bool = False,
) -> dict[str, Any]:
    """Start ``version`` beside the one in use; once healthy it takes over and the old one stops."""
    from packages.core.services.sandbox_sdk.exceptions import SandboxError

    async with session_factory() as db:
        release_row = (await db.execute(select(WorkspaceServerRelease).where(
            WorkspaceServerRelease.workspace_id == workspace_id, WorkspaceServerRelease.version == version,
        ))).scalar_one_or_none()
        if release_row is None:
            raise ServerError("no_such_version", f"This Workspace has no server version {version}.")
        row = await _server_row(db, entity_id=entity_id, workspace_id=workspace_id)
        env, database_env = _lease_env(row), await _database_env(db, workspace_id)
        env.update(await _integration_env(db, entity_id=entity_id, workspace_id=workspace_id,
                                          user_id=release_row.created_by, settings=release_row.settings))
        base_url, previous = await _runner_url(db), row.instance
        await db.commit()
    await require_credits(entity_id, workspace_id)
    settings, image = release_row.settings, release_row.image
    server_id = f"ws-{workspace_id.lower()}-v{version}"
    try:
        async with _client(base_url) as client:
            if migrate and settings.get("migrate_command"):
                ran = await client.run_server_command(
                    f"mig-{workspace_id.lower()}-v{version}", image=image, command=settings["migrate_command"],
                    env={**env, **database_env}, outbound=settings["outbound"], database=bool(database_env))
                if ran["exit_code"] != 0:
                    raise ServerError("migration_failed", "The migration failed on the live database; the version "
                                      "in use keeps serving.", log=ran["output"][-4000:])
            await client.start_server(
                server_id, image=image, port=settings["port"], env={**env, **database_env},
                outbound=settings["outbound"], database=bool(database_env), health_path=settings["health_path"],
                memory=settings["memory"], cpus=settings["cpus"],
                model_token=await _model_token(client, base_url, settings=settings, entity_id=entity_id,
                                               workspace_id=workspace_id, user_id=release_row.created_by,
                                               version=version))
    except SandboxError as exc:
        raise ServerError("server_start_failed", f"Version {version} did not start; the version in use keeps "
                          f"serving. {str(exc)[:300]}") from None
    instance = {"base_url": base_url, "server_id": server_id, "version": version}
    async with session_factory() as db:
        row = await _server_row(db, entity_id=entity_id, workspace_id=workspace_id, lock=True)
        row.version, row.instance = version, instance
        await db.commit()
    if previous and previous.get("server_id") != server_id:
        try:
            async with _client(previous["base_url"]) as client:
                await client.stop_server(previous["server_id"])
        except SandboxError:
            logger.info("[server] previous instance %s already gone", previous.get("server_id"))
    return instance


async def sleep(session_factory: SessionFactory, *, workspace_id: str) -> None:
    from packages.core.services.sandbox_sdk.exceptions import SandboxError

    async with session_factory() as db:
        row = (await db.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id)
                                .with_for_update())).scalar_one_or_none()
        if row is None or not row.instance:
            return
        instance, row.instance = row.instance, None
        await db.commit()
    try:
        async with _client(instance["base_url"]) as client:
            await client.stop_server(instance["server_id"])
    except SandboxError:
        pass


_wake_locks: dict[str, Any] = {}


async def _wake(session_factory: SessionFactory, *, entity_id: str, workspace_id: str, stale: dict | None) -> dict:
    """Start the version in use again, once per process however many requests wait for it."""
    import asyncio

    lock = _wake_locks.setdefault(workspace_id, asyncio.Lock())
    async with lock:
        async with session_factory() as db:
            row = (await db.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id))
                   ).scalar_one_or_none()
            if row is None or row.version is None:
                raise ServerError("no_server", "This Workspace has not released a server yet.")
            instance, version = row.instance, row.version
        # Another request woke it while this one waited.
        if instance and instance != stale:
            return instance
        return await switch_to(session_factory, entity_id=entity_id, workspace_id=workspace_id, version=version)


@asynccontextmanager
async def open_request(
    session_factory: SessionFactory, *, entity_id: str, workspace_id: str, method: str, path: str,
    headers: dict[str, str] | None = None, body: bytes = b"",
):
    """Pass one request to the server, waking it first when it sleeps; yields its answer, body not yet read.

    The answer is an ``httpx.Response`` opened for streaming (``aiter_raw``),
    closed when the block ends.
    """
    from packages.core.services.sandbox_sdk.exceptions import SandboxError

    async with session_factory() as db:
        row = (await db.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id))
               ).scalar_one_or_none()
        if row is None or row.version is None:
            raise ServerError("no_server", "This Workspace has not released a server yet.")
        instance = row.instance
    for attempt in (1, 2):
        if not instance:
            instance = await _wake(session_factory, entity_id=entity_id, workspace_id=workspace_id, stale=None)
        client = _client(instance["base_url"])
        try:
            await client.__aenter__()
            answer = await client.open_server_request(instance["server_id"], method, path, headers=headers or {},
                                                      content=body)
        except SandboxError as exc:
            await client.__aexit__(None, None, None)
            raise ServerError("server_unreachable", f"The server could not be reached: {str(exc)[:200]}") from None
        try:
            # 404/409 from the machine itself: the server sleeps or its machine restarted. Wake it once.
            if answer.status_code in (404, 409) and attempt == 1 and await _from_runner(answer):
                stale, instance = instance, None
                await answer.aclose()
                instance = await _wake(session_factory, entity_id=entity_id, workspace_id=workspace_id, stale=stale)
                continue
            yield answer
            return
        finally:
            await answer.aclose()
            await client.__aexit__(None, None, None)
    raise ServerError("server_unreachable", "The server could not be woken.")


async def request(
    session_factory: SessionFactory, *, entity_id: str, workspace_id: str, method: str, path: str,
    headers: dict[str, str] | None = None, body: bytes = b"",
):
    """Pass one request to the server, waking it first when it sleeps; its whole answer (httpx.Response)."""
    async with open_request(session_factory, entity_id=entity_id, workspace_id=workspace_id, method=method,
                            path=path, headers=headers, body=body) as answer:
        await answer.aread()
        return answer


async def _from_runner(answer) -> bool:
    """Whether a 404/409 came from the machine (no such server, asleep) rather than from the server's own code."""
    if "json" not in (answer.headers.get("content-type") or ""):
        return False
    try:
        await answer.aread()
        body = answer.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("code") in ("server_not_found", "server_asleep")


# ── running time, billed to the Workspace ──




async def bill_running_time(session_factory: SessionFactory) -> dict[str, int]:
    """Return credits charged per Workspace; self-hosted deployments do not bill running time."""
    return {}


# ── in a Blueprint: the server in use travels as its image and how it runs ──

RECIPE_KEY = "server"
IMAGE_REF = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,300}$")


def _provenance(source: dict | None) -> dict[str, Any]:
    """Where the code came from, without anything only this company can use (a project's id)."""
    source = dict(source or {})
    if source.get("kind") == "blueprint":
        return dict(source.get("from") or {})
    if source.get("kind") == "github":
        return {key: source[key] for key in ("kind", "repo", "sha", "path") if source.get(key)}
    if source.get("kind") == "project":
        return {"kind": "project", "name": source.get("name") or ""}
    return {}


async def current_recipe(db: AsyncSession, workspace_id: str) -> dict[str, Any] | None:
    """The server in use as a Blueprint carries it: image (pinned), source, settings, environment names, access.

    Never its data, its environment values, its logs or its domain. None
    without a released server.
    """
    row = (await db.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id))
           ).scalar_one_or_none()
    if row is None or row.version is None:
        return None
    release_row = (await db.execute(select(WorkspaceServerRelease).where(
        WorkspaceServerRelease.workspace_id == workspace_id, WorkspaceServerRelease.version == row.version,
    ))).scalar_one_or_none()
    if release_row is None:
        return None
    build = await db.get(WorkspaceServerBuild, release_row.build_id)
    image = release_row.image
    digest = ((build.image or {}).get("digest") if build else None) or ""
    if digest and "@" not in image:
        image = f"{image}@{digest}"
    plan = dict(build.release_plan or {}) if build is not None and (build.source or {}).get("kind") == "blueprint" else None
    # Values only ever come from the company that runs it; the names its code reads travel (a Blueprint's own
    # declared names, when this server came from one), never those of the accounts it reads.
    names = set(plan.get("env") or []) if plan is not None else set(row.env_names or [])
    names -= set((release_row.settings or {}).get("env_from") or {})
    recipe: dict[str, Any] = {"mode": "per_install", "image": image,
                              "source": _provenance(build.source if build else None),
                              "settings": dict(release_row.settings), "env": sorted(names)}
    site = await entry_site(db, workspace_id)
    if site is not None:
        recipe["entry"] = {"access": site.access}
    return recipe


def recipe_from(raw: Any) -> dict[str, Any] | None:
    """A Blueprint's ``recipe.server``, checked; None when it carries none. Raises ``ServerError`` (bad_recipe)."""
    from packages.core.services import site_visitors as sv

    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ServerError("bad_recipe", "server must be an object.")
    mode = raw.get("mode") or "per_install"
    if mode not in SERVER_MODES:
        raise ServerError("bad_recipe", f"server.mode must be one of {', '.join(SERVER_MODES)}.")
    entry = raw.get("entry")
    if entry is not None and (not isinstance(entry, dict) or entry.get("access") not in sv.ACCESS_MODES):
        raise ServerError("bad_recipe", "server.entry.access must be public or members.")
    if mode == "author_hosted":
        # Nothing of the server travels: installs reach the author's.
        return {"mode": mode, **({"entry": {"access": entry["access"]}} if entry is not None else {})}
    image = raw.get("image")
    if not isinstance(image, str) or not IMAGE_REF.match(image):
        raise ServerError("bad_recipe", "server.image must be an image reference.")
    try:
        settings = parse_settings(raw.get("settings") or {})
    except ServerError as exc:
        raise ServerError("bad_recipe", f"server.settings: {exc.message}") from None
    env = raw.get("env") or []
    if (not isinstance(env, list) or len(env) > MAX_ENV
            or any(not isinstance(n, str) or not ENV_NAME.match(n) or n in RESERVED_ENV for n in env)):
        raise ServerError("bad_recipe", f"server.env must list at most {MAX_ENV} environment variable names.")
    recipe: dict[str, Any] = {"mode": mode, "image": image, "source": dict(raw.get("source") or {}) if isinstance(
        raw.get("source"), dict) else {}, "settings": settings, "env": sorted(set(env))}
    if entry is not None:
        recipe["entry"] = {"access": entry["access"]}
    return recipe


def hosted_recipe(recipe: dict[str, Any]) -> dict[str, Any]:
    """The server in use as a Blueprint carries it when its author runs it for everyone: only who may open it."""
    return {"mode": "author_hosted", **({"entry": recipe["entry"]} if recipe.get("entry") else {})}


def recipe_fingerprint(recipe: dict[str, Any] | None) -> str | None:
    """What makes two servers the same release: the image and how it runs."""
    if recipe is None or recipe.get("mode") == "author_hosted":
        return None
    import hashlib

    return hashlib.sha256(json.dumps({"image": recipe["image"], "settings": recipe["settings"]},
                                     sort_keys=True, default=str).encode()).hexdigest()


def describe_recipe_change(current: dict | None, desired: dict) -> list[str]:
    if current is None:
        return ["A server (" + (desired["source"].get("repo") or desired["source"].get("name") or "an image") + ")"]
    changes = []
    if current["image"] != desired["image"]:
        changes.append("New server code (image)")
    for key in sorted(set(current["settings"]) | set(desired["settings"])):
        if current["settings"].get(key) != desired["settings"].get(key):
            changes.append(f"Server {key.replace('_', ' ')}")
    for name in sorted(set(desired["env"]) - set(current["env"])):
        changes.append(f"Needs environment variable {name}")
    return changes


async def pending_blueprint_build(db: AsyncSession, workspace_id: str, fingerprint: str) -> WorkspaceServerBuild | None:
    """A server from a Blueprint already recorded here and not released yet, with this fingerprint."""
    rows = (await db.execute(select(WorkspaceServerBuild).where(
        WorkspaceServerBuild.workspace_id == workspace_id, WorkspaceServerBuild.status == "succeeded",
    ).order_by(WorkspaceServerBuild.created_at.desc()).limit(20))).scalars()
    for row in rows:
        plan = row.release_plan or {}
        if (row.source or {}).get("kind") == "blueprint" and plan.get("fingerprint") == fingerprint:
            return row
    return None


async def record_from_blueprint(
    db: AsyncSession, *, entity_id: str, workspace_id: str, name: str, recipe: dict[str, Any],
    user_id: str | None, note: str, open_entry: bool = True, release: bool = False,
) -> WorkspaceServerBuild:
    """Record a Blueprint's server here as a build ready to release (with its settings), and open its address.

    Nothing starts in the caller's transaction. With ``release`` (a live
    install) it is released once that transaction commits, rehearsed on this
    Workspace's data first; its accounts are this company's own connections
    (``settings.env_from``), and one not connected yet holds it until it is.
    Without, the release is a person's or an agent's step.
    """
    now = datetime.now(timezone.utc)
    build = WorkspaceServerBuild(
        entity_id=entity_id, workspace_id=workspace_id, status="succeeded", requested_by=user_id,
        source={"kind": "blueprint", "from": recipe["source"], "note": note}, image={"ref": recipe["image"]},
        release_plan={"settings": recipe["settings"], "auto": release, "env": recipe["env"],
                      "fingerprint": recipe_fingerprint(recipe)},
        started_at=now, finished_at=now,
    )
    db.add(build)
    # An install opens the address the Blueprint's server had; an update leaves this Workspace's own alone.
    if open_entry and recipe.get("entry") and await entry_site(db, workspace_id) is None:
        try:
            await set_entry(db, entity_id=entity_id, workspace_id=workspace_id, name=name, user_id=user_id,
                            access=recipe["entry"]["access"])
        except ServerError as exc:
            if exc.code != "hosting_off":
                raise
    await db.flush()
    if release:
        from packages.core.services.workspace_server_builds import release_after_commit

        release_after_commit(db, build.id)
    return build


# ── the public entry: a site that passes requests to the server ──

ENTRY_SOURCE = "@workspace-server/"


def _entry_host(site) -> str:
    """The Workspace whose server an address reaches, from its ``source_path``.

    ``@workspace-server/{own}`` for a Workspace's own server;
    ``@workspace-server/{author}/{own}`` for an install of a Blueprint its
    author runs (each installing Workspace keeps its own address, so a
    company can install it more than once).
    """
    path = (getattr(site, "source_path", None) or "") if site is not None else ""
    return path[len(ENTRY_SOURCE):].split("/", 1)[0] if path.startswith(ENTRY_SOURCE) else ""


async def entry_site(db: AsyncSession, workspace_id: str):
    from packages.core.models.site import Site

    return (await db.execute(select(Site).where(
        Site.workspace_id == workspace_id, Site.target == "workspace_server",
    ))).scalar_one_or_none()


def entry_payload(site) -> dict[str, Any] | None:
    from packages.core.services import site_publisher as sp

    if site is None:
        return None
    return {
        "site_id": site.id, "url": sp.site_public_url(site), "platform_url": sp.site_platform_url(site),
        "access": site.access, "online": site.status == "active", "custom_domain": site.custom_domain,
        "domain_status": site.domain_status, "dns_target": sp.sites_domain(),
    }


async def set_entry(
    db: AsyncSession, *, entity_id: str, workspace_id: str, name: str, user_id: str | None,
    access: str | None = None, online: bool | None = None,
):
    """Open (or change) the server's address: ``{slug}.{sites domain}``, members-only unless made public.

    Nothing is served there until a version is released. Returns the site.
    """
    from packages.core.models.site import Site
    from packages.core.services import site_publisher as sp
    from packages.core.services import site_visitors as sv

    if access is not None and access not in sv.ACCESS_MODES:
        raise ServerError("bad_settings", "access must be public or members")
    site = await entry_site(db, workspace_id)
    if site is None:
        from packages.core.services.company_rules import CompanyRuleError, require_level

        try:
            await require_level(db, entity_id=entity_id, level=2, workspace_id=workspace_id)
        except CompanyRuleError as refused:
            raise ServerError(refused.code, refused.message) from None
        if not sp.sites_domain():
            raise ServerError("hosting_off", "Public addresses are not set up on this deployment (MANOR_SITES_DOMAIN).")
        site = Site(
            entity_id=entity_id, created_by_user_id=user_id, name=name[:255] or "App", slug=sp.generate_site_slug(entity_id),
            status="active", source_path=f"{ENTRY_SOURCE}{workspace_id}", entry="", revision=1,
            workspace_id=workspace_id, target="workspace_server", access="members", connections={},
            published_at=datetime.now(timezone.utc),
        )
        db.add(site)
    if access is not None and access != site.access:
        site.access = access
        sv.forget(site.id)
    if online is not None:
        site.status = "active" if online else "offline"
    await db.flush()
    return site


# ── run by the author: installs reach the author's server ──


async def hosting_blueprint(db: AsyncSession, host_workspace_id: str):
    """The published Blueprint whose author runs this Workspace's server for everyone who installs it; None if none.

    The author's consent is the published release itself: a listing exported
    with ``server_mode`` author_hosted. Exporting it again as per_install, or
    unpublishing it, withdraws it.
    """
    from packages.core.constants.blueprints import BlueprintStatus
    from packages.core.models.blueprint import WorkspaceBlueprint

    rows = (await db.execute(select(WorkspaceBlueprint).where(
        WorkspaceBlueprint.source_workspace_id == host_workspace_id,
        WorkspaceBlueprint.status == BlueprintStatus.PUBLISHED.value,
    ))).scalars().all()
    for row in rows:
        server = ((row.payload or {}).get("recipe") or {}).get(RECIPE_KEY)
        if isinstance(server, dict) and server.get("mode") == "author_hosted":
            return row
    return None


async def open_hosted_entry(
    db: AsyncSession, *, entity_id: str, workspace_id: str, blueprint_id: str | None, name: str,
    user_id: str | None, access: str | None,
):
    """An installing company's own address for the author's server of the Blueprint it installed. Returns the site.

    The author's server is the one the marketplace listing names (its source
    Workspace), never one a payload names. No plan level is needed: the
    company runs no server of its own.
    """
    from packages.core.constants.blueprints import BlueprintStatus
    from packages.core.models.blueprint import WorkspaceBlueprint
    from packages.core.models.site import Site
    from packages.core.services import site_publisher as sp

    listing = await db.get(WorkspaceBlueprint, blueprint_id) if blueprint_id else None
    host = listing.source_workspace_id if listing is not None and listing.status == BlueprintStatus.PUBLISHED.value else None
    if not host or await hosting_blueprint(db, host) is None:
        raise ServerError("not_hosted", "Its author runs this server only for installs from the Marketplace listing.")
    if not sp.sites_domain():
        raise ServerError("hosting_off", "Public addresses are not set up on this deployment (MANOR_SITES_DOMAIN).")
    site = await entry_site(db, workspace_id)
    if site is None:
        site = Site(
            entity_id=entity_id, created_by_user_id=user_id, name=name[:255] or "App",
            slug=sp.generate_site_slug(entity_id), status="active", source_path=f"{ENTRY_SOURCE}{host}/{workspace_id}",
            entry="",
            revision=1, workspace_id=workspace_id, target="workspace_server", access=access or "members",
            connections={}, published_at=datetime.now(timezone.utc),
        )
        db.add(site)
    await db.flush()
    return site


async def entry_target(db: AsyncSession, site) -> tuple[str, str]:
    """(entity, workspace) whose server answers this address: its own Workspace's, or the author's it was installed from."""
    from packages.core.models.workspace import Workspace

    host = _entry_host(site)
    if not host or host == site.workspace_id:
        return site.entity_id, str(site.workspace_id)
    if await hosting_blueprint(db, host) is None:
        raise ServerError("not_hosted", "Its author no longer runs this server for the companies that installed it.")
    workspace = await db.get(Workspace, host)
    if workspace is None or getattr(workspace, "deleted_at", None) is not None:
        raise ServerError("not_hosted", "Its author's server is gone.")
    return workspace.entity_id, host


async def state(db: AsyncSession, workspace_id: str) -> dict[str, Any]:
    row = (await db.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id))
           ).scalar_one_or_none()
    releases = (await db.execute(select(WorkspaceServerRelease).where(
        WorkspaceServerRelease.workspace_id == workspace_id).order_by(WorkspaceServerRelease.version.desc()).limit(30)
    )).scalars().all()
    site = await entry_site(db, workspace_id)
    host = _entry_host(site)
    return {
        "version": row.version if row else None,
        "awake": bool(row and row.instance),
        # Installed from a Blueprint whose author runs the server for everyone: its address reaches the author's.
        "hosted_by_author": bool(host and host != workspace_id),
        "env_names": list(row.env_names) if row else [],
        "entry": entry_payload(site),
        "releases": [{"version": r.version, "build_id": r.build_id, "image": r.image, "settings": r.settings,
                      "note": r.note, "created_by": r.created_by, "created_at": r.created_at} for r in releases],
    }


async def logs(db: AsyncSession, workspace_id: str, *, tail: int = 200) -> str:
    from packages.core.services.sandbox_sdk.exceptions import SandboxError

    row = (await db.execute(select(WorkspaceServer).where(WorkspaceServer.workspace_id == workspace_id))
           ).scalar_one_or_none()
    if row is None or not row.instance:
        return ""
    try:
        async with _client(row.instance["base_url"]) as client:
            return await client.server_logs(row.instance["server_id"], tail=tail)
    except SandboxError:
        return ""
