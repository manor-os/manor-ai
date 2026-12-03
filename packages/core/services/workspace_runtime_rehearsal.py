"""Rehearse a change to a Workspace's own database or service on a copy of its data.

Every structure change and every service release runs here first:

1. a copy of the Workspace's database (its rows too, up to a size);
2. the new structure changes applied to the copy;
3. the service (the new release, or the one in use when only the structure
   changes) started on the copy and its acceptance scenarios run in order;
4. the copy and its container removed, and the outcome recorded.

Only a passing rehearsal lets the change reach the Workspace. A failing one
leaves the Workspace exactly as it was and says what failed.

A Blueprint install with a service is rehearsed the same way before the new
Workspace is written (``rehearse_new``), on an empty database: nothing to
copy, nothing to replay.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from packages.core.models.workspace_runtime import WorkspaceRehearsal
from packages.core.services import workspace_database
from packages.core.services import workspace_service_runner as runner
from packages.core.workspace_service.spec import Scenario, ServiceSpec

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]


@dataclass
class RehearsalReport:
    id: str
    passed: bool
    with_data: bool
    steps: list[dict[str, Any]] = field(default_factory=list)

    def failure(self) -> dict[str, Any] | None:
        return next((step for step in self.steps if not step["ok"]), None)

    def summary(self) -> str:
        failed = self.failure()
        if failed is None:
            return f"Rehearsal passed: {len(self.steps)} steps on a copy {'with' if self.with_data else 'without'} data."
        return f"Rehearsal failed at {failed['name']}: {failed.get('detail') or 'see the report'}"


def _contains(expected: dict[str, Any], actual: Any) -> str | None:
    """Why ``actual`` lacks what ``expected`` names, or None."""
    if not expected:
        return None
    if not isinstance(actual, dict):
        return "the answer is not a JSON object"
    for key, value in expected.items():
        if key not in actual:
            return f"the answer has no {key!r}"
        if actual[key] != value:
            return f"{key!r} is {json.dumps(actual[key], default=str, ensure_ascii=False)}, expected {json.dumps(value, ensure_ascii=False)}"
    return None


async def _ask(session_factory: SessionFactory, instance: dict[str, Any], request: dict[str, Any], *,
               environment: dict[str, str], copy_id: str) -> dict[str, Any]:
    """One request to the copy's service; what it logged is kept under the Workspace, marked as a rehearsal."""
    answer = await runner._run_in(instance, request, environment=environment, workspace_id=copy_id)
    await runner._keep_log(session_factory, workspace_id=copy_id, version=None, lines=answer.get("log_lines") or [])
    return answer


async def _scenarios(
    session_factory: SessionFactory, instance: dict[str, Any], scenarios: Sequence[Scenario], spec: ServiceSpec, *,
    environment: dict[str, str], copy_id: str,
) -> list[dict[str, Any]]:
    steps = []
    for scenario in scenarios:
        endpoint = spec.endpoint(scenario.endpoint)
        if endpoint is None:
            steps.append({"name": f"scenario: {scenario.name}", "ok": False,
                          "detail": f"{scenario.endpoint!r} is not an endpoint of this release"})
            break
        try:
            request = {
                "method": endpoint.method, "path": runner._path(endpoint, scenario.path_values),
                "query": runner.urlencode(scenario.query, doseq=True), "body": scenario.body,
                "headers": {"x-manor-run": "rehearsal"}, "timeout": 30,
            }
            answer = await _ask(session_factory, instance, request, environment=environment, copy_id=copy_id)
        except runner.WorkspaceServiceError as exc:
            steps.append({"name": f"scenario: {scenario.name}", "ok": False, "detail": exc.message})
            break
        if not answer.get("ok"):
            steps.append({"name": f"scenario: {scenario.name}", "ok": False,
                          "detail": answer.get("message"), "log": str(answer.get("log") or "")[-2000:]})
            break
        status, body = answer.get("status"), answer.get("body")
        problem = (
            f"status {status}, expected {scenario.expect_status}" if status != scenario.expect_status
            else _contains(scenario.expect_body, body)
        )
        step = {"name": f"scenario: {scenario.name}", "ok": problem is None, "status": status}
        if problem:
            step["detail"] = problem
            step["answer"] = json.dumps(body, default=str, ensure_ascii=False)[:1000]
        steps.append(step)
        if problem:
            break
    return steps


REPLAYS = 10


