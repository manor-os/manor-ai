"""A Workspace's own database: what it can reach, and how its structure changes."""
from __future__ import annotations

import pytest
import pytest_asyncio

from packages.core.models.base import generate_ulid
from packages.core.services import workspace_database as wsdb
from packages.core.services.workspace_database import Migration, WorkspaceDatabaseError

pytestmark = pytest.mark.asyncio

COURSES = Migration(
    1, "courses",
    "CREATE TABLE courses (id serial PRIMARY KEY, title text NOT NULL, seats integer NOT NULL CHECK (seats >= 0))",
    "DROP TABLE courses",
)
SIGNUPS = Migration(
    2, "signups",
    "CREATE TABLE signups (id serial PRIMARY KEY, course_id integer NOT NULL REFERENCES courses(id), email text NOT NULL)",
    "DROP TABLE signups",
)


@pytest_asyncio.fixture
async def workspace(db_session):
    """A Workspace id with a database of its own, removed afterwards."""
    made: list[str] = []

    async def make() -> str:
        workspace_id = generate_ulid()
        await wsdb.provision(db_session, workspace_id=workspace_id, entity_id=generate_ulid())
        made.append(workspace_id)
        return workspace_id

    yield make
    await db_session.rollback()
    for workspace_id in made:
        if await wsdb.get_runtime(db_session, workspace_id) is None:
            # The row was rolled back with the test; the schema and roles were not.
            await wsdb.provision(db_session, workspace_id=workspace_id, entity_id=generate_ulid())
        await wsdb.drop(db_session, workspace_id=workspace_id)
    await db_session.commit()


async def _refusal(awaitable) -> str:
    with pytest.raises(WorkspaceDatabaseError) as refused:
        await awaitable
    return refused.value.code


async def test_rows_are_changed_and_read_through_separate_roles(db_session, workspace):
    ws = await workspace()
    assert await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES, SIGNUPS]) == [1, 2]

    made = await wsdb.write(
        db_session, workspace_id=ws,
        sql="INSERT INTO courses (title, seats) VALUES ($1, $2) RETURNING id", params=("Pottery", 12),
    )
    assert made["row_count"] == 1
    course_id = made["rows"][0][0]

    page = await wsdb.read(db_session, workspace_id=ws, sql="SELECT title, seats FROM courses WHERE id = $1", params=(course_id,))
    assert page == {"columns": ["title", "seats"], "rows": [["Pottery", 12]], "truncated": False}

    tables = {table["name"]: [column["name"] for column in table["columns"]] for table in await wsdb.list_tables(db_session, workspace_id=ws)}
    assert tables == {"courses": ["id", "title", "seats"], "signups": ["id", "course_id", "email"]}
    assert (await wsdb.table_rows(db_session, workspace_id=ws, table="courses"))["rows"] == [[course_id, "Pottery", 12]]
    counts = {table["name"]: (table["rows"], table["rows_exact"]) for table in await wsdb.list_tables(db_session, workspace_id=ws)}
    assert counts == {"courses": (1, True), "signups": (0, True)}  # counted, not Postgres's stale estimate
    assert await _refusal(wsdb.table_rows(db_session, workspace_id=ws, table="pg_authid")) == "no_such_table"


async def test_values_that_arrive_as_json_fit_the_column_types(db_session, workspace):
    ws = await workspace()
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[Migration(
        1, "bookings",
        "CREATE TABLE bookings (id uuid PRIMARY KEY, day date, at timestamptz, price numeric(10,2), party integer, note text, extra jsonb)",
        "DROP TABLE bookings",
    )])
    booking = "0b0f3c9e-6d1a-4c53-9d0c-1f2a3b4c5d6e"
    await wsdb.write(
        db_session, workspace_id=ws,
        sql="INSERT INTO bookings VALUES ($1, $2, $3, $4, $5, $6, $7)",
        params=[booking, "2026-12-05", "2026-12-05T18:30:00+08:00", "128.50", "4", 42, {"window": True}],
    )
    page = await wsdb.read(db_session, workspace_id=ws, sql="SELECT * FROM bookings WHERE day = $1", params=["2026-12-05"])
    assert page["rows"] == [[booking, "2026-12-05", "2026-12-05T10:30:00+00:00", "128.50", 4, "42", '{"window": true}']]

    assert await _refusal(wsdb.write(
        db_session, workspace_id=ws, sql="INSERT INTO bookings (id, day) VALUES ($1, $2)", params=[booking, "next Friday"],
    )) == "bad_value"
    assert await _refusal(wsdb.read(db_session, workspace_id=ws, sql="SELECT $1::int", params=[])) == "wrong_number_of_values"


