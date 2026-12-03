"""A Workspace's own database: set it up, change its structure, look at its data.

These routes are for the people who build and run a Workspace, so every one
of them needs the right to change it. Looking at a table and running a query
always use the Workspace's read-only database role, and each is recorded in
the audit log with who looked and at what.
"""
from __future__ import annotations

import csv
import io
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.deps import get_current_user, require_workspace_writable
from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.models.workspace import Workspace
from packages.core.models.workspace_runtime import WorkspaceRuntimeMigration
from packages.core.services import workspace_database as wsdb
from packages.core.services.audit_service import log_action

router = APIRouter(prefix="/api/v1/workspaces", tags=["workspaces"])

_NOT_FOUND = {"no_database", "no_such_table"}
_CONFLICT = {"database_not_ready", "migration_changed", "migrations_behind"}


class MigrationBody(BaseModel):
    version: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=120)
    up_sql: str = Field(min_length=1)
    down_sql: str = Field(min_length=1)


class ApplyMigrationsRequest(BaseModel):
    """Every structure change of the Workspace, from the first one, in order."""

    migrations: list[MigrationBody] = Field(min_length=1, max_length=500)


class RevertRequest(BaseModel):
    version: int = Field(ge=0)


class QueryRequest(BaseModel):
    sql: str = Field(min_length=1, max_length=wsdb.MAX_STATEMENT_CHARS)
    params: list[Any] = Field(default_factory=list, max_length=100)
    limit: int = Field(default=100, ge=1, le=wsdb.READ_ROW_LIMIT)


def _http(error: wsdb.WorkspaceDatabaseError) -> HTTPException:
    status = 404 if error.code in _NOT_FOUND else 409 if error.code in _CONFLICT else (
        403 if error.code == "company_rule" else 402 if error.code == "plan_required" else 422)
    return HTTPException(status, {"code": error.code, "message": error.message})


async def _workspace(db: AsyncSession, user: User, workspace_id: str) -> Workspace:
    await require_workspace_writable(db, user, workspace_id)
    workspace = (await db.execute(select(Workspace).where(Workspace.id == workspace_id))).scalar_one_or_none()
    if workspace is None:
        raise HTTPException(404, "Workspace not found")
    return workspace


async def _audit(db: AsyncSession, user: User, workspace: Workspace, action: str, **details: Any) -> None:
    await log_action(
        db, workspace.entity_id, f"workspace_database.{action}", "workspace", workspace.id,
        user_id=user.id, details=details,
    )


async def _state(db: AsyncSession, workspace_id: str) -> dict[str, Any]:
    runtime = await wsdb.get_runtime(db, workspace_id)
    if runtime is None:
        return {
            "exists": False, "status": None, "level": 0, "schema_version": 0, "tables": [], "migrations": [],
            "used_bytes": 0, "max_bytes": wsdb.max_bytes(),
        }
    migrations = (
        await db.execute(
            select(WorkspaceRuntimeMigration)
            .where(WorkspaceRuntimeMigration.workspace_id == workspace_id)
            .order_by(WorkspaceRuntimeMigration.version)
        )
    ).scalars().all()
    return {
        "exists": True,
        "status": runtime.status,
        "level": runtime.level,
        "schema_version": runtime.schema_version,
        "tables": await wsdb.list_tables(db, workspace_id=workspace_id) if runtime.status == "ready" else [],
        **(await wsdb.usage(db, workspace_id=workspace_id) if runtime.status == "ready"
           else {"used_bytes": 0, "max_bytes": wsdb.max_bytes()}),
        "migrations": [
            {"version": row.version, "name": row.name, "applied_at": row.applied_at, "applied_by": row.applied_by}
            for row in migrations
        ],
    }