async def _recent_reads(session_factory: SessionFactory, workspace_id: str, spec: ServiceSpec) -> list[tuple[str, str]]:
    """Read requests that really happened lately and succeeded: (endpoint, path), newest first.

    Replaying them on the copy needs nothing from the developer and changes
    nothing, and it is what catches a structure change that breaks a service
    nobody wrote scenarios for.
    """
    from sqlalchemy import select

    from packages.core.models.workspace_runtime import WorkspaceServiceLog

    readable = {endpoint.name for endpoint in spec.endpoints if endpoint.effect == "read"}
    if not readable:
        return []
    async with session_factory() as db:
        rows = (await db.execute(
            select(WorkspaceServiceLog.endpoint, WorkspaceServiceLog.text)
            .where(
                WorkspaceServiceLog.workspace_id == workspace_id,
                WorkspaceServiceLog.event == "request",
                WorkspaceServiceLog.status < 400,
                WorkspaceServiceLog.endpoint.in_(readable),
                WorkspaceServiceLog.text.like("GET /%"),
                (WorkspaceServiceLog.run.is_(None)) | (WorkspaceServiceLog.run != "rehearsal"),
            )
            .order_by(WorkspaceServiceLog.at.desc())
            .limit(200)
        )).all()
    seen: list[tuple[str, str]] = []
    for endpoint, text in rows:
        path = text.split(" ", 1)[1]
        if (endpoint, path) not in seen:
            seen.append((endpoint, path))
        if len(seen) >= REPLAYS:
            break
    return seen


async def _replays(
    session_factory: SessionFactory, instance: dict[str, Any], reads: Sequence[tuple[str, str]], *,
    environment: dict[str, str], copy_id: str,
) -> list[dict[str, Any]]:
    steps = []
    for endpoint, path in reads:
        name = f"replay: GET {path}"
        try:
            answer = await _ask(
                session_factory, instance, {"method": "GET", "path": path, "query": "", "body": None,
                                            "headers": {"x-manor-run": "rehearsal"}, "timeout": 30},
                environment=environment, copy_id=copy_id,
            )
        except runner.WorkspaceServiceError as exc:
            steps.append({"name": name, "ok": False, "detail": exc.message})
            break
        status = answer.get("status")
        # It succeeded on the Workspace. On the copy a missing row may say 404 now; a server error never may.
        if not answer.get("ok") or (isinstance(status, int) and status >= 500):
            steps.append({"name": name, "ok": False,
                          "detail": f"{endpoint} answered {status or answer.get('code')} on the changed copy",
                          "log": str(answer.get("log") or "")[-2000:]})
            break
        steps.append({"name": name, "ok": True, "status": status})
    return steps


async def rehearse(
    session_factory: SessionFactory, *, workspace_id: str, cause: str,
    migrations: Sequence[workspace_database.Migration] | None = None,
    spec: ServiceSpec | None = None, requested_by: str | None = None,
) -> RehearsalReport:
    """Rehearse a structure change and/or a service release on a copy of the Workspace's data."""
    async with session_factory() as db:
        live = await workspace_database.get_runtime(db, workspace_id)
        if live is None or live.status != "ready":
            raise workspace_database.WorkspaceDatabaseError("no_database", "This Workspace does not have its own database.")
        entity_id = live.entity_id
        service = spec or await runner.current_spec(db, workspace_id)
        record = WorkspaceRehearsal(entity_id=entity_id, workspace_id=workspace_id, cause=cause, requested_by=requested_by)
        db.add(record)
        await db.commit()
        report = RehearsalReport(id=record.id, passed=False, with_data=False)

    copy_id: str | None = None
    try:
        async with session_factory() as db:
            copy_id, report.with_data = await workspace_database.make_copy(db, workspace_id=workspace_id)
            await db.commit()
        report.steps.append({"name": "copy", "ok": True,
                             "detail": "rows copied" if report.with_data else "too large to copy rows: structure only"})
        await _exercise(session_factory, report, copy_id=copy_id, entity_id=entity_id, migrations=migrations,
                        service=service, replay_from=workspace_id)
        return report
    finally:
        await _remove(session_factory, copy_id, workspace_id)
        async with session_factory() as db:
            row = await db.get(WorkspaceRehearsal, report.id)
            if row is not None:
                row.passed, row.with_data = report.passed, report.with_data
                row.steps, row.finished_at = report.steps, datetime.now(timezone.utc)
                await db.commit()


