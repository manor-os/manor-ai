"""A Workspace's own database.

Each Workspace that asks for one gets a Postgres schema of its own in the
Workspace data database, and three database roles that can reach nothing
else:

* ``<schema>_owner`` runs structure changes (migrations) and owns the tables;
* ``<schema>_rw`` reads and changes rows, and cannot change structure;
* ``<schema>_ro`` only reads. Looking at the data always uses this one.

Every statement a Workspace supplies runs on a connection signed in as one of
those roles, never as the platform's own database user, so no statement can
step outside the schema by resetting its role.

The record of where a Workspace's database is (``WorkspaceRuntime``) lives in
the platform database. Which structure changes have run is recorded inside
the Workspace's schema, in the same transaction as the change itself; the
platform's copy is refreshed from it.

Deployment: set ``WORKSPACE_DATA_DATABASE_URL`` to a database on a separate
Postgres cluster in production, so the Workspace roles do not exist on the
platform's cluster at all. When it is unset, a sibling database named
``<platform database>_workspaces`` on the platform's cluster is used and
created on first need, which suits local and single-machine installs.

One Workspace data database serves exactly one Manor installation. Never point
two installations (say staging and production) at the same one: each would
treat the other's schemas as leftovers of its own and remove them.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable, Sequence
from uuid import UUID

import asyncpg
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.config import get_settings
from packages.core.models.workspace_runtime import WorkspaceRuntime, WorkspaceRuntimeMigration

logger = logging.getLogger(__name__)

OWNER, WRITER, READER = "owner", "rw", "ro"

READ_ROW_LIMIT = 500
READ_TIMEOUT_SECONDS = 5.0
WRITE_TIMEOUT_SECONDS = 10.0
MIGRATION_TIMEOUT_SECONDS = 60.0
MAX_STATEMENT_CHARS = 20_000
MAX_MIGRATION_CHARS = 200_000
# How much one Workspace's database may hold. Past it, rows can still be read
# and deleted, but nothing more can be added until some are removed.
DEFAULT_MAX_BYTES = 1024 * 1024 * 1024

# The Workspace's own record of applied structure changes. Only the owner
# role may touch it.
_LEDGER_TABLE = "_manor_migrations"
IDEMPOTENCY_TABLE = "_manor_idempotency"
_EXACT_COUNT_MAX_BYTES = 8 * 1024 * 1024
_CREATED_PREFIX = "manor workspace database, created "

_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_WORKSPACE_ID = re.compile(r"^[0-9A-Za-z]{26}$")


class WorkspaceDatabaseError(Exception):
    """Something about a Workspace's database the caller can act on."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Migration:
    """One numbered structure change and the statements that undo it."""

    version: int
    name: str
    up_sql: str
    down_sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(f"{self.up_sql}\x00{self.down_sql}".encode()).hexdigest()


# ── Names, addresses and passwords ────────────────────────────────────


def schema_name_for(workspace_id: str) -> str:
    if not _WORKSPACE_ID.match(workspace_id or ""):
        raise WorkspaceDatabaseError("bad_workspace", "Not a Workspace id.")
    return f"ws_{workspace_id.lower()}"


def _role(schema: str, kind: str) -> str:
    return f"{schema}_{kind}"


def _quoted(identifier: str) -> str:
    if not _IDENT.match(identifier):
        raise WorkspaceDatabaseError("bad_name", f"Not a usable name: {identifier!r}.")
    return f'"{identifier}"'


def _password(role: str, rotation: int) -> str:
    """Derived, so nothing is stored; an administrator can always set it again."""
    secret = get_settings().JWT_SECRET_KEY.encode()
    return hmac.new(secret, f"workspace-database:{role}:{rotation}".encode(), hashlib.sha256).hexdigest()[:48]


def _platform_url():
    return make_url(get_settings().DATABASE_DIRECT_URL.replace("+asyncpg", ""))


def _data_url():
    """(url, whether this module may create the database)."""
    explicit = os.getenv("WORKSPACE_DATA_DATABASE_URL", "").strip()
    if explicit:
        return make_url(explicit.replace("+asyncpg", "")), False
    platform = _platform_url()
    return platform.set(database=f"{platform.database}_workspaces"), True


async def _connect(url, *, user: str | None = None, password: str | None = None) -> asyncpg.Connection:
    ssl = url.query.get("ssl") or url.query.get("sslmode") or None
    return await asyncpg.connect(
        host=url.host,
        port=url.port or 5432,
        database=url.database,
        user=user or url.username,
        password=password if user else url.password,
        ssl=ssl,
        timeout=10,
    )


