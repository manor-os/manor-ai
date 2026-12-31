"""The test harness creates its database on the local dev PostgreSQL.

`./scripts/dev.sh infra` starts the Compose PostgreSQL, which only creates the
`manor` database. `make test` / `./scripts/dev.sh test` point at `manor_test` on
that server, so before this fix every database test on a first local run
errored with `database "manor_test" does not exist`.
"""

from __future__ import annotations

import uuid

import asyncpg
import pytest
from sqlalchemy.engine import make_url

import conftest as test_config

pytestmark = pytest.mark.oss_smoke


async def _database_exists(admin_params: dict, name: str) -> bool:
    conn = await asyncpg.connect(database="postgres", **admin_params)
    try:
        return bool(await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name))
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_missing_test_database_is_created_on_first_run() -> None:
    base = make_url(test_config.TEST_DATABASE_URL)
    scratch = f"{base.database}_{uuid.uuid4().hex[:8]}"
    scratch_url = base.set(database=scratch).render_as_string(hide_password=False)
    params = {"user": base.username, "password": base.password, "host": base.host, "port": base.port}

    assert not await _database_exists(params, scratch)
    try:
        await test_config._ensure_test_database_exists(scratch_url)
        assert await _database_exists(params, scratch)
        # A second call is a no-op on an existing database.
        await test_config._ensure_test_database_exists(scratch_url)
    finally:
        conn = await asyncpg.connect(database="postgres", **params)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{scratch}"')
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_non_test_database_is_never_created() -> None:
    base = make_url(test_config.TEST_DATABASE_URL)
    name = f"manor_scratch_{uuid.uuid4().hex[:8]}"
    url = base.set(database=name).render_as_string(hide_password=False)
    params = {"user": base.username, "password": base.password, "host": base.host, "port": base.port}

    await test_config._ensure_test_database_exists(url)

    assert not await _database_exists(params, name)