async def test_reading_never_changes_anything_and_writing_never_changes_structure(db_session, workspace):
    ws = await workspace()
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES])

    for statement in (
        "INSERT INTO courses (title, seats) VALUES ('x', 1)",
        "DELETE FROM courses",
        "CREATE TABLE sneaky (id int)",
    ):
        assert await _refusal(wsdb.read(db_session, workspace_id=ws, sql=statement)) == "not_allowed"
    for statement in ("CREATE TABLE sneaky (id int)", "DROP TABLE courses", "ALTER TABLE courses ADD COLUMN note text"):
        assert await _refusal(wsdb.write(db_session, workspace_id=ws, sql=statement)) == "not_allowed"
    # The record of applied changes is not the Workspace's to edit or read.
    assert await _refusal(wsdb.write(db_session, workspace_id=ws, sql="DELETE FROM _manor_migrations")) == "not_allowed"
    # One statement per call: a second one cannot ride along.
    assert await _refusal(
        wsdb.write(db_session, workspace_id=ws, sql="INSERT INTO courses (title, seats) VALUES ('a', 1); DELETE FROM courses")
    ) == "statement_failed"

    assert [table["name"] for table in await wsdb.list_tables(db_session, workspace_id=ws)] == ["courses"]
    assert (await wsdb.read(db_session, workspace_id=ws, sql="SELECT count(*) FROM courses"))["rows"] == [[0]]


async def test_a_workspace_cannot_reach_the_platform_or_another_workspace(db_session, workspace):
    ours, theirs = await workspace(), await workspace()
    await wsdb.apply_migrations(db_session, workspace_id=ours, migrations=[COURSES])
    await wsdb.apply_migrations(db_session, workspace_id=theirs, migrations=[COURSES])
    await wsdb.write(db_session, workspace_id=theirs, sql="INSERT INTO courses (title, seats) VALUES ('Theirs', 3)")
    their_schema = wsdb.schema_name_for(theirs)

    for run in (wsdb.read, wsdb.write):
        assert await _refusal(run(db_session, workspace_id=ours, sql=f"SELECT * FROM {their_schema}.courses")) == "not_allowed"
        # Trying to become someone else, or the platform's own user, does not work either.
        assert await _refusal(run(db_session, workspace_id=ours, sql=f"SET ROLE {their_schema}_owner")) in {"not_allowed", "statement_failed"}
    assert (await wsdb.read(db_session, workspace_id=ours, sql="SELECT count(*) FROM courses"))["rows"] == [[0]]

    # A structure change runs as the Workspace's owner role, which is just as confined.
    reach = Migration(2, "reach", f"CREATE TABLE copied AS SELECT * FROM {their_schema}.courses", "DROP TABLE copied")
    assert await _refusal(wsdb.apply_migrations(db_session, workspace_id=ours, migrations=[COURSES, reach])) == "migration_failed"
    elsewhere = Migration(2, "elsewhere", "CREATE SCHEMA elsewhere", "DROP SCHEMA elsewhere")
    assert await _refusal(wsdb.apply_migrations(db_session, workspace_id=ours, migrations=[COURSES, elsewhere])) == "migration_failed"

    # The same roles get nowhere in the platform's own database.
    import asyncpg

    platform = wsdb._platform_url()
    role = f"{wsdb.schema_name_for(ours)}_owner"
    runtime = await wsdb.get_runtime(db_session, ours)
    try:
        conn = await wsdb._connect(platform, user=role, password=wsdb._password(role, runtime.credential_rotation))
    except asyncpg.PostgresError:
        return  # Not even allowed to connect, as on a separate cluster.
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetch("SELECT * FROM public.users LIMIT 1")
    finally:
        await conn.close()


async def test_structure_changes_apply_together_and_can_be_undone(db_session, workspace):
    ws = await workspace()
    broken = Migration(2, "broken", "CREATE TABLE half (id int); SELECT 1 / 0", "DROP TABLE half")

    assert await _refusal(wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES, broken])) == "migration_failed"
    assert await wsdb.list_tables(db_session, workspace_id=ws) == []  # not even the first change stayed

    assert await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES, SIGNUPS]) == [1, 2]
    assert await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES, SIGNUPS]) == []
    assert (await wsdb.get_runtime(db_session, ws)).schema_version == 2

    edited = Migration(1, "courses", COURSES.up_sql + " ", COURSES.down_sql)
    assert await _refusal(wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[edited, SIGNUPS])) == "migration_changed"
    assert await _refusal(wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES])) == "migrations_behind"

    assert await wsdb.revert_to(db_session, workspace_id=ws, version=1) == [2]
    assert [table["name"] for table in await wsdb.list_tables(db_session, workspace_id=ws)] == ["courses"]
    assert (await wsdb.get_runtime(db_session, ws)).schema_version == 1