async def _admin() -> asyncpg.Connection:
    """The platform's own connection to the Workspace data database."""
    url, may_create = _data_url()
    try:
        return await _connect(url)
    except asyncpg.InvalidCatalogNameError:
        if not may_create:
            raise WorkspaceDatabaseError(
                "data_database_missing",
                "The Workspace data database named in WORKSPACE_DATA_DATABASE_URL does not exist.",
            ) from None
    maintenance = await _connect(_platform_url())
    try:
        try:
            await maintenance.execute(f"CREATE DATABASE {_quoted(url.database)}")
        except asyncpg.DuplicateDatabaseError:
            pass
    finally:
        await maintenance.close()
    conn = await _connect(url)
    # Nobody reaches this database, or its public schema, without a grant.
    await conn.execute(f"REVOKE ALL ON DATABASE {_quoted(url.database)} FROM PUBLIC")
    await conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    return conn


async def _as_role(runtime: WorkspaceRuntime, kind: str) -> asyncpg.Connection:
    """A connection signed in as one of the Workspace's own roles."""
    url, _ = _data_url()
    role = _role(runtime.schema_name, kind)
    password = _password(role, runtime.credential_rotation)
    try:
        return await _connect(url, user=role, password=password)
    except (asyncpg.InvalidPasswordError, asyncpg.InvalidAuthorizationSpecificationError):
        # The signing secret changed, or the role was lost: put the roles back
        # the way provisioning leaves them, then try once more.
        admin = await _admin()
        try:
            await _ensure_roles(admin, runtime.schema_name, runtime.credential_rotation)
        finally:
            await admin.close()
        return await _connect(url, user=role, password=password)


# ── Provisioning and removal ──────────────────────────────────────────


async def _ensure_roles(admin: asyncpg.Connection, schema: str, rotation: int) -> None:
    database = _quoted((await admin.fetchval("SELECT current_database()")))
    q_schema = _quoted(schema)
    limits = {
        OWNER: ("60s", 3),
        WRITER: (f"{int(WRITE_TIMEOUT_SECONDS)}s", 8),
        READER: (f"{int(READ_TIMEOUT_SECONDS)}s", 5),
    }
    for kind, (statement_timeout, connections) in limits.items():
        role = _role(schema, kind)
        q_role = _quoted(role)
        # Passwords are hex digests, so quoting them as literals is safe.
        password = _password(role, rotation)
        exists = await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
        verb = "ALTER" if exists else "CREATE"
        await admin.execute(
            f"{verb} ROLE {q_role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION "
            f"CONNECTION LIMIT {connections} PASSWORD '{password}'"
        )
        await admin.execute(f"GRANT CONNECT ON DATABASE {database} TO {q_role}")
        for setting, value in (
            ("search_path", schema),
            ("statement_timeout", statement_timeout),
            ("lock_timeout", "5s"),
            ("idle_in_transaction_session_timeout", "30s"),
            ("temp_file_limit", "64MB"),
        ):
            await admin.execute(f"ALTER ROLE {q_role} IN DATABASE {database} SET {setting} = '{value}'")
    owner, writer, reader = (_quoted(_role(schema, kind)) for kind in (OWNER, WRITER, READER))
    if not await admin.fetchval("SELECT 1 FROM pg_namespace WHERE nspname = $1", schema):
        await admin.execute(f"CREATE SCHEMA {q_schema} AUTHORIZATION {owner}")
        # When it was made, so a schema left behind by a rolled-back creation
        # can be told from one whose Workspace is still being created.
        stamp = datetime.now(timezone.utc).isoformat()
        await admin.execute(f"COMMENT ON SCHEMA {q_schema} IS '{_CREATED_PREFIX}{stamp}'")
    await admin.execute(f"GRANT USAGE ON SCHEMA {q_schema} TO {writer}, {reader}")
    await admin.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA {q_schema} "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {writer}"
    )
    await admin.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA {q_schema} GRANT USAGE, SELECT ON SEQUENCES TO {writer}"
    )
    await admin.execute(
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA {q_schema} GRANT SELECT ON TABLES TO {reader}"
    )


async def get_runtime(db: AsyncSession, workspace_id: str) -> WorkspaceRuntime | None:
    return (
        await db.execute(select(WorkspaceRuntime).where(WorkspaceRuntime.workspace_id == workspace_id))
    ).scalar_one_or_none()