async def rehearse_new(
    session_factory: SessionFactory, *, entity_id: str, workspace_id: str,
    migrations: Sequence[workspace_database.Migration], spec: ServiceSpec,
) -> RehearsalReport:
    """Rehearse a Workspace that is being created (a Blueprint install) before it is written.

    The structure goes onto an empty database of its own, the service starts on
    it and the scenarios marked ``on_install`` run (the others check rows a
    new Workspace does not have yet). There is nothing to copy and no request to
    replay. ``workspace_id`` is the id the new Workspace will have: the
    service's log lines are kept under it. Nothing is recorded here; the
    caller keeps the report with the install (``WorkspaceRehearsal`` row), so
    a refused or simulated install leaves no record behind.
    """
    from packages.core.models.base import generate_ulid

    report = RehearsalReport(id=generate_ulid(), passed=False, with_data=False)
    scratch_id: str | None = None
    try:
        async with session_factory() as db:
            scratch_id = generate_ulid()
            scratch = await workspace_database.provision(
                db, workspace_id=scratch_id, entity_id=entity_id, check_company_rules=False,
            )
            scratch.rehearsal_of = workspace_id
            await db.commit()
        report.steps.append({"name": "empty database", "ok": True})
        # Only the checks that hold without rows; the others are written against a Workspace's data.
        kept = tuple(scenario for scenario in spec.scenarios if scenario.on_install)
        await _exercise(session_factory, report, copy_id=scratch_id, entity_id=entity_id,
                        migrations=migrations, service=replace(spec, scenarios=kept), replay_from=None)
        skipped = len(spec.scenarios) - len(kept)
        if report.passed and skipped:
            report.steps.append({"name": "other scenarios", "ok": True,
                                 "detail": f"{skipped} not run: they check existing data (on_install not set)"})
        return report
    finally:
        await _remove(session_factory, scratch_id, workspace_id)


async def _exercise(
    session_factory: SessionFactory, report: RehearsalReport, *, copy_id: str, entity_id: str,
    migrations: Sequence[workspace_database.Migration] | None, service: ServiceSpec | None,
    replay_from: str | None,
) -> None:
    """Structure changes, then the service and its scenarios, then recent reads, on ``copy_id``.

    Stops at the first failed step; sets ``report.passed``.
    """
    instance: dict[str, Any] | None = None
    try:
        if migrations:
            try:
                async with session_factory() as db:
                    applied = await workspace_database.apply_migrations(db, workspace_id=copy_id, migrations=migrations)
                    await db.commit()
                report.steps.append({"name": "structure changes", "ok": True, "detail": f"applied {applied or 'none'}"})
            except workspace_database.WorkspaceDatabaseError as exc:
                report.steps.append({"name": "structure changes", "ok": False, "detail": exc.message})
                return

        if service is not None and runner.unavailable_reason() is None:
            try:
                instance = await runner._start_checked(
                    session_factory, entity_id=entity_id, workspace_id=copy_id, spec=service, version=0,
                )
                report.steps.append({"name": "service starts", "ok": True})
            except runner.WorkspaceServiceError as exc:
                report.steps.append({"name": "service starts", "ok": False, "detail": exc.message,
                                     "log": exc.log[-2000:]})
                return
            async with session_factory() as db:
                environment = await runner._environment(db, copy_id)
            report.steps.extend(await _scenarios(
                session_factory, instance, service.scenarios, service, environment=environment, copy_id=copy_id,
            ))
            if replay_from and all(step["ok"] for step in report.steps):
                report.steps.extend(await _replays(
                    session_factory, instance, await _recent_reads(session_factory, replay_from, service),
                    environment=environment, copy_id=copy_id,
                ))
        elif service is not None:
            report.steps.append({"name": "service starts", "ok": True,
                                 "detail": "not run: Workspace services are not turned on here"})
    finally:
        report.passed = bool(report.steps) and all(step["ok"] for step in report.steps)
        if instance is not None:
            await runner.discard_one_shot_sandbox(instance["sandbox_id"])


async def _remove(session_factory: SessionFactory, copy_id: str | None, workspace_id: str) -> None:
    if copy_id is None:
        return
    try:
        async with session_factory() as db:
            await workspace_database.drop(db, workspace_id=copy_id)
            await db.commit()
    except Exception:  # noqa: BLE001 - the nightly sweep removes a copy left behind
        logger.warning("[rehearsal] copy %s of %s not removed", copy_id, workspace_id, exc_info=True)


async def list_rehearsals(db, workspace_id: str, *, limit: int = 20) -> list[WorkspaceRehearsal]:
    from sqlalchemy import select

    return list((await db.execute(
        select(WorkspaceRehearsal).where(WorkspaceRehearsal.workspace_id == workspace_id)
        .order_by(WorkspaceRehearsal.started_at.desc()).limit(limit)
    )).scalars())