@pytest.mark.parametrize("up_sql", [
    "CREATE TABLE a (id int); COMMIT; CREATE TABLE b (id int)",
    "ROLLBACK",
    "begin; create table a (id int)",
])
async def test_a_structure_change_may_not_end_its_own_transaction(up_sql):
    with pytest.raises(WorkspaceDatabaseError) as refused:
        wsdb.check_migrations([Migration(1, "escape", up_sql, "DROP TABLE a")])
    assert refused.value.code == "migration_ends_transaction"


async def test_a_function_body_may_use_begin_and_end():
    wsdb.check_migrations([Migration(
        1, "trigger",
        "CREATE FUNCTION touch() RETURNS trigger AS $$ BEGIN NEW.seats := NEW.seats; RETURN NEW; END; $$ LANGUAGE plpgsql",
        "DROP FUNCTION touch()",
    )])


async def test_dropping_removes_the_schema_and_its_roles(db_session, workspace):
    ws = await workspace()
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES])
    schema = wsdb.schema_name_for(ws)

    assert await wsdb.drop(db_session, workspace_id=ws) is True
    assert await wsdb.drop(db_session, workspace_id=ws) is False

    admin = await wsdb._admin()
    try:
        assert await admin.fetchval("SELECT count(*) FROM pg_namespace WHERE nspname = $1", schema) == 0
        assert await admin.fetchval("SELECT count(*) FROM pg_roles WHERE rolname LIKE $1", f"{schema}_%") == 0
    finally:
        await admin.close()
    assert await _refusal(wsdb.read(db_session, workspace_id=ws, sql="SELECT 1")) == "no_database"


async def test_a_full_database_takes_no_more_rows_until_some_are_deleted(db_session, workspace, monkeypatch):
    ws = await workspace()
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES])
    add = "INSERT INTO courses (title, seats) VALUES ('Pottery', 12)"
    await wsdb.write(db_session, workspace_id=ws, sql=add)
    used = (await wsdb.usage(db_session, workspace_id=ws))["used_bytes"]
    assert used > 0

    monkeypatch.setenv("WORKSPACE_DATABASE_MAX_BYTES", str(used))
    assert await _refusal(wsdb.write(db_session, workspace_id=ws, sql=add)) == "database_full"
    assert await _refusal(wsdb.write(db_session, workspace_id=ws, sql="UPDATE courses SET seats = 13")) == "database_full"
    # Reading and deleting still work: that is the way out.
    assert (await wsdb.read(db_session, workspace_id=ws, sql="SELECT count(*) FROM courses"))["rows"] == [[1]]
    assert (await wsdb.write(db_session, workspace_id=ws, sql="DELETE FROM courses"))["row_count"] == 1

    monkeypatch.setenv("WORKSPACE_DATABASE_MAX_BYTES", str(used + 10_000_000))
    assert (await wsdb.write(db_session, workspace_id=ws, sql=add))["row_count"] == 1


async def test_a_database_left_by_a_rolled_back_creation_is_swept_but_live_ones_stay(db_session, workspace):
    from datetime import timedelta

    from packages.core.models.workspace import Workspace

    kept = await workspace()
    db_session.add(Workspace(id=kept, entity_id=generate_ulid(), name="Kept"))
    await db_session.commit()
    orphan = generate_ulid()
    await wsdb.provision(db_session, workspace_id=orphan, entity_id=generate_ulid())
    await db_session.rollback()  # the Workspace's creation failed after its database was made
    kept_schema, orphan_schema = wsdb.schema_name_for(kept), wsdb.schema_name_for(orphan)

    # Too new to judge: its Workspace may still be on its way.
    assert orphan_schema not in await wsdb.sweep_orphans(db_session)

    removed = await wsdb.sweep_orphans(db_session, older_than=timedelta(0))
    assert orphan_schema in removed and kept_schema not in removed
    admin = await wsdb._admin()
    try:
        assert await admin.fetchval("SELECT count(*) FROM pg_namespace WHERE nspname = $1", orphan_schema) == 0
        assert await admin.fetchval("SELECT count(*) FROM pg_roles WHERE rolname LIKE $1", f"{orphan_schema}_%") == 0
        assert await admin.fetchval("SELECT count(*) FROM pg_namespace WHERE nspname = $1", kept_schema) == 1
    finally:
        await admin.close()


# ── The routes people and coding tools use ──