async def get_any_runtime(db: AsyncSession) -> bool:
    """Whether this installation has ever given a Workspace its own database."""
    return (await db.execute(select(WorkspaceRuntime.id).limit(1))).first() is not None


async def _ready_runtime(db: AsyncSession, workspace_id: str) -> WorkspaceRuntime:
    runtime = await get_runtime(db, workspace_id)
    if runtime is None:
        raise WorkspaceDatabaseError("no_database", "This Workspace does not have its own database.")
    if runtime.status != "ready":
        raise WorkspaceDatabaseError("database_not_ready", "This Workspace's database is not ready.")
    return runtime


async def provision(
    db: AsyncSession, *, workspace_id: str, entity_id: str, check_company_rules: bool = True,
) -> WorkspaceRuntime:
    """Give the Workspace its own database. Safe to call again.

    A new database is level 1, so the company's highest allowed level must be
    at least that (``check_company_rules`` is off only for a rehearsal copy of
    a database that already exists).
    """
    schema = schema_name_for(workspace_id)
    runtime = await get_runtime(db, workspace_id)
    if runtime is None and check_company_rules:
        from packages.core.services.company_rules import CompanyRuleError, require_level

        try:
            await require_level(db, entity_id=entity_id, level=1, workspace_id=workspace_id)
        except CompanyRuleError as exc:
            raise WorkspaceDatabaseError(exc.code, exc.message) from None
    if runtime is None:
        runtime = WorkspaceRuntime(
            entity_id=entity_id, workspace_id=workspace_id, level=1, status="provisioning", schema_name=schema,
        )
        db.add(runtime)
        await db.flush()
    admin = await _admin()
    try:
        await _ensure_roles(admin, schema, runtime.credential_rotation)
    except Exception as exc:  # recorded, then raised: the caller decides what to tell the person
        runtime.status, runtime.status_detail = "failed", str(exc)[:500]
        await db.flush()
        raise
    finally:
        await admin.close()
    owner = await _as_role(runtime, OWNER)
    try:
        await owner.execute(
            f"CREATE TABLE IF NOT EXISTS {_quoted(_LEDGER_TABLE)} ("
            "version integer PRIMARY KEY, name text NOT NULL, checksum text NOT NULL, "
            "applied_at timestamptz NOT NULL DEFAULT now())"
        )
        writer, reader = (_quoted(_role(schema, kind)) for kind in (WRITER, READER))
        await owner.execute(f"REVOKE ALL ON {_quoted(_LEDGER_TABLE)} FROM {writer}, {reader}")
        # Where the Workspace's own service remembers what it has already done once.
        await owner.execute(
            f"CREATE TABLE IF NOT EXISTS {_quoted(IDEMPOTENCY_TABLE)} ("
            "key text PRIMARY KEY, status integer, body jsonb, at timestamptz NOT NULL DEFAULT now())"
        )
    finally:
        await owner.close()
    runtime.status, runtime.status_detail = "ready", None
    await db.flush()
    return runtime


async def _drop_schema(admin: asyncpg.Connection, schema: str) -> None:
    database = _quoted(await admin.fetchval("SELECT current_database()"))
    await admin.execute(f"DROP SCHEMA IF EXISTS {_quoted(schema)} CASCADE")
    for kind in (OWNER, WRITER, READER):
        role = _role(schema, kind)
        if not await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role):
            continue
        await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", role
        )
        await admin.execute(f"DROP OWNED BY {_quoted(role)}")
        await admin.execute(f"REVOKE ALL ON DATABASE {database} FROM {_quoted(role)}")
        await admin.execute(f"DROP ROLE {_quoted(role)}")


async def drop(db: AsyncSession, *, workspace_id: str) -> bool:
    """Remove the Workspace's database for good. Returns whether there was one."""
    runtime = await get_runtime(db, workspace_id)
    if runtime is None:
        return False
    admin = await _admin()
    try:
        await _drop_schema(admin, runtime.schema_name)
    finally:
        await admin.close()
    await db.execute(sa_delete(WorkspaceRuntimeMigration).where(WorkspaceRuntimeMigration.workspace_id == workspace_id))
    await db.delete(runtime)
    await db.flush()
    return True


