"""Run a Workspace's own service: release it, wake it, call it, put it away.

A service is the Workspace's own backend code on the platform's skeleton
(``packages/core/workspace_service``), running in a container of its own that
holds nothing but that code and this Workspace's database address. The
container comes from the shared sandbox admission as a ONE_SHOT container of
a dedicated runner pool; the Workspace's runtime record is what remembers it.

* **Asleep and awake.** Nothing runs until a call. A call finds no container
  (or a dead one), starts one, and goes through. A container nobody calls is
  reclaimed by the runner's idle reaper, which is all that "sleep" is.
* **One way in.** The service listens on its container's loopback only. A
  call runs the platform's ``manor_call.py`` inside the container, which also
  starts the process again if it has died.
* **Releases.** A release is started and checked beside the running one, and
  becomes the Workspace's version only if it is healthy. Going back to an
  earlier release takes the same road.

No transaction is held while a container starts: that can take minutes.

Off unless ``WORKSPACE_SERVICE_RUNNER_POOL`` is set, and in cloud mode also
unless the Workspace data database is on a cluster of its own, because these
containers hold credentials for it and run code the platform did not write.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.config import get_settings
from packages.core.models.workspace_runtime import WorkspaceRuntime, WorkspaceServiceRelease
from packages.core.services import workspace_database
from packages.core.services.sandbox_session_service import (
    SandboxBinding,
    SandboxBundle,
    SandboxLifetime,
    SandboxOwner,
    SandboxSession,
    admit_sandbox,
    discard_one_shot_sandbox,
    sandbox_client_for,
    sandbox_exec_queue_params,
)
from packages.core.workspace_service.spec import Endpoint, ServiceSpec, ServiceSpecError, parse_service_spec

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]

_SKELETON = Path(__file__).resolve().parents[1] / "workspace_service" / "skeleton"
# Baked into the sandbox image (sandbox_toolset.toml, py-postgres). On an image
# without it, manor_call.py installs this once into the container.
_DRIVER = "psycopg2-binary==2.9.10"
SERVICE_PORT = 8000
LOG_PATH = "/tmp/manor-service.log"
CALL_TIMEOUT_SECONDS = 30
START_ALLOWANCE_SECONDS = 45
MAX_REQUEST_BYTES = 60_000
# How long others wait for the caller that is starting the container; past it
# that caller is taken to have died and the next one starts it.
STARTING_LEASE = timedelta(minutes=10)
_WAIT_FOR_STARTER_SECONDS = 120
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
# Log lines are kept this long, then the nightly purge removes them.
SERVICE_LOG_RETENTION = timedelta(days=7)
_LOG_TEXT_CHARS = 2000


class WorkspaceServiceError(Exception):
    """Something about a Workspace's service the caller can act on."""

    def __init__(self, code: str, message: str, *, log: str = "", rehearsal: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.log, self.rehearsal = code, message, log, rehearsal


@dataclass(frozen=True)
class CallResult:
    status: int
    body: Any
    version: int
    milliseconds: int
    woke: bool


class _ContainerGone(Exception):
    """The container the record names cannot be reached any more."""


# ── Availability and what a container is given ────────────────────────


def unavailable_reason() -> str | None:
    settings = get_settings()
    if not settings.WORKSPACE_SERVICE_RUNNER_POOL:
        return "Workspace services are not turned on for this installation."
    if os.getenv("DEPLOYMENT_MODE", "oss").strip().lower() == "cloud" and not os.getenv(
        "WORKSPACE_DATA_DATABASE_URL", ""
    ).strip():
        return "Workspace services need the Workspace data database on a cluster of its own."
    return None


def _require_available() -> None:
    reason = unavailable_reason()
    if reason:
        raise WorkspaceServiceError("service_not_configured", reason)


def skeleton_digest() -> str:
    """Which version of the platform's skeleton a container was started with.

    A container on an older skeleton is replaced at the next call, so a fix to
    the skeleton reaches every running service without a new release.
    """
    material = b"".join((_SKELETON / name).read_bytes() for name in ("manor_service.py", "manor_call.py"))
    return hashlib.sha256(material + _DRIVER.encode()).hexdigest()[:16]


def _fingerprint(spec: ServiceSpec) -> str:
    return hashlib.sha256(json.dumps(spec.as_dict(), sort_keys=True).encode()).hexdigest()


def _files(spec: ServiceSpec) -> dict[str, str]:
    return {
        **spec.files,
        "manor_service.py": (_SKELETON / "manor_service.py").read_text(),
        "manor_call.py": (_SKELETON / "manor_call.py").read_text(),
        "service.json": json.dumps({"endpoints": [endpoint.as_dict() for endpoint in spec.endpoints]}),
        # Only the service's own packages: nothing to install at all for most services.
        **({"requirements.txt": "\n".join(spec.requirements) + "\n"} if spec.requirements else {}),
    }


def _bundle(workspace_id: str, spec: ServiceSpec) -> SandboxBundle:
    settings = get_settings()
    isolation_key, isolation_ref = "", None
    if settings.WORKSPACE_SERVICE_CHANNELS:
        from packages.core.workspace_service import channels

        # No network: only its database and the domains it declared.
        isolation_key, isolation_ref = channels.isolation(spec.outbound)
    return SandboxBundle(
        skill_name="workspace_service",
        files=_files(spec),
        source="workspace",
        pool=settings.WORKSPACE_SERVICE_RUNNER_POOL,
        lifetime=SandboxLifetime.ONE_SHOT,
        reuse_scope=f"workspace_service:{workspace_id}",
        config={"memory": settings.WORKSPACE_SERVICE_MEMORY, "cpus": float(settings.WORKSPACE_SERVICE_CPUS)},
        isolation_key=isolation_key,
        isolation_ref=isolation_ref,
    )


async def _environment(db: AsyncSession, workspace_id: str) -> dict[str, str]:
    url = make_url(await workspace_database.service_connection_url(db, workspace_id=workspace_id))
    settings = get_settings()
    seen_as = settings.WORKSPACE_SERVICE_DATABASE_HOST
    if settings.WORKSPACE_SERVICE_CHANNELS:
        from packages.core.workspace_service import channels

        # Its database channel, as the in-container forwarder serves it.
        url = url.set(host=channels.LOCAL_DATABASE_HOST, port=channels.LOCAL_DATABASE_PORT)
    elif seen_as:
        host, _, port = seen_as.partition(":")
        url = url.set(host=host, port=int(port) if port else url.port)
    return {
        "DATABASE_URL": url.render_as_string(hide_password=False),
        "PORT": str(SERVICE_PORT),
        "MANOR_SERVICE_LOG": LOG_PATH,
        "MANOR_SERVICE_DRIVER": _DRIVER,
    }


# ── Containers ────────────────────────────────────────────────────────


async def _admit(*, entity_id: str, workspace_id: str, spec: ServiceSpec, version: int) -> dict[str, Any]:
    outcome = await admit_sandbox(
        owner=SandboxOwner(entity_id=entity_id, user_id="", workspace_id=workspace_id),
        bundle=_bundle(workspace_id, spec),
        binding=SandboxBinding(background_requester=f"workspace_service:{workspace_id}"),
    )
    if not isinstance(outcome, SandboxSession):
        logger.warning("[workspace_service] %s not admitted: %s", workspace_id, getattr(outcome, "message", outcome))
        said = " ".join(str(getattr(outcome, key, "") or "") for key in ("cause", "runner_code", "message"))
        if "runner_outdated" in said:
            # Permanent until the runners are upgraded: never a container with a network instead.
            raise WorkspaceServiceError(
                "service_start_failed",
                "The service could not be started: the machines that run services here cannot isolate "
                "its network yet. Ask the Manor operator to upgrade the sandbox runners.",
            )
        raise WorkspaceServiceError(
            "service_start_failed", "The service could not be started just now. Try again shortly.",
        )
    return {"sandbox_id": outcome.sandbox_id, "workdir": outcome.workdir, "version": version,
            "skeleton": skeleton_digest()}


async def _run_in(
    instance: dict[str, Any], request: dict[str, Any], *, environment: dict[str, str], workspace_id: str,
) -> dict[str, Any]:
    """Run ``manor_call.py`` in the container and return its answer."""
    from packages.core.services.sandbox_queue_service import SandboxRouteNotFoundError
    from packages.core.services.sandbox_sdk.exceptions import SandboxError, SandboxNotFoundError

    encoded = base64.b64encode(json.dumps(request, default=str).encode()).decode()
    timeout = int(request.get("timeout") or CALL_TIMEOUT_SECONDS) + START_ALLOWANCE_SECONDS
    try:
        async with await sandbox_client_for(instance["sandbox_id"]) as client:
            result = await client.exec(
                instance["sandbox_id"], f"python3 manor_call.py {encoded}", timeout=timeout,
                workdir=instance["workdir"], env=environment,
                **{**sandbox_exec_queue_params(work_area=f"workspace_service:{workspace_id}"), "queue_timeout": 30},
            )
    except (SandboxNotFoundError, SandboxRouteNotFoundError) as exc:
        raise _ContainerGone() from exc
    except SandboxError as exc:
        if getattr(exc, "code", "") == "sandbox_lost" or getattr(exc, "status_code", None) == 410:
            raise _ContainerGone() from exc
        logger.warning("[workspace_service] %s call failed in the runner: %s", workspace_id, exc)
        raise WorkspaceServiceError("service_unreachable", "The service could not be reached. Try again.") from exc
    line = (result.stdout or "").strip().splitlines()[-1:] or [""]
    try:
        return json.loads(line[0])
    except ValueError:
        return {"ok": False, "code": "service_unreachable", "message": "The service could not be reached.",
                "log": (result.stderr or result.stdout or "")[-4000:]}


async def _keep_log(
    session_factory: SessionFactory, *, workspace_id: str, version: int | None, lines: list[Any],
) -> None:
    """Keep what the service logged during a call. Never fails the call."""
    from packages.core.models.workspace_runtime import WorkspaceServiceLog

    if not lines:
        return
    try:
        async with session_factory() as db:
            owner = (await db.execute(
                select(WorkspaceRuntime.entity_id, WorkspaceRuntime.rehearsal_of)
                .where(WorkspaceRuntime.workspace_id == workspace_id)
            )).first()
            if owner is None:
                return
            entity_id, rehearsal_of = owner
            rehearsal_run = None
            if rehearsal_of:
                # A rehearsal copy's lines belong to the Workspace it copies: they are what explains a refusal.
                workspace_id, rehearsal_run = rehearsal_of, "rehearsal"
            for line in lines:
                if not isinstance(line, dict):
                    continue
                try:
                    at = datetime.fromtimestamp(float(line.get("ts")), tz=timezone.utc)
                except (TypeError, ValueError, OverflowError):
                    at = datetime.now(timezone.utc)
                event = str(line.get("event") or "log")[:40]
                text = {
                    "print": line.get("text"), "unhandled": line.get("error"),
                    "refused_to_start": "; ".join(str(p) for p in line.get("problems") or []),
                    "request": f"{line.get('method') or ''} {line.get('path') or ''}".strip(),
                }.get(event, json.dumps({k: v for k, v in line.items() if k not in {"ts", "event"}}, default=str))
                status = line.get("status")
                duration = line.get("ms")
                db.add(WorkspaceServiceLog(
                    entity_id=entity_id, workspace_id=workspace_id, version=version, at=at, event=event,
                    endpoint=(str(line["endpoint"])[:60] if line.get("endpoint") else None),
                    status=int(status) if isinstance(status, (int, float)) else None,
                    duration_ms=float(duration) if isinstance(duration, (int, float)) else None,
                    run=rehearsal_run or (str(line["run"])[:80] if line.get("run") else None),
                    text=(str(text)[:_LOG_TEXT_CHARS] if text else None),
                ))
            await db.commit()
    except Exception:  # noqa: BLE001 - a log that could not be kept never costs the caller its answer
        logger.warning("[workspace_service] %s log lines not kept", workspace_id, exc_info=True)


def _raise_answer(answer: dict[str, Any]) -> None:
    raise WorkspaceServiceError(
        str(answer.get("code") or "service_unreachable"),
        str(answer.get("message") or "The service could not be reached."),
        log=str(answer.get("log") or ""),
    )


async def _start_checked(
    session_factory: SessionFactory, *, entity_id: str, workspace_id: str, spec: ServiceSpec, version: int,
    check: bool = True,
) -> dict[str, Any]:
    """A new container whose service is up and healthy, or an error and nothing left behind.

    ``check=False`` (waking a release already proven healthy) skips the separate
    health call: the first request starts the process itself, which saves one
    command in the container on every wake.
    """
    async with session_factory() as db:
        # Brings the platform's own tables in the Workspace's schema up to date
        # (a database made before one was added lacks it). Changes nothing else.
        await workspace_database.provision(db, workspace_id=workspace_id, entity_id=entity_id)
        await db.commit()
        environment = await _environment(db, workspace_id)
    instance = await _admit(entity_id=entity_id, workspace_id=workspace_id, spec=spec, version=version)
    if not check:
        return instance
    try:
        answer = await _run_in(instance, {"check": True}, environment=environment, workspace_id=workspace_id)
        await _keep_log(session_factory, workspace_id=workspace_id, version=version, lines=answer.get("log_lines") or [])
        if not answer.get("ok"):
            _raise_answer(answer)
    except _ContainerGone:
        await discard_one_shot_sandbox(instance["sandbox_id"])
        raise WorkspaceServiceError("service_start_failed", "The service's container stopped while starting.") from None
    except BaseException:
        await discard_one_shot_sandbox(instance["sandbox_id"])
        raise
    return instance


# ── Records ───────────────────────────────────────────────────────────


async def _release(db: AsyncSession, workspace_id: str, version: int) -> WorkspaceServiceRelease | None:
    return (await db.execute(select(WorkspaceServiceRelease).where(
        WorkspaceServiceRelease.workspace_id == workspace_id, WorkspaceServiceRelease.version == version,
    ))).scalar_one_or_none()


async def _current(db: AsyncSession, workspace_id: str) -> tuple[WorkspaceRuntime, WorkspaceServiceRelease, ServiceSpec]:
    runtime = await workspace_database.get_runtime(db, workspace_id)
    if runtime is None or runtime.service_version is None:
        raise WorkspaceServiceError("no_service", "This Workspace does not have its own service.")
    release = await _release(db, workspace_id, runtime.service_version)
    if release is None:
        raise WorkspaceServiceError("no_service", "The release this Workspace points at is not on record.")
    return runtime, release, parse_service_spec(release.spec)


async def current_spec(db: AsyncSession, workspace_id: str) -> ServiceSpec | None:
    try:
        return (await _current(db, workspace_id))[2]
    except WorkspaceServiceError:
        return None


async def list_releases(db: AsyncSession, workspace_id: str) -> list[WorkspaceServiceRelease]:
    return list((await db.execute(
        select(WorkspaceServiceRelease).where(WorkspaceServiceRelease.workspace_id == workspace_id)
        .order_by(WorkspaceServiceRelease.version.desc())
    )).scalars())


# ── Releasing ─────────────────────────────────────────────────────────


async def deploy(
    session_factory: SessionFactory, *, workspace_id: str, entity_id: str, raw_spec: Any,
    user_id: str | None = None, note: str | None = None,
) -> WorkspaceServiceRelease:
    """Release a new version of the service. It takes over only if it starts healthy."""
    _require_available()
    try:
        spec = parse_service_spec(raw_spec)
    except ServiceSpecError as exc:
        raise WorkspaceServiceError("bad_service", str(exc)) from exc
    if spec is None:
        raise WorkspaceServiceError("bad_service", "There is no service to release.")
    async with session_factory() as db:
        await _require_service_level(db, entity_id=entity_id, workspace_id=workspace_id)

    fingerprint = _fingerprint(spec)
    async with session_factory() as db:
        runtime = await workspace_database.get_runtime(db, workspace_id)
        if runtime is None or runtime.status != "ready":
            raise WorkspaceServiceError("no_database", "Give the Workspace its own database before its own service.")
        if runtime.service_version is not None:
            live = await _release(db, workspace_id, runtime.service_version)
            if live is not None and live.fingerprint == fingerprint:
                return live
        version = 1 + (await db.scalar(
            select(func.max(WorkspaceServiceRelease.version)).where(WorkspaceServiceRelease.workspace_id == workspace_id)
        ) or 0)

    await _rehearse_or_refuse(session_factory, workspace_id=workspace_id, spec=spec, cause="service_release",
                              requested_by=user_id)
    instance = await _start_checked(
        session_factory, entity_id=entity_id, workspace_id=workspace_id, spec=spec, version=version,
    )
    release = WorkspaceServiceRelease(
        entity_id=entity_id, workspace_id=workspace_id, version=version, spec=spec.as_dict(),
        fingerprint=fingerprint, note=note, created_by=user_id,
    )
    try:
        previous = await _take_over(session_factory, workspace_id, instance, release=release)
    except BaseException:
        await discard_one_shot_sandbox(instance["sandbox_id"])
        raise
    if previous:
        await discard_one_shot_sandbox(previous)
    return release


async def _rehearse_or_refuse(
    session_factory: SessionFactory, *, workspace_id: str, spec: ServiceSpec, cause: str,
    requested_by: str | None = None,
) -> None:
    from packages.core.services.workspace_runtime_rehearsal import rehearse

    report = await rehearse(session_factory, workspace_id=workspace_id, cause=cause, spec=spec, requested_by=requested_by)
    if not report.passed:
        failed = report.failure() or {}
        raise WorkspaceServiceError(
            "rehearsal_failed", report.summary(), log=str(failed.get("log") or ""),
            rehearsal={"id": report.id, "with_data": report.with_data, "steps": report.steps},
        )


async def switch_to(session_factory: SessionFactory, *, workspace_id: str, version: int) -> int:
    """Go back (or forward) to a release on record, by the same road: started, checked, then switched."""
    _require_available()
    async with session_factory() as db:
        runtime, _, _ = await _current(db, workspace_id)
        if runtime.service_version == version:
            return version
        release = await _release(db, workspace_id, version)
        if release is None:
            raise WorkspaceServiceError("no_such_release", "There is no release with that number.")
        entity_id, spec = runtime.entity_id, parse_service_spec(release.spec)
    # An earlier release may not fit the structure the database has now.
    await _rehearse_or_refuse(session_factory, workspace_id=workspace_id, spec=spec, cause="service_switch")
    instance = await _start_checked(
        session_factory, entity_id=entity_id, workspace_id=workspace_id, spec=spec, version=version,
    )
    try:
        previous = await _take_over(session_factory, workspace_id, instance)
    except BaseException:
        await discard_one_shot_sandbox(instance["sandbox_id"])
        raise
    if previous:
        await discard_one_shot_sandbox(previous)
    return version


async def _take_over(
    session_factory: SessionFactory, workspace_id: str, instance: dict[str, Any],
    *, release: WorkspaceServiceRelease | None = None,
) -> str | None:
    """Point the Workspace at ``instance``; returns the container it replaces."""
    async with session_factory() as db:
        runtime = (await db.execute(
            select(WorkspaceRuntime).where(WorkspaceRuntime.workspace_id == workspace_id).with_for_update()
        )).scalar_one_or_none()
        if runtime is None:
            raise WorkspaceServiceError("no_database", "The Workspace's database was removed meanwhile.")
        if release is not None:
            if await _release(db, workspace_id, release.version) is not None:
                raise WorkspaceServiceError("release_conflict", "Another release was made at the same time. Try again.")
            db.add(release)
        previous = (runtime.service_instance or {}).get("sandbox_id")
        runtime.service_version = instance["version"]
        runtime.service_instance = instance
        runtime.service_starting_at = None
        runtime.level = max(runtime.level or 1, 2)
        await db.commit()
        return previous


async def _require_service_level(db: AsyncSession, *, entity_id: str, workspace_id: str) -> None:
    """A service is level 2: refused when the company's highest allowed level is lower."""
    from packages.core.services.company_rules import CompanyRuleError, require_level

    try:
        await require_level(db, entity_id=entity_id, level=2, workspace_id=workspace_id)
    except CompanyRuleError as exc:
        raise WorkspaceServiceError(exc.code, exc.message) from None


async def record_release(
    db: AsyncSession, *, workspace_id: str, entity_id: str, spec: ServiceSpec,
    user_id: str | None = None, note: str | None = None,
) -> tuple[int | None, int]:
    """Point the Workspace at ``spec`` inside the caller's transaction; start nothing.

    For a Blueprint install or upgrade, which must not hold a transaction open
    while a container starts: the service is left asleep and wakes at its
    first call, on this release. Returns (the version it pointed at before, now).
    The same code as the release in use changes nothing.
    """
    await _require_service_level(db, entity_id=entity_id, workspace_id=workspace_id)
    runtime = (await db.execute(
        select(WorkspaceRuntime).where(WorkspaceRuntime.workspace_id == workspace_id).with_for_update()
    )).scalar_one_or_none()
    if runtime is None:
        raise WorkspaceServiceError("no_database", "Give the Workspace its own database before its own service.")
    before = runtime.service_version
    fingerprint = _fingerprint(spec)
    if before is not None:
        live = await _release(db, workspace_id, before)
        if live is not None and live.fingerprint == fingerprint:
            return before, before
    version = 1 + (await db.scalar(
        select(func.max(WorkspaceServiceRelease.version)).where(WorkspaceServiceRelease.workspace_id == workspace_id)
    ) or 0)
    db.add(WorkspaceServiceRelease(
        entity_id=entity_id, workspace_id=workspace_id, version=version, spec=spec.as_dict(),
        fingerprint=fingerprint, note=note, created_by=user_id,
    ))
    runtime.service_version = version
    runtime.level = max(runtime.level or 1, 2)
    await db.flush()
    return before, version


async def point_at(db: AsyncSession, *, workspace_id: str, version: int | None) -> None:
    """Point the Workspace at a release on record (None: no service), inside the caller's transaction.

    The container on another release is replaced at the next call.
    """
    runtime = (await db.execute(
        select(WorkspaceRuntime).where(WorkspaceRuntime.workspace_id == workspace_id).with_for_update()
    )).scalar_one_or_none()
    if runtime is None:
        return
    if version is not None and await _release(db, workspace_id, version) is None:
        raise WorkspaceServiceError("no_such_release", "There is no release with that number.")
    runtime.service_version = version
    await db.flush()


def describe_change(before: ServiceSpec | None, after: ServiceSpec) -> list[str]:
    """What a new release changes, in a few short lines for a review."""
    if before is None:
        lines = [f"new service: {', '.join(endpoint.name for endpoint in after.endpoints)}"]
        if after.outbound:
            lines.append("outbound domains: " + ", ".join(after.outbound))
        return lines
    old = {endpoint.name: endpoint for endpoint in before.endpoints}
    new = {endpoint.name: endpoint for endpoint in after.endpoints}
    lines = [f"endpoint added: {name} ({new[name].effect})" for name in sorted(set(new) - set(old))]
    lines += [f"endpoint removed: {name}" for name in sorted(set(old) - set(new))]
    lines += [f"endpoint changed: {name}" for name in sorted(set(old) & set(new)) if old[name] != new[name]]
    if before.files != after.files:
        lines.append("code changed: " + ", ".join(sorted(
            name for name in set(before.files) | set(after.files) if before.files.get(name) != after.files.get(name)
        )))
    if before.requirements != after.requirements:
        lines.append("requirements changed")
    added = sorted(set(after.outbound) - set(before.outbound))
    removed = sorted(set(before.outbound) - set(after.outbound))
    if added:
        lines.append("outbound domains added: " + ", ".join(added))
    if removed:
        lines.append("outbound domains removed: " + ", ".join(removed))
    return lines


def spec_fingerprint(spec: ServiceSpec) -> str:
    return _fingerprint(spec)


# ── Waking and calling ────────────────────────────────────────────────


async def _forget(session_factory: SessionFactory, workspace_id: str, instance: dict[str, Any]) -> None:
    """Drop a container that is gone, unless something newer took its place."""
    async with session_factory() as db:
        await db.execute(
            update(WorkspaceRuntime)
            .where(
                WorkspaceRuntime.workspace_id == workspace_id,
                WorkspaceRuntime.service_instance["sandbox_id"].astext == instance["sandbox_id"],
            )
            .values(service_instance=None)
        )
        await db.commit()


async def _awake(session_factory: SessionFactory, workspace_id: str) -> tuple[dict[str, Any], ServiceSpec, bool]:
    """The container to call, starting one when the service is asleep.

    One caller starts it; the others wait for that one.
    """
    deadline = time.monotonic() + _WAIT_FOR_STARTER_SECONDS
    while True:
        async with session_factory() as db:
            runtime, release, spec = await _current(db, workspace_id)
            entity_id, version = runtime.entity_id, release.version
            instance = runtime_instance = runtime.service_instance
            if instance and instance.get("version") == version and instance.get("skeleton") == skeleton_digest():
                return instance, spec, False
            now = datetime.now(timezone.utc)
            claimed = (await db.execute(
                update(WorkspaceRuntime)
                .where(
                    WorkspaceRuntime.workspace_id == workspace_id,
                    WorkspaceRuntime.service_version == version,
                    or_(
                        WorkspaceRuntime.service_instance.is_(None),
                        WorkspaceRuntime.service_instance["version"].as_integer() != version,
                        WorkspaceRuntime.service_instance["skeleton"].astext.is_distinct_from(skeleton_digest()),
                    ),
                    or_(
                        WorkspaceRuntime.service_starting_at.is_(None),
                        WorkspaceRuntime.service_starting_at < now - STARTING_LEASE,
                    ),
                )
                .values(service_starting_at=now)
                .returning(WorkspaceRuntime.id)
            )).first() is not None
            await db.commit()
        if claimed:
            break
        if time.monotonic() > deadline:
            raise WorkspaceServiceError("service_starting", "The service is still starting. Try again shortly.")
        await asyncio.sleep(0.5)

    try:
        instance = await _start_checked(
            session_factory, entity_id=entity_id, workspace_id=workspace_id, spec=spec, version=version, check=False,
        )
    except BaseException:
        async with session_factory() as db:
            await db.execute(
                update(WorkspaceRuntime)
                .where(WorkspaceRuntime.workspace_id == workspace_id, WorkspaceRuntime.service_starting_at == now)
                .values(service_starting_at=None)
            )
            await db.commit()
        raise
    async with session_factory() as db:
        kept = (await db.execute(
            update(WorkspaceRuntime)
            .where(
                WorkspaceRuntime.workspace_id == workspace_id,
                WorkspaceRuntime.service_version == version,
                WorkspaceRuntime.service_starting_at == now,
            )
            .values(service_instance=instance, service_starting_at=None)
            .returning(WorkspaceRuntime.id)
        )).first() is not None
        await db.commit()
    stale = (runtime_instance or {}).get("sandbox_id")
    if kept and stale and stale != instance["sandbox_id"]:
        # The container it replaces (an older skeleton or release) is put away.
        await discard_one_shot_sandbox(stale)
    if not kept:
        # A release took over while this one was starting: use that one.
        await discard_one_shot_sandbox(instance["sandbox_id"])
        return await _awake(session_factory, workspace_id)
    return instance, spec, True


def _path(endpoint: Endpoint, params: dict[str, Any]) -> str:
    def fill(match: re.Match) -> str:
        value = params.get(match.group(1))
        text = "" if value is None else str(value)
        # "." and ".." survive quoting and would mean another path.
        if text in {"", ".", ".."}:
            raise WorkspaceServiceError("missing_param", f"{endpoint.name} needs a usable value for {match.group(1)!r}.")
        return quote(text, safe="")

    return _PLACEHOLDER.sub(fill, endpoint.path)


async def call(
    session_factory: SessionFactory, *, workspace_id: str, endpoint_name: str,
    params: dict[str, Any] | None = None, query: dict[str, Any] | None = None, body: Any = None,
    idempotency_key: str | None = None, run_id: str | None = None, timeout: int = CALL_TIMEOUT_SECONDS,
) -> CallResult:
    """Call one declared endpoint of the Workspace's service, waking it if it is asleep.

    An answer with an error status is an answer. ``WorkspaceServiceError``
    means the service could not be asked, or it is unknown whether it acted.
    """
    _require_available()
    started = time.monotonic()
    async with session_factory() as db:
        _, _, spec = await _current(db, workspace_id)
        environment = await _environment(db, workspace_id)
    for attempt in range(2):
        endpoint = spec.endpoint(endpoint_name)
        if endpoint is None:
            raise WorkspaceServiceError("no_such_endpoint", f"This Workspace's service has no endpoint {endpoint_name!r}.")
        headers = {}
        if run_id:
            headers["x-manor-run"] = str(run_id)[:80]
        if idempotency_key:
            headers["idempotency-key"] = str(idempotency_key)[:200]
        request = {
            "method": endpoint.method, "path": _path(endpoint, params or {}),
            "query": urlencode(query or {}, doseq=True), "body": body, "headers": headers,
            "timeout": max(1, min(int(timeout), 300)),
        }
        if len(json.dumps(request, default=str).encode()) > MAX_REQUEST_BYTES:
            raise WorkspaceServiceError("request_too_large", "The request is too large.")
        instance, spec, woke = await _awake(session_factory, workspace_id)
        if spec.endpoint(endpoint_name) != endpoint:
            continue  # a release took over meanwhile: ask again against its declaration
        try:
            answer = await _run_in(instance, request, environment=environment, workspace_id=workspace_id)
        except _ContainerGone:
            # The runner put it away before the request ran: nothing happened, so wake and ask again.
            await _forget(session_factory, workspace_id, instance)
            continue
        await _keep_log(
            session_factory, workspace_id=workspace_id, version=instance["version"], lines=answer.get("log_lines") or [],
        )
        if not answer.get("ok"):
            _raise_answer(answer)
        return CallResult(
            status=int(answer["status"]), body=answer.get("body"), version=instance["version"],
            milliseconds=int((time.monotonic() - started) * 1000), woke=woke or attempt > 0,
        )
    raise WorkspaceServiceError("service_unreachable", "The service could not be reached. Try again.")


async def read_log(
    session_factory: SessionFactory, *, workspace_id: str, limit: int = 200, since: datetime | None = None,
) -> list[dict[str, Any]]:
    """The newest log lines kept for the Workspace's service, newest last. Asleep or awake."""
    from packages.core.models.workspace_runtime import WorkspaceServiceLog

    query = select(WorkspaceServiceLog).where(WorkspaceServiceLog.workspace_id == workspace_id)
    if since is not None:
        query = query.where(WorkspaceServiceLog.at >= since)
    async with session_factory() as db:
        rows = (await db.execute(
            query.order_by(WorkspaceServiceLog.at.desc(), WorkspaceServiceLog.id.desc())
            .limit(max(1, min(int(limit), 1000)))
        )).scalars().all()
    return [
        {"ts": row.at.timestamp(), "event": row.event, "endpoint": row.endpoint, "status": row.status,
         "ms": row.duration_ms, "run": row.run, "text": row.text, "version": row.version}
        for row in reversed(rows)
    ]


async def prune_logs(db: AsyncSession, *, older_than: timedelta = SERVICE_LOG_RETENTION) -> int:
    """Remove log lines past their keeping time. Returns how many."""
    from packages.core.models.workspace_runtime import WorkspaceServiceLog

    result = await db.execute(
        sa_delete(WorkspaceServiceLog).where(WorkspaceServiceLog.at < datetime.now(timezone.utc) - older_than)
    )
    return int(result.rowcount or 0)


async def is_awake(session_factory: SessionFactory, *, workspace_id: str) -> bool:
    """Whether a container is running the service right now, asking the runner.

    The record lags the runner: the idle reaper puts a container away without
    telling the platform. A container the runner no longer has is forgotten here.
    """
    from packages.core.services.sandbox_queue_service import SandboxRouteNotFoundError
    from packages.core.services.sandbox_sdk.exceptions import SandboxError, SandboxNotFoundError

    async with session_factory() as db:
        runtime = await workspace_database.get_runtime(db, workspace_id)
        instance = runtime.service_instance if runtime else None
    if not instance:
        return False
    try:
        async with await sandbox_client_for(instance["sandbox_id"]) as client:
            await client.status(instance["sandbox_id"])
    except (SandboxNotFoundError, SandboxRouteNotFoundError):
        await _forget(session_factory, workspace_id, instance)
        return False
    except SandboxError:
        return True  # the runner did not answer; the record is the best there is
    return True


async def sleep(session_factory: SessionFactory, *, workspace_id: str) -> bool:
    """Put the running container away now. The next call wakes the service again."""
    async with session_factory() as db:
        runtime = await workspace_database.get_runtime(db, workspace_id)
        instance = runtime.service_instance if runtime else None
    if not instance:
        return False
    await _forget(session_factory, workspace_id, instance)
    await discard_one_shot_sandbox(instance["sandbox_id"])
    return True


async def remove(db: AsyncSession, *, workspace_id: str) -> None:
    """Stop the service and delete its releases, for a Workspace being removed for good."""
    runtime = await workspace_database.get_runtime(db, workspace_id)
    sandbox_id = ((runtime.service_instance or {}) if runtime else {}).get("sandbox_id")
    if sandbox_id:
        await discard_one_shot_sandbox(sandbox_id, db=db)
    from packages.core.models.workspace_runtime import WorkspaceServiceLog

    await db.execute(sa_delete(WorkspaceServiceLog).where(WorkspaceServiceLog.workspace_id == workspace_id))
    await db.execute(sa_delete(WorkspaceServiceRelease).where(WorkspaceServiceRelease.workspace_id == workspace_id))