@router.get("/{workspace_id}/database")
async def get_workspace_database(
    workspace_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Whether the Workspace has its own database, its tables and its structure changes."""
    await _workspace(db, user, workspace_id)
    return await _state(db, workspace_id)


@router.post("/{workspace_id}/database", status_code=201)
async def create_workspace_database(
    workspace_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Give the Workspace its own database. Calling it again changes nothing."""
    workspace = await _workspace(db, user, workspace_id)
    existed = await wsdb.get_runtime(db, workspace_id) is not None
    try:
        await wsdb.provision(db, workspace_id=workspace_id, entity_id=workspace.entity_id)
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    if not existed:
        await _audit(db, user, workspace, "created")
    return await _state(db, workspace_id)


@router.post("/{workspace_id}/database/migrations")
async def apply_workspace_database_migrations(
    workspace_id: str,
    req: ApplyMigrationsRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply the structure changes that have not run yet, all of them or none."""
    workspace = await _workspace(db, user, workspace_id)
    migrations = [wsdb.Migration(m.version, m.name, m.up_sql, m.down_sql) for m in req.migrations]
    try:
        wsdb.check_migrations(migrations)
        runtime = await wsdb.get_runtime(db, workspace_id)
        if runtime is not None and len(migrations) > runtime.schema_version:
            # New structure changes run on a copy of the data first; the Workspace is touched only if that passes.
            from packages.core.database import async_session
            from packages.core.services.workspace_runtime_rehearsal import rehearse

            await db.commit()  # the rehearsal reads the Workspace's records from sessions of its own
            report = await rehearse(
                async_session, workspace_id=workspace_id, cause="structure_change", migrations=migrations,
                requested_by=user.id,
            )
            if not report.passed:
                raise HTTPException(422, {
                    "code": "rehearsal_failed", "message": report.summary(),
                    "rehearsal": {"id": report.id, "with_data": report.with_data, "steps": report.steps},
                })
        applied = await wsdb.apply_migrations(db, workspace_id=workspace_id, migrations=migrations, user_id=user.id)
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    if applied:
        await _audit(db, user, workspace, "structure_changed", applied=applied)
    return {"applied": applied, **await _state(db, workspace_id)}


@router.post("/{workspace_id}/database/revert")
async def revert_workspace_database(
    workspace_id: str,
    req: RevertRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Undo every structure change after the given one, newest first."""
    workspace = await _workspace(db, user, workspace_id)
    try:
        undone = await wsdb.revert_to(db, workspace_id=workspace_id, version=req.version)
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    if undone:
        await _audit(db, user, workspace, "structure_reverted", undone=undone)
    return {"undone": undone, **await _state(db, workspace_id)}


@router.get("/{workspace_id}/database/tables/{table}/rows")
async def list_workspace_database_rows(
    workspace_id: str,
    table: str,
    limit: int = Query(50, ge=1, le=wsdb.READ_ROW_LIMIT),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """One page of a table, read-only."""
    workspace = await _workspace(db, user, workspace_id)
    try:
        page = await wsdb.table_rows(db, workspace_id=workspace_id, table=table, limit=limit, offset=offset)
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    await _audit(db, user, workspace, "table_viewed", table=table, offset=offset, rows=len(page["rows"]))
    return page


@router.post("/{workspace_id}/database/query")
async def query_workspace_database(
    workspace_id: str,
    req: QueryRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run one read-only statement. Not open to external collaborators."""
    workspace = await _workspace(db, user, workspace_id)
    try:
        page = await wsdb.read(db, workspace_id=workspace_id, sql=req.sql, params=req.params, limit=req.limit)
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    await _audit(db, user, workspace, "queried", sql=req.sql[:2000], rows=len(page["rows"]))
    return page


@router.get("/{workspace_id}/database/tables/{table}/export")
async def export_workspace_database_table(
    workspace_id: str,
    table: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The table as a CSV file. Not open to external collaborators."""
    workspace = await _workspace(db, user, workspace_id)
    out = io.StringIO()
    writer = csv.writer(out)
    offset = exported = 0
    try:
        while True:
            page = await wsdb.table_rows(
                db, workspace_id=workspace_id, table=table, limit=wsdb.READ_ROW_LIMIT, offset=offset,
            )
            if offset == 0:
                writer.writerow(page["columns"])
            writer.writerows(page["rows"])
            exported += len(page["rows"])
            offset += wsdb.READ_ROW_LIMIT
            if not page["truncated"] or exported >= EXPORT_ROW_LIMIT:
                break
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    await _audit(db, user, workspace, "table_exported", table=table, rows=exported)
    return Response(
        out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{table}.csv"'},
    )


EXPORT_ROW_LIMIT = 50_000


# ── The Workspace's own service ───────────────────────────────────────


class ServiceReleaseRequest(BaseModel):
    """A new version of the service: its files, pinned requirements and declared endpoints."""

    service: dict[str, Any]
    note: str | None = Field(default=None, max_length=500)


class ServiceSwitchRequest(BaseModel):
    version: int = Field(ge=1)


class ServiceCallRequest(BaseModel):
    endpoint: str = Field(min_length=1, max_length=60)
    path_values: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    body: Any = None


_SERVICE_STATUS = {
    "no_service": 404, "no_such_release": 404, "no_such_endpoint": 404, "no_database": 409,
    "service_not_configured": 409, "service_starting": 409, "release_conflict": 409,
    "bad_service": 422, "missing_param": 422, "request_too_large": 413, "rehearsal_failed": 422,
    "company_rule": 403, "plan_required": 402,
}


def _service_http(error) -> HTTPException:
    detail = {"code": error.code, "message": error.message}
    if error.log:
        detail["log"] = error.log[-4000:]
    if getattr(error, "rehearsal", None):
        detail["rehearsal"] = error.rehearsal
    return HTTPException(_SERVICE_STATUS.get(error.code, 502), detail)


async def _service_state(db: AsyncSession, workspace_id: str) -> dict[str, Any]:
    from packages.core.database import async_session
    from packages.core.services import workspace_service_runner as runner

    runtime = await wsdb.get_runtime(db, workspace_id)
    spec = await runner.current_spec(db, workspace_id)
    releases = await runner.list_releases(db, workspace_id)
    return {
        "available": runner.unavailable_reason() is None,
        "unavailable_reason": runner.unavailable_reason(),
        "version": runtime.service_version if runtime else None,
        "awake": await runner.is_awake(async_session, workspace_id=workspace_id) if runtime else False,
        "endpoints": [endpoint.as_dict() for endpoint in spec.endpoints] if spec else [],
        "files": sorted(spec.files) if spec else [],
        "requirements": list(spec.requirements) if spec else [],
        # The only internet domains the service in use may reach.
        "outbound": list(spec.outbound) if spec else [],
        "releases": [
            {"version": release.version, "note": release.note, "created_at": release.created_at,
             "created_by": release.created_by, "endpoints": len(release.spec.get("endpoints") or []),
             "outbound": list(release.spec.get("outbound") or [])}
            for release in releases
        ],
    }


@router.get("/{workspace_id}/service")
async def get_workspace_service(
    workspace_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The Workspace's own service: its version, endpoints and releases, and whether it is awake."""
    await _workspace(db, user, workspace_id)
    return await _service_state(db, workspace_id)


@router.post("/{workspace_id}/service/releases", status_code=201)
async def release_workspace_service(
    workspace_id: str,
    req: ServiceReleaseRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Release a new version. It takes over only once it has started healthy; until then nothing changes."""
    from packages.core.database import async_session
    from packages.core.services import workspace_service_runner as runner

    workspace = await _workspace(db, user, workspace_id)
    try:
        release = await runner.deploy(
            async_session, workspace_id=workspace_id, entity_id=workspace.entity_id,
            raw_spec=req.service, user_id=user.id, note=req.note,
        )
    except runner.WorkspaceServiceError as error:
        raise _service_http(error) from None
    await _audit(db, user, workspace, "service_released", version=release.version,
                 outbound=list(release.spec.get("outbound") or []))
    return {"released": release.version, **await _service_state(db, workspace_id)}


@router.post("/{workspace_id}/service/switch")
async def switch_workspace_service(
    workspace_id: str,
    req: ServiceSwitchRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Go back (or forward) to a release on record. It is started and checked before it takes over."""
    from packages.core.database import async_session
    from packages.core.services import workspace_service_runner as runner

    workspace = await _workspace(db, user, workspace_id)
    try:
        await runner.switch_to(async_session, workspace_id=workspace_id, version=req.version)
    except runner.WorkspaceServiceError as error:
        raise _service_http(error) from None
    await _audit(db, user, workspace, "service_switched", version=req.version)
    return await _service_state(db, workspace_id)


@router.post("/{workspace_id}/service/sleep")
async def sleep_workspace_service(
    workspace_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Put the running container away now; the next call wakes the service again."""
    from packages.core.database import async_session
    from packages.core.services import workspace_service_runner as runner

    await _workspace(db, user, workspace_id)
    await runner.sleep(async_session, workspace_id=workspace_id)
    return await _service_state(db, workspace_id)


@router.get("/{workspace_id}/service/log")
async def read_workspace_service_log(
    workspace_id: str,
    limit: int = Query(200, ge=1, le=1000),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The newest lines of the running service's log; empty while it is asleep."""
    from packages.core.database import async_session
    from packages.core.services import workspace_service_runner as runner

    await _workspace(db, user, workspace_id)
    try:
        lines = await runner.read_log(async_session, workspace_id=workspace_id, limit=limit)
    except runner.WorkspaceServiceError as error:
        raise _service_http(error) from None
    return {"lines": lines}


@router.post("/{workspace_id}/service/call")
async def call_workspace_service(
    workspace_id: str,
    req: ServiceCallRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Call one declared endpoint as the person asking. Not open to external collaborators."""
    from packages.core.database import async_session
    from packages.core.services import workspace_service_runner as runner

    workspace = await _workspace(db, user, workspace_id)
    try:
        result = await runner.call(
            async_session, workspace_id=workspace_id, endpoint_name=req.endpoint,
            params=req.path_values, query=req.query, body=req.body, run_id=f"user:{user.id}",
        )
    except runner.WorkspaceServiceError as error:
        raise _service_http(error) from None
    await _audit(db, user, workspace, "service_called", endpoint=req.endpoint, status=result.status)
    return {"status": result.status, "body": result.body, "version": result.version,
            "milliseconds": result.milliseconds, "woke": result.woke}


@router.get("/{workspace_id}/rehearsals")
async def list_workspace_rehearsals(
    workspace_id: str,
    limit: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Rehearsals of structure changes and service releases on copies of the data, newest first."""
    from packages.core.services.workspace_runtime_rehearsal import list_rehearsals

    await _workspace(db, user, workspace_id)
    return {"rehearsals": [
        {"id": row.id, "cause": row.cause, "passed": row.passed, "with_data": row.with_data, "steps": row.steps,
         "requested_by": row.requested_by, "started_at": row.started_at, "finished_at": row.finished_at}
        for row in await list_rehearsals(db, workspace_id, limit=limit)
    ]}


class RehearseRequest(BaseModel):
    """What to try on a copy of the data: the structure changes from the first one, and/or a service release."""

    migrations: list[MigrationBody] | None = Field(None, max_length=500)
    service: dict[str, Any] | None = None


@router.post("/{workspace_id}/rehearsals")
async def rehearse_workspace_change(
    workspace_id: str,
    req: RehearseRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Try structure changes and/or a service release on a copy of the Workspace's data; the Workspace is untouched.

    The same rehearsal a release, a structure change or a Blueprint update goes
    through before it applies, for a check before deploying (CI on a pull
    request). Without a service, the one in use runs on the changed copy.
    Always 200: ``passed`` and ``rehearsal.steps`` say how it went.
    """
    from packages.core.database import async_session
    from packages.core.services.workspace_runtime_rehearsal import rehearse
    from packages.core.workspace_service.spec import ServiceSpecError, parse_service_spec

    await _workspace(db, user, workspace_id)
    if not req.migrations and req.service is None:
        raise HTTPException(422, {"code": "nothing_to_rehearse",
                                  "message": "Send migrations, a service, or both."})
    migrations = [wsdb.Migration(m.version, m.name, m.up_sql, m.down_sql) for m in req.migrations or []]
    try:
        wsdb.check_migrations(migrations)
        spec = parse_service_spec(req.service)
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    except ServiceSpecError as error:
        raise HTTPException(422, {"code": "bad_service", "message": str(error)}) from None
    await db.commit()  # the rehearsal reads the Workspace's records from sessions of its own
    try:
        report = await rehearse(
            async_session, workspace_id=workspace_id, cause="check", migrations=migrations or None, spec=spec,
            requested_by=user.id,
        )
    except wsdb.WorkspaceDatabaseError as error:
        raise _http(error) from None
    return {"passed": report.passed, "summary": report.summary(),
            "rehearsal": {"id": report.id, "with_data": report.with_data, "steps": report.steps}}


# ── Independent code server: builds ──


class ServerBuildRequest(BaseModel):
    """Build the Workspace's independent server from a GitHub repository or one of its code projects."""

    source: dict[str, Any]
    dockerfile: str = Field(default="Dockerfile", max_length=300)
    # Release it as soon as it succeeds, with these release settings (port, health_path,
    # migrate_command, outbound, scenarios, memory, cpus, models): a one-command deploy.
    release: dict[str, Any] | None = None


_SERVER_BUILD_STATUS = {"plan_required": 402, "company_rule": 403, "servers_unavailable": 409,
                        "github_not_connected": 409}


@router.post("/{workspace_id}/server/builds", status_code=202)
async def request_server_build(
    workspace_id: str,
    req: ServerBuildRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Start a build. It runs on a build machine; read it back with GET until it has succeeded or failed."""
    from packages.core.services import workspace_server_builds as builds

    workspace = await _workspace(db, user, workspace_id)
    try:
        row = await builds.request_build(
            db, entity_id=workspace.entity_id, workspace_id=workspace_id, user_id=user.id,
            source=req.source, dockerfile=req.dockerfile, release=req.release,
        )
    except builds.ServerBuildError as error:
        raise HTTPException(_SERVER_BUILD_STATUS.get(error.code, 422),
                            {"code": error.code, "message": error.message}) from None
    await _audit(db, user, workspace, "server_build_requested", build_id=row.id, source=row.source,
                 dockerfile=row.dockerfile, release_when_built=req.release is not None)
    await db.commit()
    builds.enqueue(row.id)
    return builds.view(row)


@router.get("/{workspace_id}/server/builds")
async def list_server_builds(
    workspace_id: str,
    limit: int = 20,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The Workspace's recent server builds, newest first."""
    from packages.core.services import workspace_server_builds as builds

    await _workspace(db, user, workspace_id)
    rows = await builds.list_builds(db, workspace_id, limit=max(1, min(int(limit), 100)))
    return {"builds": [builds.view(row) for row in rows]}


@router.get("/{workspace_id}/server/builds/{build_id}")
async def get_server_build(
    workspace_id: str,
    build_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """One build, with the end of its log."""
    from packages.core.models.workspace_runtime import WorkspaceServerBuild
    from packages.core.services import workspace_server_builds as builds

    await _workspace(db, user, workspace_id)
    row = await db.get(WorkspaceServerBuild, build_id)
    if row is None or row.workspace_id != workspace_id:
        raise HTTPException(404, "Build not found")
    return builds.view(row, with_log=True)


# ── Independent code server: releases, the one in use, requests ──


class ServerReleaseRequest(BaseModel):
    """Release a build: rehearsed on a copy of the data, then it takes over."""

    build_id: str
    port: int = 8080
    health_path: str = "/"
    migrate_command: str | None = Field(default=None, max_length=4000)
    outbound: list[str] = Field(default_factory=list, max_length=20)
    scenarios: list[dict[str, Any]] = Field(default_factory=list, max_length=30)
    memory: str = "512m"
    cpus: float = 0.5
    # Its model channel: OpenAI and Anthropic SDKs reach Manor's models (billed to the Workspace).
    models: bool = True
    # Variables read from a connected account at each start: {"STRIPE_KEY": {"integration": "stripe", "field": "api_key"}}.
    env_from: dict[str, dict[str, str]] = Field(default_factory=dict, max_length=20)
    note: str | None = Field(default=None, max_length=500)


class ServerSwitchRequest(BaseModel):
    version: int


class ServerEnvRequest(BaseModel):
    """Set a variable (a value) or remove it (null). Values are kept encrypted and never shown again."""

    values: dict[str, str | None]


class ServerEntryRequest(BaseModel):
    """The server's public address: who may open it, whether it is online, and a custom domain."""

    access: Literal["members", "public"] | None = None
    online: bool | None = None
    # A domain to bind (pending until its DNS points here), or "" to remove it.
    custom_domain: str | None = Field(default=None, max_length=255)


class ServerTryRequest(BaseModel):
    method: str = "GET"
    path: str = "/"
    body: Any = None


_SERVER_STATUS = {"plan_required": 402, "company_rule": 403, "build_not_found": 404, "no_such_version": 404,
                  "no_server": 404, "rehearsal_failed": 422, "bad_settings": 422, "bad_env": 422,
                  "build_not_ready": 409, "no_runner": 503, "server_start_failed": 502, "migration_failed": 502,
                  "server_unreachable": 502, "hosting_off": 503, "env_unreadable": 409,
                  "account_missing": 409, "account_unusable": 409, "locked_by_author": 409,
                  "credits_exhausted": 402, "credit_check_unavailable": 503}


def _server_http(error) -> HTTPException:
    detail: dict[str, Any] = {"code": error.code, "message": error.message}
    if error.rehearsal:
        detail["rehearsal"] = error.rehearsal
    if error.log:
        detail["log"] = error.log
    if error.provider:
        detail["provider"] = error.provider
    return HTTPException(_SERVER_STATUS.get(error.code, 422), detail)


@router.get("/{workspace_id}/server")
async def get_workspace_server(
    workspace_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """The Workspace's independent server: the version in use, its releases, its environment's names."""
    from packages.core.services import workspace_server_runner as server

    await _workspace(db, user, workspace_id)
    return await server.state(db, workspace_id)


@router.post("/{workspace_id}/server/releases", status_code=201)
async def release_workspace_server(
    workspace_id: str, req: ServerReleaseRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Rehearse a build on a copy of the data; if it passes, it takes over. Nothing changes otherwise."""
    from packages.core.database import async_session
    from packages.core.services import workspace_server_runner as server

    workspace = await _workspace(db, user, workspace_id)
    await db.commit()
    try:
        record = await server.release(
            async_session, entity_id=workspace.entity_id, workspace_id=workspace_id, build_id=req.build_id,
            # Only what was given: the rest comes from the build's release plan, then the defaults.
            raw_settings=req.model_dump(exclude={"build_id", "note"}, exclude_unset=True), user_id=user.id,
            note=req.note,
        )
    except server.ServerError as error:
        raise _server_http(error) from None
    await _audit(db, user, workspace, "server_released", version=record.version, build_id=req.build_id,
                 image=record.image, outbound=record.settings.get("outbound"))
    await db.commit()
    return {"released": record.version, **await server.state(db, workspace_id)}


@router.post("/{workspace_id}/server/switch")
async def switch_workspace_server(
    workspace_id: str, req: ServerSwitchRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Go back or forward to a released version; it takes over once healthy."""
    from packages.core.database import async_session
    from packages.core.services import workspace_server_runner as server

    workspace = await _workspace(db, user, workspace_id)
    await db.commit()
    try:
        await server.switch_to(async_session, entity_id=workspace.entity_id, workspace_id=workspace_id,
                               version=req.version)
    except server.ServerError as error:
        raise _server_http(error) from None
    await _audit(db, user, workspace, "server_switched", version=req.version)
    await db.commit()
    return await server.state(db, workspace_id)


@router.post("/{workspace_id}/server/sleep")
async def sleep_workspace_server(
    workspace_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    from packages.core.database import async_session
    from packages.core.services import workspace_server_runner as server

    await _workspace(db, user, workspace_id)
    await db.commit()
    await server.sleep(async_session, workspace_id=workspace_id)
    return await server.state(db, workspace_id)


@router.put("/{workspace_id}/server/env")
async def set_workspace_server_env(
    workspace_id: str, req: ServerEnvRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Set or remove environment variables (secrets included). The next start of the server uses them."""
    from packages.core.services import workspace_server_runner as server

    workspace = await _workspace(db, user, workspace_id)
    try:
        names = await server.set_env(db, entity_id=workspace.entity_id, workspace_id=workspace_id, values=req.values)
    except server.ServerError as error:
        raise _server_http(error) from None
    await _audit(db, user, workspace, "server_env_changed",
                 set=sorted(k for k, v in req.values.items() if v is not None),
                 removed=sorted(k for k, v in req.values.items() if v is None))
    await db.commit()
    return {"env_names": names}


@router.put("/{workspace_id}/server/entry")
async def set_workspace_server_entry(
    workspace_id: str, req: ServerEntryRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Open or change the server's public address: members-only (the default) or public, online, a custom domain."""
    from apps.api.routers.sites import assign_custom_domain
    from packages.core.services import workspace_server_runner as server

    workspace = await _workspace(db, user, workspace_id)
    try:
        site = await server.set_entry(db, entity_id=workspace.entity_id, workspace_id=workspace_id,
                                      name=workspace.name or "App", user_id=user.id, access=req.access,
                                      online=req.online)
    except server.ServerError as error:
        raise _server_http(error) from None
    if req.custom_domain is not None:
        if req.custom_domain.strip():
            await assign_custom_domain(db, site, req.custom_domain)
        else:
            site.custom_domain, site.domain_status = None, None
    await _audit(db, user, workspace, "server_entry_changed", site_id=site.id, access=site.access,
                 online=site.status == "active", custom_domain=site.custom_domain)
    await db.commit()
    return server.entry_payload(site)


@router.post("/{workspace_id}/server/entry/domain-check")
async def check_workspace_server_domain(
    workspace_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Check whether the custom domain's DNS points here yet; once it does, it serves the server."""
    from apps.api.routers.sites import refresh_domain_status
    from packages.core.services import workspace_server_runner as server

    await _workspace(db, user, workspace_id)
    site = await server.entry_site(db, workspace_id)
    if site is None:
        raise HTTPException(404, {"code": "no_entry", "message": "The server has no public address yet."})
    await refresh_domain_status(site)
    await db.commit()
    return server.entry_payload(site)


@router.post("/{workspace_id}/server/try")
async def try_workspace_server(
    workspace_id: str, req: ServerTryRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Send one request to the server as a test (waking it if it sleeps): its status and answer."""
    import json as _json

    from packages.core.database import async_session
    from packages.core.services import workspace_server_runner as server

    workspace = await _workspace(db, user, workspace_id)
    await db.commit()
    method = req.method.upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not req.path.startswith("/"):
        raise HTTPException(422, {"code": "bad_request", "message": "method and a path starting with / are needed"})
    body = b"" if req.body is None else _json.dumps(req.body).encode()
    try:
        answer = await server.request(async_session, entity_id=workspace.entity_id, workspace_id=workspace_id,
                                      method=method, path=req.path,
                                      headers={"Content-Type": "application/json"} if body else {}, body=body)
    except server.ServerError as error:
        raise _server_http(error) from None
    await _audit(db, user, workspace, "server_tried", method=method, path=req.path[:200], status=answer.status_code)
    await db.commit()
    text = answer.content[:server.BODY_LIMIT].decode("utf-8", errors="replace")
    return {"status": answer.status_code, "content_type": answer.headers.get("content-type"), "body": text,
            "truncated": len(answer.content) > server.BODY_LIMIT}


@router.get("/{workspace_id}/server/logs")
async def workspace_server_logs(
    workspace_id: str, tail: int = 200, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """The end of the running server's output (empty while it sleeps)."""
    from packages.core.services import workspace_server_runner as server

    await _workspace(db, user, workspace_id)
    return {"log": await server.logs(db, workspace_id, tail=max(1, min(int(tail), 2000)))}


# ── the GitHub repository a Workspace deploys from ─────────────────────


class RepositoryLinkRequest(BaseModel):
    """A GitHub address (the repository, or one of its branches or folders); branch and path override it."""

    url: str = Field(min_length=1, max_length=500)
    branch: str | None = Field(default=None, max_length=200)
    path: str | None = Field(default=None, max_length=300)


class RepositoryUpdateRequest(BaseModel):
    auto: bool


class RepositoryDeployRequest(BaseModel):
    """Deploy the branch's newest commit now, or one earlier commit again (its full id)."""

    sha: str | None = Field(default=None, min_length=40, max_length=40)


_REPOSITORY_STATUS = {"bad_signature": 401, "github_not_connected": 409, "bad_link": 422, "not_readable": 422, "empty_repository": 422, "no_such_branch": 422,
                      "no_such_folder": 422, "bad_commit": 422, "github_unreachable": 502, "source_too_large": 413,
                      "bad_archive": 502, "deploy_running": 409, "not_linked": 404, "not_found": 404,
                      "nothing_to_restore": 409}


def _repository_http(error) -> HTTPException:
    return HTTPException(_REPOSITORY_STATUS.get(error.code, 422), {"code": error.code, "message": error.message})


async def _manage(db: AsyncSession, user: User, workspace_id: str) -> Workspace:
    from apps.api.routers.workspaces import _require_workspace_manage

    return await _require_workspace_manage(db, workspace_id, user, lock=False)


@router.get("/{workspace_id}/repository")
async def get_workspace_repository(
    workspace_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """The GitHub repository this Workspace deploys from (or null), its recent deploys and the one in use."""
    from packages.core.services import workspace_repository as repository

    await _workspace(db, user, workspace_id)
    try:
        await _manage(db, user, workspace_id)
        manager = True
    except HTTPException:
        manager = False
    return {**await repository.state(db, workspace_id, with_secret=manager),
            # Linking adds the webhook with the linking person's GitHub connection: the page says to connect first.
            "github_connected": await repository.github_connected(db, entity_id=user.entity_id, user_id=user.id)}


@router.post("/{workspace_id}/repository/hook")
async def receive_workspace_repository_signal(
    workspace_id: str, request: Request, db: AsyncSession = Depends(get_db),
):
    """GitHub's webhook for the linked repository: a signed push to the linked branch deploys that commit.

    No sign-in: the delivery is signed with the link's own secret
    (``X-Hub-Signature-256``), and anything unsigned is refused.
    """
    from packages.core.services import workspace_repository as repository

    body = await request.body()
    if len(body) > 5 * 1024 * 1024:
        raise HTTPException(413, "The signal is too large")
    try:
        answer, deploy_id = await repository.receive_signal(
            db, workspace_id=workspace_id, event=request.headers.get("x-github-event", ""),
            signature=request.headers.get("x-hub-signature-256", ""), body=body)
    except repository.RepositoryError as error:
        raise HTTPException(401, {"code": error.code, "message": error.message}) from None
    await db.commit()
    if deploy_id:
        row = await repository.repository(db, workspace_id)
        await repository.announce(row.entity_id, workspace_id, deploy_id, "queued")
        repository.enqueue(deploy_id)
    return answer


@router.post("/{workspace_id}/repository/inspect")
async def inspect_workspace_repository(
    workspace_id: str, req: RepositoryLinkRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """What linking this address would deploy, read from its newest commit. Nothing is saved."""
    from packages.core.services import workspace_repository as repository

    workspace = await _manage(db, user, workspace_id)
    await db.commit()
    try:
        # A private repository is read with the asking person's GitHub connection.
        return await repository.inspect(req.url, branch=req.branch, path=req.path,
                                        token_for=repository.connection(db, entity_id=workspace.entity_id,
                                                                        user_id=user.id))
    except repository.RepositoryError as error:
        raise _repository_http(error) from None


@router.put("/{workspace_id}/repository")
async def link_workspace_repository(
    workspace_id: str, req: RepositoryLinkRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Link the Workspace to a GitHub repository (a private one is read with the linking person's GitHub
    connection) and deploy its newest commit. Manor adds the push webhook on GitHub with that connection, so
    each later push to the branch deploys too; when it cannot (``hook.problem`` in the answer), a person adds
    it with ``hook``'s address and secret."""
    from packages.core.services import workspace_repository as repository

    workspace = await _manage(db, user, workspace_id)
    try:
        row, deploy = await repository.link(db, entity_id=workspace.entity_id, workspace_id=workspace_id,
                                            user_id=user.id, url=req.url, branch=req.branch, path=req.path)
    except repository.RepositoryError as error:
        raise _repository_http(error) from None
    await _audit(db, user, workspace, "repository_linked", repo=row.repo, branch=row.branch, path=row.path,
                 deploy_id=deploy.id, sha=deploy.sha)
    await db.commit()
    await repository.announce(workspace.entity_id, workspace_id, deploy.id, "queued")
    repository.enqueue(deploy.id)
    return await repository.state(db, workspace_id, with_secret=True)


@router.patch("/{workspace_id}/repository")
async def update_workspace_repository(
    workspace_id: str, req: RepositoryUpdateRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Turn deploying new commits as they appear on or off. Turning it on adds the webhook on GitHub when it
    is still missing."""
    from packages.core.services import workspace_repository as repository

    workspace = await _manage(db, user, workspace_id)
    try:
        await repository.set_auto(db, workspace_id, req.auto, user_id=user.id)
    except repository.RepositoryError as error:
        raise _repository_http(error) from None
    await _audit(db, user, workspace, "repository_auto", auto=req.auto)
    await db.commit()
    return await repository.state(db, workspace_id, with_secret=True)


@router.delete("/{workspace_id}/repository")
async def unlink_workspace_repository(
    workspace_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Stop deploying from the repository and take Manor's webhook off GitHub. What it deployed stays in place.

    ``hook_left`` names the repository when the webhook could not be removed (nobody's GitHub connection may
    manage it): its signals are refused from now on, and a person removes it in GitHub.
    """
    from packages.core.services import workspace_repository as repository

    workspace = await _manage(db, user, workspace_id)
    unlinked = await repository.unlink(db, workspace_id, user_id=user.id)
    if unlinked is None:
        raise HTTPException(404, {"code": "not_linked", "message": "This Workspace is not linked to a repository."})
    await _audit(db, user, workspace, "repository_unlinked")
    await db.commit()
    return {**await repository.state(db, workspace_id), **unlinked}


@router.post("/{workspace_id}/repository/deploys", status_code=202)
async def deploy_workspace_repository(
    workspace_id: str, req: RepositoryDeployRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Deploy the branch's newest commit now, or deploy one earlier commit again."""
    from packages.core.services import workspace_repository as repository

    workspace = await _manage(db, user, workspace_id)
    try:
        deploy = await repository.deploy_now(db, workspace_id=workspace_id, user_id=user.id, sha=req.sha)
    except repository.RepositoryError as error:
        raise _repository_http(error) from None
    await _audit(db, user, workspace, "repository_deploy", deploy_id=deploy.id, sha=deploy.sha)
    await db.commit()
    await repository.announce(workspace.entity_id, workspace_id, deploy.id, "queued")
    repository.enqueue(deploy.id)
    return repository.deploy_view(deploy)


@router.post("/{workspace_id}/repository/deploys/{deploy_id}/rollback", status_code=202)
async def rollback_workspace_repository(
    workspace_id: str, deploy_id: str,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Go back to what an earlier deploy put in place: its server version and Blueprint release, without building."""
    from packages.core.services import workspace_repository as repository

    workspace = await _manage(db, user, workspace_id)
    try:
        deploy = await repository.rollback(db, workspace_id=workspace_id, user_id=user.id, deploy_id=deploy_id)
    except repository.RepositoryError as error:
        raise _repository_http(error) from None
    await _audit(db, user, workspace, "repository_rollback", deploy_id=deploy.id, to=deploy_id)
    await db.commit()
    await repository.announce(workspace.entity_id, workspace_id, deploy.id, "queued")
    repository.enqueue(deploy.id)
    return repository.deploy_view(deploy)