async def _signed_in(client, username: str) -> dict:
    await client.post("/api/v1/auth/register", json={
        "email": f"{username}@example.com", "username": username, "password": "testpass123",
        "display_name": username, "entity_name": f"{username} co",
    })
    token = (await client.post("/api/v1/auth/login", json={"username": username, "password": "testpass123"})).json()
    return {"Authorization": f"Bearer {token['access_token']}"}


async def test_routes_set_up_change_show_and_export_a_workspace_database(client, db_session):
    from sqlalchemy import select

    from packages.core.models.audit import AuditLog

    headers = await _signed_in(client, "dbbuilder")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Course sign-ups"})).json()["id"]
    base = f"/api/v1/workspaces/{ws}/database"
    try:
        assert (await client.get(base, headers=headers)).json()["exists"] is False
        assert (await client.post(f"{base}/query", headers=headers, json={"sql": "SELECT 1"})).status_code == 404

        created = await client.post(base, headers=headers)
        assert created.status_code == 201 and created.json()["status"] == "ready"

        migrations = [{"version": m.version, "name": m.name, "up_sql": m.up_sql, "down_sql": m.down_sql} for m in (COURSES, SIGNUPS)]
        applied = (await client.post(f"{base}/migrations", headers=headers, json={"migrations": migrations})).json()
        assert applied["applied"] == [1, 2]
        assert [table["name"] for table in applied["tables"]] == ["courses", "signups"]
        assert [(m["version"], m["name"]) for m in applied["migrations"]] == [(1, "courses"), (2, "signups")]

        migrations[0]["up_sql"] += " "
        changed = await client.post(f"{base}/migrations", headers=headers, json={"migrations": migrations})
        assert changed.status_code == 409 and changed.json()["detail"]["code"] == "migration_changed"

        await wsdb.write(db_session, workspace_id=ws, sql="INSERT INTO courses (title, seats) VALUES ('Pottery', 12)")
        rows = (await client.get(f"{base}/tables/courses/rows", headers=headers)).json()
        assert rows["columns"] == ["id", "title", "seats"] and rows["rows"] == [[1, "Pottery", 12]]
        assert (await client.get(f"{base}/tables/users/rows", headers=headers)).status_code == 404

        queried = await client.post(f"{base}/query", headers=headers, json={"sql": "SELECT title FROM courses WHERE seats > $1", "params": [5]})
        assert queried.json()["rows"] == [["Pottery"]]
        refused = await client.post(f"{base}/query", headers=headers, json={"sql": "DELETE FROM courses"})
        assert refused.status_code == 422 and refused.json()["detail"]["code"] == "not_allowed"

        exported = await client.get(f"{base}/tables/courses/export", headers=headers)
        assert exported.headers["content-type"].startswith("text/csv")
        assert exported.text.splitlines() == ["id,title,seats", "1,Pottery,12"]

        reverted = (await client.post(f"{base}/revert", headers=headers, json={"version": 1})).json()
        assert reverted["undone"] == [2] and reverted["schema_version"] == 1

        # Someone from another company gets nothing, not even whether it exists.
        outsider = await _signed_in(client, "dboutsider")
        for response in (
            await client.get(base, headers=outsider),
            await client.get(f"{base}/tables/courses/rows", headers=outsider),
            await client.post(f"{base}/query", headers=outsider, json={"sql": "SELECT 1"}),
        ):
            assert response.status_code in {403, 404}

        # Every look at the data is on record, with who looked.
        actions = (await db_session.execute(
            select(AuditLog.action).where(AuditLog.resource_id == ws, AuditLog.action.like("workspace_database.%"))
        )).scalars().all()
        assert sorted(actions) == sorted([
            "workspace_database.created", "workspace_database.structure_changed", "workspace_database.table_viewed",
            "workspace_database.queried", "workspace_database.table_exported", "workspace_database.structure_reverted",
        ])
    finally:
        await db_session.rollback()
        await wsdb.drop(db_session, workspace_id=ws)
        await db_session.commit()


