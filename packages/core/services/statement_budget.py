"""Run statements under a time limit without changing the session's own limit."""
from __future__ import annotations

from contextlib import asynccontextmanager

from sqlalchemy import text


@asynccontextmanager
async def statement_budget(db, timeout_ms: int):
    """Statements inside run in a savepoint with ``statement_timeout`` set to ``timeout_ms``.

    A savepoint that rolls back undoes the setting by itself. One that is
    released would keep it for the rest of the transaction, so success puts
    the earlier value back.
    """
    previous = (await db.execute(text("SHOW statement_timeout"))).scalar_one()
    async with db.begin_nested():
        await db.execute(text("SELECT set_config('statement_timeout', :value, true)"),
                         {"value": f"{max(int(timeout_ms), 1)}ms"})
        yield
        await db.execute(text("SELECT set_config('statement_timeout', :value, true)"), {"value": previous})