async def sweep_orphans(db: AsyncSession, *, older_than: timedelta = timedelta(hours=1)) -> list[str]:
    """Remove databases whose Workspace never came to exist.

    A database is made outside the platform's transaction. When the creation
    of its Workspace rolls back afterwards, the schema and roles stay behind
    with nothing pointing at them. One is removed once it is ``older_than``
    and the platform has neither a Workspace (deleted ones count: they are
    purged on their own schedule) nor a runtime record for it.
    """
    from sqlalchemy import text

    admin = await _admin()
    removed: list[str] = []
    try:
        rows = await admin.fetch(
            "SELECT nspname, obj_description(oid, 'pg_namespace') AS note FROM pg_namespace WHERE nspname ~ '^ws_[0-9a-z]{26}$'"
        )
        cutoff = datetime.now(timezone.utc) - older_than
        for row in rows:
            note = row["note"] or ""
            try:
                created = datetime.fromisoformat(note.removeprefix(_CREATED_PREFIX))
            except ValueError:
                continue  # not stamped by this module: leave it alone
            if created > cutoff:
                continue
            workspace_id = row["nspname"][3:].upper()
            known = (await db.execute(
                text(
                    "SELECT 1 FROM workspaces WHERE id = :id "
                    "UNION ALL SELECT 1 FROM workspace_runtimes WHERE workspace_id = :id LIMIT 1"
                ),
                {"id": workspace_id},
            )).first()
            if known is None:
                await _drop_schema(admin, row["nspname"])
                removed.append(row["nspname"])
    finally:
        await admin.close()
    return removed


# ── Structure changes ─────────────────────────────────────────────────

_DOLLAR_BODY = re.compile(r"\$([A-Za-z_]*)\$.*?\$\1\$", re.S)
_STRING = re.compile(r"'(?:[^']|'')*'")
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_ENDS_TRANSACTION = re.compile(
    r"(?:^|;)\s*(?:commit|rollback|abort|end|begin|start\s+transaction|savepoint|release|prepare\s+transaction)\b",
    re.I,
)


def _statements_outside_bodies(sql: str) -> str:
    return _STRING.sub("''", _DOLLAR_BODY.sub("''", _COMMENT.sub(" ", sql)))


def check_migrations(migrations: Sequence[Migration]) -> None:
    """Refuse a list this module could not apply and undo safely."""
    for position, migration in enumerate(migrations, start=1):
        if migration.version != position:
            raise WorkspaceDatabaseError(
                "migrations_not_numbered", "Structure changes must be numbered 1, 2, 3 … with none missing."
            )
        if not migration.name.strip() or len(migration.name) > 120:
            raise WorkspaceDatabaseError("migration_name", f"Change {position} needs a short name.")
        if not migration.up_sql.strip() or not migration.down_sql.strip():
            raise WorkspaceDatabaseError(
                "migration_needs_way_back", f"Change {position} needs both its statements and the ones that undo it."
            )
        for sql in (migration.up_sql, migration.down_sql):
            if len(sql) > MAX_MIGRATION_CHARS:
                raise WorkspaceDatabaseError("migration_too_long", f"Change {position} is too long.")
            if _ENDS_TRANSACTION.search(_statements_outside_bodies(sql)):
                raise WorkspaceDatabaseError(
                    "migration_ends_transaction",
                    f"Change {position} must not start or end a transaction; it already runs inside one.",
                )


async def _applied(conn: asyncpg.Connection) -> dict[int, str]:
    rows = await conn.fetch(f"SELECT version, checksum FROM {_quoted(_LEDGER_TABLE)} ORDER BY version")
    return {row["version"]: row["checksum"] for row in rows}