async def test_a_trial_provider_sees_the_customers_tables_but_cannot_query_or_export_them(client, db_session):
    """The user's decision: during a trial the provider can look, not take away."""
    from tests.test_collaborator_boundary import minted_in

    _, _, customer, _, target, _, provider = await minted_in(client, db_session)
    base = f"/api/v1/workspaces/{target}/database"
    try:
        # The provider builds: creating the database and its structure is part of the trial.
        assert (await client.post(base, headers=provider)).status_code == 201
        structure = [{"version": COURSES.version, "name": COURSES.name, "up_sql": COURSES.up_sql, "down_sql": COURSES.down_sql}]
        assert (await client.post(f"{base}/migrations", headers=provider, json={"migrations": structure})).status_code == 200
        await wsdb.write(db_session, workspace_id=target, sql="INSERT INTO courses (title, seats) VALUES ('Pottery', 12)")

        assert [table["name"] for table in (await client.get(base, headers=provider)).json()["tables"]] == ["courses"]
        looked = await client.get(f"{base}/tables/courses/rows", headers=provider)
        assert looked.status_code == 200 and looked.json()["rows"] == [[1, "Pottery", 12]]

        for refused in (
            await client.post(f"{base}/query", headers=provider, json={"sql": "SELECT * FROM courses"}),
            await client.get(f"{base}/tables/courses/export", headers=provider),
        ):
            assert refused.status_code == 403, refused.text
            assert refused.json()["detail"] == "This page is not available to external collaborators"

        # The customer's own people can do both.
        assert (await client.post(f"{base}/query", headers=customer, json={"sql": "SELECT title FROM courses"})).json()["rows"] == [["Pottery"]]
        assert (await client.get(f"{base}/tables/courses/export", headers=customer)).text.splitlines() == ["id,title,seats", "1,Pottery,12"]
    finally:
        await db_session.rollback()
        await wsdb.drop(db_session, workspace_id=target)
        await db_session.commit()


# ── What the Workspace's AI staff can do with it ──


@pytest_asyncio.fixture
async def staffed_workspace(db_session, monkeypatch):
    """A real Workspace row with a database, and tools pointed at the test database."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from packages.core import database
    from packages.core.models.workspace import Workspace

    monkeypatch.setattr(database, "async_session", async_sessionmaker(db_session.bind, expire_on_commit=False))
    entity_id, workspace_id = generate_ulid(), generate_ulid()
    db_session.add(Workspace(id=workspace_id, entity_id=entity_id, name="Course sign-ups"))
    await db_session.commit()
    yield entity_id, workspace_id
    await db_session.rollback()
    await wsdb.drop(db_session, workspace_id=workspace_id)
    await db_session.commit()


async def _tool(handler, entity_id, workspace_id, **arguments):
    import json

    return json.loads(await handler(entity_id=entity_id, workspace_id=workspace_id, **arguments))


async def test_ai_staff_read_and_change_rows_but_never_structure(db_session, staffed_workspace):
    from packages.core.ai.tools.workspace_data_tools import _workspace_data_read as read_tool
    from packages.core.ai.tools.workspace_data_tools import _workspace_data_write as write_tool

    entity_id, ws = staffed_workspace
    assert (await _tool(read_tool, entity_id, ws))["error"]["code"] == "no_database"

    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES])
    await db_session.commit()

    listed = await _tool(read_tool, entity_id, ws)
    assert [(table["name"], table["rows"]) for table in listed["tables"]] == [("courses", 0)]

    made = await _tool(write_tool, entity_id, ws, sql="INSERT INTO courses (title, seats) VALUES ($1, $2) RETURNING id", values=["Pottery", "12"])
    assert made["ok"] and made["row_count"] == 1
    found = await _tool(read_tool, entity_id, ws, sql="SELECT title, seats FROM courses WHERE seats >= $1", values=[10])
    assert found["rows"] == [["Pottery", 12]]

    assert (await _tool(write_tool, entity_id, ws, sql="DROP TABLE courses"))["error"]["code"] == "not_allowed"
    assert (await _tool(read_tool, entity_id, ws, sql="DELETE FROM courses"))["error"]["code"] == "not_allowed"
    assert (await _tool(write_tool, entity_id, ws, sql=""))["error"]["code"] == "empty_statement"
    # The Workspace must belong to the company the run is for.
    assert (await _tool(read_tool, generate_ulid(), ws))["error"]["code"] == "missing_workspace_context"
    assert (await _tool(read_tool, entity_id, ""))["error"]["code"] == "missing_workspace_context"


async def test_what_the_ai_reads_and_changes_is_in_the_audit_log_as_the_ai(db_session, staffed_workspace):
    from sqlalchemy import select

    from packages.core.ai.tools.workspace_data_tools import _workspace_data_read as read_tool
    from packages.core.ai.tools.workspace_data_tools import _workspace_data_write as write_tool
    from packages.core.models.audit import AuditLog
    from packages.core.services.audit_service import list_audit_logs, log_action

    entity_id, ws = staffed_workspace
    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[COURSES])
    await db_session.commit()
    person, agent, chat = generate_ulid(), generate_ulid(), generate_ulid()
    acting = {"_user_id_from_context": person, "_agent_id_from_context": agent, "conversation_id": chat}

    await _tool(read_tool, entity_id, ws)  # listing the tables shows no rows: not recorded
    await _tool(write_tool, entity_id, ws, sql="INSERT INTO courses (title, seats) VALUES ($1, $2)",
                values=["Pottery", 12], **acting)
    await _tool(read_tool, entity_id, ws, sql="SELECT title FROM courses", **acting)
    await _tool(write_tool, entity_id, ws, sql="DROP TABLE courses", **acting)

    entries = (await db_session.execute(
        select(AuditLog).where(AuditLog.entity_id == entity_id).order_by(AuditLog.created_at, AuditLog.id)
    )).scalars().all()
    assert [(e.action, e.user_id, e.resource_id) for e in entries] == [
        ("workspace_database.rows_changed", person, ws),
        ("workspace_database.queried", person, ws),
        ("workspace_database.rows_change_refused", person, ws),
    ]
    first = entries[0].details
    assert first["by"] == "ai" and first["agent_id"] == agent and first["conversation_id"] == chat
    assert first["rows"] == 1 and "Pottery" not in str(first)  # the statement is kept, the values are not
    assert entries[2].details["error"] == "not_allowed"

    # The log tells what AI tools did apart from what people did.
    await log_action(db_session, entity_id, "workspace_database.queried", "workspace", ws, user_id=person)
    await db_session.commit()
    ai, _ = await list_audit_logs(db_session, entity_id, by="ai")
    people, _ = await list_audit_logs(db_session, entity_id, by="person")
    assert len(ai) == 3 and [e.details.get("by") for e in people] == [None]


async def test_an_unrelated_solution_runs_on_the_same_capability(db_session, staffed_workspace):
    """A price watch (collect and monitor) shares nothing with course sign-ups
    except the capability: its own tables, repeated collection that must not
    duplicate, a JSON payload, and a question answered across both tables."""
    from packages.core.ai.tools.workspace_data_tools import _workspace_data_read as read_tool
    from packages.core.ai.tools.workspace_data_tools import _workspace_data_write as write_tool

    entity_id, ws = staffed_workspace
    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    await wsdb.apply_migrations(db_session, workspace_id=ws, migrations=[
        Migration(
            1, "watched products",
            "CREATE TABLE products (sku text PRIMARY KEY, name text NOT NULL, alert_below numeric(10,2))",
            "DROP TABLE products",
        ),
        Migration(
            2, "price readings",
            "CREATE TABLE readings (sku text NOT NULL REFERENCES products(sku), seen_on date NOT NULL, "
            "price numeric(10,2) NOT NULL, source jsonb NOT NULL DEFAULT '{}', PRIMARY KEY (sku, seen_on))",
            "DROP TABLE readings",
        ),
    ])
    await db_session.commit()

    await _tool(write_tool, entity_id, ws, sql="INSERT INTO products VALUES ($1, $2, $3)", values=["KB-87", "Keyboard", "59.00"])
    collect = (
        "INSERT INTO readings (sku, seen_on, price, source) VALUES ($1, $2, $3, $4) "
        "ON CONFLICT (sku, seen_on) DO UPDATE SET price = EXCLUDED.price, source = EXCLUDED.source"
    )
    for day, price in (("2026-11-22", "64.90"), ("2026-11-23", "61.00"), ("2026-11-24", "57.50")):
        assert (await _tool(write_tool, entity_id, ws, sql=collect, values=["KB-87", day, price, {"shop": "a"}]))["ok"]
    # The same day collected twice replaces the reading instead of adding one.
    await _tool(write_tool, entity_id, ws, sql=collect, values=["KB-87", "2026-11-24", "56.00", {"shop": "b"}])

    alerts = await _tool(read_tool, entity_id, ws, sql=(
        "SELECT p.name, r.price, r.source->>'shop' FROM readings r JOIN products p USING (sku) "
        "WHERE r.seen_on = (SELECT max(seen_on) FROM readings WHERE sku = r.sku) AND r.price < p.alert_below"
    ))
    assert alerts["rows"] == [["Keyboard", "56.00", "b"]]
    assert (await _tool(read_tool, entity_id, ws, sql="SELECT count(*) FROM readings"))["rows"] == [[3]]
    # A reading for a product nobody watches is refused by the Workspace's own rules.
    orphan = await _tool(write_tool, entity_id, ws, sql=collect, values=["NOPE", "2026-11-24", "1.00", {}])
    assert orphan["error"]["code"] == "statement_failed"


async def test_only_a_workspace_with_a_database_lends_the_data_tools(db_session, staffed_workspace):
    from packages.core.services.workspace_runtime import _resolve_workspace_operation_tool_scope as scope

    entity_id, ws = staffed_workspace

    async def tools(**overrides):
        arguments = {"workspace_id": ws, "agent_id": None, "agent_subscription_id": None, "is_master": True, "task": None}
        return (await scope(db_session, **{**arguments, **overrides}))[0]

    assert await tools() == set()

    await wsdb.provision(db_session, workspace_id=ws, entity_id=entity_id)
    assert await tools() == {"workspace_data_read", "workspace_data_write"}
    assert await tools(allow_workspace_ledger_writes=False) == {"workspace_data_read"}
    assert await tools(inherit_workspace_ledger_tools=False) == set()  # public and external surfaces
    # An Agent that does not work in this Workspace gets nothing.
    assert await tools(is_master=False, agent_id=generate_ulid()) == set()


async def test_reading_needs_no_approval_and_writing_is_a_workspace_change():
    from packages.core.ai.runtime.approval_classifier import RuntimeToolEffect, classify_runtime_tool
    from packages.core.governance.action_effects import ACTION_EFFECTS

    assert classify_runtime_tool("workspace_data_read", {"sql": "SELECT 1"}).effect is RuntimeToolEffect.READ_ONLY
    write = classify_runtime_tool("workspace_data_write", {"sql": "DELETE FROM courses WHERE id = $1", "values": [1]})
    assert write.action.action_key == "workspace.data.update"
    assert ACTION_EFFECTS["workspace.data.update"] is ACTION_EFFECTS["workspace.knowledge.update"]


# ── Travelling in a Blueprint ──


async def test_a_blueprint_carries_the_structure_and_never_the_rows(db_session, isolated_test_redis):
    import json
    from pathlib import Path

    from packages.core.blueprints.exporter import ExportContext, export_workspace
    from packages.core.blueprints.installer import InstallMode, install_blueprint
    from packages.core.blueprints.payload import PayloadError, validate_payload
    from packages.core.services.builtin_skill_loader import seed_builtin_skills

    await seed_builtin_skills(db_session)
    source = sorted(Path("packages/core/blueprints/configs").rglob("*.json"))[0]
    payload = json.loads(source.read_text())
    structure = [{"version": m.version, "name": m.name, "up_sql": m.up_sql, "down_sql": m.down_sql} for m in (COURSES, SIGNUPS)]
    installed: list[str] = []

    async def install(recipe_extra):
        candidate = json.loads(json.dumps(payload))
        candidate["recipe"].update(recipe_extra)
        result = await install_blueprint(
            db_session, payload=candidate, entity_id=generate_ulid(), mode=InstallMode.LIVE, create_missing_agents=True,
        )
        await db_session.flush()
        installed.append(result.workspace_id)
        return result.workspace_id

    async def exported_structure(workspace_id):
        exported = await export_workspace(
            db_session, workspace_id, title="Courses",
            context=ExportContext(include_embedded_agents=True, include_embedded_skills=True),
        )
        return exported["recipe"].get("database_migrations")

    try:
        with_database = await install({"database_migrations": structure})
        assert [table["name"] for table in await wsdb.list_tables(db_session, workspace_id=with_database)] == ["courses", "signups"]
        await wsdb.write(db_session, workspace_id=with_database, sql="INSERT INTO courses (title, seats) VALUES ('Pottery', 12)")
        assert await exported_structure(with_database) == structure

        # A copy made from that export starts with the same tables and no rows.
        copy = await install({"database_migrations": await exported_structure(with_database)})
        assert (await wsdb.read(db_session, workspace_id=copy, sql="SELECT count(*) FROM courses"))["rows"] == [[0]]

        # A Workspace without a database exports exactly what it did before.
        plain = await install({})
        assert await wsdb.get_runtime(db_session, plain) is None
        assert await exported_structure(plain) is None

        broken = json.loads(json.dumps(payload))
        broken["recipe"]["database_migrations"] = [{**structure[0], "down_sql": ""}]
        with pytest.raises(PayloadError, match="undo"):
            validate_payload(broken)
    finally:
        for workspace_id in installed:
            await wsdb.drop(db_session, workspace_id=workspace_id)
        await db_session.commit()


async def test_a_blueprint_upgrade_changes_the_structure_and_its_undo_puts_it_back(db_session, isolated_test_redis, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from packages.core import database
    from packages.core.blueprints import reconfigure
    from packages.core.blueprints.upgrade import BlueprintUpgradePlanChangedError, BlueprintUpgradeRehearsalFailedError
    from tests.test_blueprint_reconfiguration import apply_reviewed, installed, preview

    # The upgrade rehearses in sessions of its own, which see what is committed, as in a request.
    monkeypatch.setattr(database, "async_session", async_sessionmaker(db_session.bind, expire_on_commit=False))

    def step(migration):
        return {"version": migration.version, "name": migration.name, "up_sql": migration.up_sql, "down_sql": migration.down_sql}

    workspace, source = await installed(db_session)
    ws = workspace.id
    try:
        # A version without structure changes plans exactly as before.
        assert all(item["key"] != "database_structure" for item in (await preview(db_session, workspace, source))["items"])

        # The first version with a database: the upgrade creates it.
        source["recipe"]["database_migrations"] = [step(COURSES)]
        reviewed = await preview(db_session, workspace, source)
        item = next(item for item in reviewed["items"] if item["key"] == "database_structure")
        assert (item["action"], item["current_content"], item["new_content"], item["changes"]) == ("update", None, 1, ["1. courses"])
        result = await apply_reviewed(db_session, workspace, source, reviewed)
        assert result["synchronization_status"] == "current"
        assert [table["name"] for table in await wsdb.list_tables(db_session, workspace_id=ws)] == ["courses"]
        await wsdb.write(db_session, workspace_id=ws, sql="INSERT INTO courses (title, seats) VALUES ('Pottery', 12)")
        await db_session.commit()
        assert all(item["action"] == "unchanged" for item in (await preview(db_session, workspace, source))["items"])

        # The next version adds a table; keeping yours leaves the structure alone and says so.
        source["recipe"]["database_migrations"].append(step(SIGNUPS))
        kept = await apply_reviewed(db_session, workspace, source, keep={"database_structure"})
        assert kept["synchronization_status"] == "customized" and "database_structure" in kept["kept_yours"]
        assert (await wsdb.get_runtime(db_session, ws)).schema_version == 1
        await db_session.commit()

        # Taking it applies the pending change and keeps the rows already there.
        taken = await apply_reviewed(db_session, workspace, source)
        assert {"kind": "database", "name": "Database structure", "key": "database_structure"} in taken["updated"]
        assert [table["name"] for table in await wsdb.list_tables(db_session, workspace_id=ws)] == ["courses", "signups"]
        assert (await wsdb.read(db_session, workspace_id=ws, sql="SELECT title FROM courses"))["rows"] == [["Pottery"]]
        assert (await preview(db_session, workspace, source))["restore_point"]["database"] == {"before": 1, "after": 2}

        # Undo puts the structure back to where that upgrade found it, and no further.
        undo = await reconfigure.revert(db_session, workspace=workspace, by_user_id=None, actor=None)
        assert {"kind": "database", "name": "Database structure", "key": "database_structure"} in undo["reverted"]
        assert [table["name"] for table in await wsdb.list_tables(db_session, workspace_id=ws)] == ["courses"]
        assert (await wsdb.read(db_session, workspace_id=ws, sql="SELECT title FROM courses"))["rows"] == [["Pottery"]]
        await db_session.commit()

        # A change that cannot run fails its rehearsal on a copy; nothing of the upgrade is written.
        source["recipe"]["database_migrations"][1] = {**step(SIGNUPS), "up_sql": "CREATE TABLE signups (id int REFERENCES nowhere(id))"}
        source["recipe"]["operating_model"]["context"] = "Context of the version that fails"
        with pytest.raises(BlueprintUpgradeRehearsalFailedError, match="structure changes") as failed:
            await apply_reviewed(db_session, workspace, source)
        assert [step["name"] for step in failed.value.rehearsal["steps"]] == ["copy", "structure changes"]
        assert failed.value.rehearsal["with_data"] is True
        await db_session.rollback()
        await db_session.refresh(workspace)
        assert workspace.operating_context == "Old context"
        assert (await wsdb.get_runtime(db_session, ws)).schema_version == 1
        assert (await wsdb.read(db_session, workspace_id=ws, sql="SELECT title FROM courses"))["rows"] == [["Pottery"]]

        # Structure changed by hand after an upgrade: undo refuses instead of guessing.
        source["recipe"]["database_migrations"][1] = step(SIGNUPS)
        await apply_reviewed(db_session, workspace, source)
        await wsdb.revert_to(db_session, workspace_id=ws, version=1)
        with pytest.raises(BlueprintUpgradePlanChangedError, match="database structure"):
            await reconfigure.revert(db_session, workspace=workspace, by_user_id=None, actor=None)
    finally:
        await db_session.rollback()
        if await wsdb.get_runtime(db_session, ws) is None:
            await wsdb.provision(db_session, workspace_id=ws, entity_id=generate_ulid())
        await wsdb.drop(db_session, workspace_id=ws)
        await db_session.commit()