async def _run_script(conn: asyncpg.Connection, sql: str, *, what: str) -> None:
    transaction = await conn.fetchval("SELECT txid_current()")
    try:
        await asyncio.wait_for(conn.execute(sql), MIGRATION_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        conn.terminate()
        raise WorkspaceDatabaseError("migration_timeout", f"{what} took too long and was stopped.") from None
    except asyncpg.PostgresError as exc:
        raise WorkspaceDatabaseError("migration_failed", f"{what} failed: {exc}") from None
    if await conn.fetchval("SELECT txid_current()") != transaction:
        raise WorkspaceDatabaseError("migration_ends_transaction", f"{what} ended its transaction.")


async def _record(db: AsyncSession, runtime: WorkspaceRuntime, migration: Migration, user_id: str | None) -> None:
    existing = (
        await db.execute(
            select(WorkspaceRuntimeMigration).where(
                WorkspaceRuntimeMigration.workspace_id == runtime.workspace_id,
                WorkspaceRuntimeMigration.version == migration.version,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(WorkspaceRuntimeMigration(
            entity_id=runtime.entity_id, workspace_id=runtime.workspace_id, version=migration.version,
            name=migration.name, up_sql=migration.up_sql, down_sql=migration.down_sql,
            checksum=migration.checksum, applied_by=user_id,
        ))


async def apply_migrations(
    db: AsyncSession, *, workspace_id: str, migrations: Sequence[Migration], user_id: str | None = None,
) -> list[int]:
    """Bring the Workspace's structure up to the end of ``migrations``.

    All pending changes run in one transaction: either every one of them is
    in place afterwards, or none is. Returns the versions applied now.
    """
    check_migrations(migrations)
    runtime = await _ready_runtime(db, workspace_id)
    owner = await _as_role(runtime, OWNER)
    applied_now: list[int] = []
    try:
        async with owner.transaction():
            await owner.execute(f"LOCK TABLE {_quoted(_LEDGER_TABLE)} IN EXCLUSIVE MODE")
            applied = await _applied(owner)
            if applied and max(applied) > len(migrations):
                raise WorkspaceDatabaseError(
                    "migrations_behind",
                    f"This Workspace is already on change {max(applied)}; the list given ends at {len(migrations)}.",
                )
            for migration in migrations:
                if migration.version in applied:
                    if applied[migration.version] != migration.checksum:
                        raise WorkspaceDatabaseError(
                            "migration_changed",
                            f"Change {migration.version} has already run and cannot be edited. Add a new change instead.",
                        )
                    await _record(db, runtime, migration, user_id)
                    continue
                await _run_script(owner, migration.up_sql, what=f"Change {migration.version} ({migration.name})")
                await owner.execute(
                    f"INSERT INTO {_quoted(_LEDGER_TABLE)} (version, name, checksum) VALUES ($1, $2, $3)",
                    migration.version, migration.name, migration.checksum,
                )
                await _record(db, runtime, migration, user_id)
                applied_now.append(migration.version)
            runtime.schema_version = len(migrations)
            await db.flush()
    finally:
        if not owner.is_closed():
            await owner.close()
    return applied_now


async def revert_to(db: AsyncSession, *, workspace_id: str, version: int) -> list[int]:
    """Undo every structure change after ``version``, newest first, in one transaction."""
    runtime = await _ready_runtime(db, workspace_id)
    stored = {
        row.version: row
        for row in (
            await db.execute(
                select(WorkspaceRuntimeMigration).where(WorkspaceRuntimeMigration.workspace_id == workspace_id)
            )
        ).scalars()
    }
    owner = await _as_role(runtime, OWNER)
    undone: list[int] = []
    try:
        async with owner.transaction():
            await owner.execute(f"LOCK TABLE {_quoted(_LEDGER_TABLE)} IN EXCLUSIVE MODE")
            for applied_version in sorted(await _applied(owner), reverse=True):
                if applied_version <= version:
                    break
                row = stored.get(applied_version)
                if row is None:
                    raise WorkspaceDatabaseError(
                        "migration_way_back_missing", f"The statements that undo change {applied_version} are not on record."
                    )
                await _run_script(owner, row.down_sql, what=f"Undoing change {applied_version} ({row.name})")
                await owner.execute(f"DELETE FROM {_quoted(_LEDGER_TABLE)} WHERE version = $1", applied_version)
                await db.delete(row)
                undone.append(applied_version)
            runtime.schema_version = max(0, version)
            await db.flush()
    finally:
        if not owner.is_closed():
            await owner.close()
    return undone


# ── Reading and changing rows ─────────────────────────────────────────


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(item) for item in value]
    return str(value)


def _bound(statement: Any, params: Iterable[Any]) -> list[Any]:
    """Values as they arrive from JSON, turned into what each placeholder's type needs."""
    import json

    values = list(params)
    types = [parameter.name for parameter in statement.get_parameters()]
    if len(values) != len(types):
        raise WorkspaceDatabaseError(
            "wrong_number_of_values", f"The statement has {len(types)} placeholders but {len(values)} values were given."
        )
    converters = {
        "date": date.fromisoformat,
        "timestamp": datetime.fromisoformat,
        "timestamptz": datetime.fromisoformat,
        "time": time.fromisoformat,
        "timetz": time.fromisoformat,
        "numeric": Decimal,
        "uuid": UUID,
        "int2": int, "int4": int, "int8": int,
        "float4": float, "float8": float,
    }
    bound: list[Any] = []
    for position, (value, type_name) in enumerate(zip(values, types), start=1):
        try:
            if value is None:
                pass
            elif type_name in {"json", "jsonb"}:
                value = value if isinstance(value, str) else json.dumps(value)
            elif type_name in {"text", "varchar", "bpchar"} and not isinstance(value, str):
                value = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
            elif isinstance(value, str) and type_name in converters:
                value = converters[type_name](value)
            elif type_name == "numeric" and isinstance(value, (int, float)):
                value = Decimal(str(value))
        except (ValueError, ArithmeticError):
            raise WorkspaceDatabaseError(
                "bad_value", f"Value {position} is not a usable {type_name}: {value!r}."
            ) from None
        bound.append(value)
    return bound


def _check_statement(sql: str) -> str:
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        raise WorkspaceDatabaseError("empty_statement", "No statement was given.")
    if len(sql) > MAX_STATEMENT_CHARS:
        raise WorkspaceDatabaseError("statement_too_long", "The statement is too long.")
    return sql


def _refused(exc: asyncpg.PostgresError) -> WorkspaceDatabaseError:
    if isinstance(exc, asyncpg.QueryCanceledError):
        return WorkspaceDatabaseError("statement_timeout", "The statement took too long and was stopped.")
    if isinstance(exc, (asyncpg.InsufficientPrivilegeError, asyncpg.ReadOnlySQLTransactionError)):
        return WorkspaceDatabaseError("not_allowed", f"Not allowed here: {exc}")
    return WorkspaceDatabaseError("statement_failed", str(exc))


_DELETES = re.compile(r"^\s*delete\b", re.I)


def max_bytes() -> int:
    raw = os.getenv("WORKSPACE_DATABASE_MAX_BYTES", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_MAX_BYTES


async def _used_bytes(conn: asyncpg.Connection, schema: str) -> int:
    return int(await conn.fetchval(
        "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = $1 AND c.relkind IN ('r', 'm')",
        schema,
    ))


async def service_connection_url(db: AsyncSession, *, workspace_id: str) -> str:
    """The address the Workspace's own service signs in with: its rows, never its structure.

    It carries a password. Hand it only to that Workspace's service and never log it.
    """
    runtime = await _ready_runtime(db, workspace_id)
    url, _ = _data_url()
    role = _role(runtime.schema_name, WRITER)
    return url.set(
        drivername="postgresql", username=role, password=_password(role, runtime.credential_rotation), query={},
    ).render_as_string(hide_password=False)


async def usage(db: AsyncSession, *, workspace_id: str) -> dict[str, int]:
    """How much of its allowance the Workspace's database is using."""
    runtime = await _ready_runtime(db, workspace_id)
    conn = await _as_role(runtime, READER)
    try:
        return {"used_bytes": await _used_bytes(conn, runtime.schema_name), "max_bytes": max_bytes()}
    finally:
        await conn.close()


async def read(
    db: AsyncSession, *, workspace_id: str, sql: str, params: Iterable[Any] = (), limit: int = READ_ROW_LIMIT,
) -> dict[str, Any]:
    """Run one statement that only reads. Never changes anything."""
    runtime = await _ready_runtime(db, workspace_id)
    sql = _check_statement(sql)
    limit = max(1, min(int(limit), READ_ROW_LIMIT))
    conn = await _as_role(runtime, READER)
    try:
        async with conn.transaction(readonly=True):
            statement = await conn.prepare(sql)
            columns = [attribute.name for attribute in statement.get_attributes()]
            cursor = await statement.cursor(*_bound(statement, params))
            rows = await cursor.fetch(limit + 1)
    except asyncpg.PostgresError as exc:
        raise _refused(exc) from None
    except (asyncpg.InterfaceError, asyncpg.DataError) as exc:
        raise WorkspaceDatabaseError("statement_failed", str(exc)) from None
    finally:
        await conn.close()
    return {
        "columns": columns,
        "rows": [[_plain(value) for value in row.values()] for row in rows[:limit]],
        "truncated": len(rows) > limit,
    }


async def write(db: AsyncSession, *, workspace_id: str, sql: str, params: Iterable[Any] = ()) -> dict[str, Any]:
    """Run one statement that changes rows. It cannot change structure."""
    runtime = await _ready_runtime(db, workspace_id)
    sql = _check_statement(sql)
    conn = await _as_role(runtime, WRITER)
    try:
        if not _DELETES.match(sql) and await _used_bytes(conn, runtime.schema_name) >= max_bytes():
            raise WorkspaceDatabaseError(
                "database_full",
                "This Workspace's database is full. Delete rows it no longer needs, or ask for a larger one.",
            )
        async with conn.transaction():
            statement = await conn.prepare(sql)
            columns = [attribute.name for attribute in statement.get_attributes()]
            rows = await statement.fetch(*_bound(statement, params))
            status = statement.get_statusmsg()
    except asyncpg.PostgresError as exc:
        raise _refused(exc) from None
    except (asyncpg.InterfaceError, asyncpg.DataError) as exc:
        raise WorkspaceDatabaseError("statement_failed", str(exc)) from None
    finally:
        await conn.close()
    count = status.rsplit(" ", 1)[-1] if status else ""
    return {
        "status": status,
        "row_count": int(count) if count.isdigit() else len(rows),
        "columns": columns,
        "rows": [[_plain(value) for value in row.values()] for row in rows[:READ_ROW_LIMIT]],
    }


async def list_tables(db: AsyncSession, *, workspace_id: str) -> list[dict[str, Any]]:
    """The Workspace's tables with their columns and how many rows each holds."""
    runtime = await _ready_runtime(db, workspace_id)
    conn = await _as_role(runtime, READER)
    try:
        tables = await conn.fetch(
            "SELECT c.relname AS name, c.reltuples::bigint AS estimated_rows, "
            "pg_total_relation_size(c.oid) AS bytes "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            # Tables named _manor_… are the platform's own bookkeeping, not the Workspace's data.
            "WHERE n.nspname = $1 AND c.relkind = 'r' AND left(c.relname, 7) <> '_manor_' ORDER BY c.relname",
            runtime.schema_name,
        )
        columns = await conn.fetch(
            "SELECT table_name, column_name, data_type, is_nullable = 'YES' AS nullable "
            "FROM information_schema.columns WHERE table_schema = $1 ORDER BY table_name, ordinal_position",
            runtime.schema_name,
        )
        # Postgres only estimates row counts, and says 0 for a table it has
        # not analysed yet. A small table is cheap to count exactly.
        exact: dict[str, int] = {}
        for table in tables:
            if table["bytes"] <= _EXACT_COUNT_MAX_BYTES:
                name = table["name"].replace('"', '""')
                exact[table["name"]] = await conn.fetchval(f'SELECT count(*) FROM "{name}"')
    finally:
        await conn.close()
    by_table: dict[str, list[dict[str, Any]]] = {}
    for column in columns:
        by_table.setdefault(column["table_name"], []).append(
            {"name": column["column_name"], "type": column["data_type"], "nullable": column["nullable"]}
        )
    return [
        {
            "name": table["name"],
            "rows": exact.get(table["name"], max(0, table["estimated_rows"])),
            "rows_exact": table["name"] in exact,
            "bytes": table["bytes"],
            "columns": by_table.get(table["name"], []),
        }
        for table in tables
    ]


async def table_rows(
    db: AsyncSession, *, workspace_id: str, table: str, limit: int = 50, offset: int = 0,
) -> dict[str, Any]:
    """One page of a table, for looking at it."""
    known = {entry["name"] for entry in await list_tables(db, workspace_id=workspace_id)}
    if table not in known:
        raise WorkspaceDatabaseError("no_such_table", "This Workspace has no table by that name.")
    limit = max(1, min(int(limit), READ_ROW_LIMIT))
    page = await read(
        db, workspace_id=workspace_id,
        sql=f'SELECT * FROM "{table.replace(chr(34), chr(34) * 2)}" OFFSET $1',
        params=(max(0, int(offset)),), limit=limit,
    )
    return {**page, "table": table, "limit": limit, "offset": max(0, int(offset))}


# ── Copies for rehearsal ──────────────────────────────────────────────

# A copy takes the rows too only up to this size; a larger database is
# rehearsed on its structure alone, and the report says so.
COPY_ROWS_MAX_BYTES = 200 * 1024 * 1024
COPY_MAX_AGE = timedelta(hours=1)


async def _tables_in_copy_order(admin: asyncpg.Connection, schema: str) -> list[str] | None:
    """The schema's tables, each after the tables its foreign keys point at; None on a cycle."""
    tables = [row["relname"] for row in await admin.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = $1 AND c.relkind = 'r' AND c.relname <> $2 ORDER BY c.relname",
        schema, _LEDGER_TABLE,
    )]
    needs: dict[str, set[str]] = {table: set() for table in tables}
    for row in await admin.fetch(
        "SELECT src.relname AS child, dst.relname AS parent FROM pg_constraint k "
        "JOIN pg_class src ON src.oid = k.conrelid JOIN pg_class dst ON dst.oid = k.confrelid "
        "JOIN pg_namespace n ON n.oid = src.relnamespace WHERE k.contype = 'f' AND n.nspname = $1",
        schema,
    ):
        if row["child"] in needs and row["parent"] in needs and row["child"] != row["parent"]:
            needs[row["child"]].add(row["parent"])
    ordered: list[str] = []
    while needs:
        ready = sorted(table for table, parents in needs.items() if not parents)
        if not ready:
            return None
        for table in ready:
            ordered.append(table)
            del needs[table]
        for parents in needs.values():
            parents.difference_update(ready)
    return ordered


async def make_copy(db: AsyncSession, *, workspace_id: str) -> tuple[str, bool]:
    """A throwaway database shaped like the Workspace's, with its rows when they fit.

    The structure is rebuilt by replaying the structure changes the Workspace
    has applied, so it is the Workspace's own by construction. Returns the
    copy's id (use it like a Workspace id with every function here) and
    whether the rows were copied. The caller removes it with ``drop``.
    """
    live = await _ready_runtime(db, workspace_id)
    recorded = (await db.execute(
        select(WorkspaceRuntimeMigration)
        .where(WorkspaceRuntimeMigration.workspace_id == workspace_id)
        .order_by(WorkspaceRuntimeMigration.version)
    )).scalars().all()
    from packages.core.models.base import generate_ulid

    copy_id = generate_ulid()
    copy = await provision(db, workspace_id=copy_id, entity_id=live.entity_id, check_company_rules=False)
    copy.rehearsal_of = workspace_id
    await db.flush()
    await apply_migrations(db, workspace_id=copy_id, migrations=[
        Migration(row.version, row.name, row.up_sql, row.down_sql) for row in recorded
    ])

    admin = await _admin()
    try:
        source, target = _quoted(live.schema_name), _quoted(copy.schema_name)
        if await _used_bytes(admin, live.schema_name) > COPY_ROWS_MAX_BYTES:
            return copy_id, False
        order = await _tables_in_copy_order(admin, live.schema_name)
        async with admin.transaction():
            if order is None:
                # Tables that point at each other: copy with their checks off for this transaction.
                await admin.execute("SET LOCAL session_replication_role = replica")
                order = [row["relname"] for row in await admin.fetch(
                    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = $1 AND c.relkind = 'r' AND c.relname <> $2", live.schema_name, _LEDGER_TABLE,
                )]
            for table in order:
                name = _quoted_any(table)
                await admin.execute(f"INSERT INTO {target}.{name} OVERRIDING SYSTEM VALUE SELECT * FROM {source}.{name}")
            # Counters continue where the Workspace's are, so new rows get fresh ids.
            for row in await admin.fetch(
                "SELECT c.relname AS table_name, a.attname AS column_name, "
                "pg_get_serial_sequence(quote_ident($1) || '.' || quote_ident(c.relname), a.attname) AS sequence "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
                "WHERE n.nspname = $1 AND c.relkind = 'r'", copy.schema_name,
            ):
                if row["sequence"]:
                    await admin.execute(
                        f"SELECT setval($1::regclass, coalesce((SELECT max({_quoted_any(row['column_name'])}) "
                        f"FROM {target}.{_quoted_any(row['table_name'])}), 0) + 1, false)",
                        row["sequence"],
                    )
    finally:
        await admin.close()
    return copy_id, True


def _quoted_any(identifier: str) -> str:
    """Quote a name Postgres reported (a Workspace's own table or column)."""
    return '"' + identifier.replace('"', '""') + '"'


async def sweep_rehearsal_copies(db: AsyncSession, *, older_than: timedelta = COPY_MAX_AGE) -> int:
    """Remove rehearsal copies a crashed rehearsal left behind."""
    stale = (await db.execute(
        select(WorkspaceRuntime.workspace_id).where(
            WorkspaceRuntime.rehearsal_of.is_not(None),
            WorkspaceRuntime.created_at < datetime.now(timezone.utc) - older_than,
        )
    )).scalars().all()
    for copy_id in stale:
        await drop(db, workspace_id=copy_id)
    return len(stale)
