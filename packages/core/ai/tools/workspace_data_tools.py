"""Tools for a Workspace's own database.

``workspace_data_read`` lists the tables or runs one read-only statement;
``workspace_data_write`` runs one statement that changes rows. Both act on the
database of the Workspace the run belongs to and on nothing else, through that
Workspace's own database roles: the read tool cannot change anything and the
write tool cannot change structure. Structure changes are deployed, not made
by a tool.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from packages.core.ai.runtime.tool_context import (
    runtime_tool_call_context_from_kwargs,
    runtime_tool_call_context_is_external_customer,
)

logger = logging.getLogger(__name__)

READ_TOOL = "workspace_data_read"
WRITE_TOOL = "workspace_data_write"
WORKSPACE_DATA_TOOLS = frozenset({READ_TOOL, WRITE_TOOL})

_VALUES = {
    "type": "array",
    "items": {},
    "description": "Values for the $1, $2 … placeholders, in order. Always pass values this way, never inside the statement text.",
}

READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": READ_TOOL,
        "description": (
            "Read this Workspace's own database. Call it with no `sql` to list the tables, their columns and row "
            "counts; do that first. With `sql`, runs one read-only PostgreSQL statement (SELECT) and returns up to "
            "`limit` rows. It cannot change anything. Use it for the Workspace's business records such as orders, "
            "bookings or sign-ups when the Workspace has its own database."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "One SELECT statement with $1, $2 … placeholders. Omit to list tables."},
                "values": _VALUES,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Most rows to return (default 100)."},
            },
        },
    },
}

WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": WRITE_TOOL,
        "description": (
            "Change rows in this Workspace's own database with one PostgreSQL statement: INSERT, UPDATE or DELETE, "
            "optionally with RETURNING. It cannot create, alter or drop tables. Always put a WHERE clause on UPDATE "
            "and DELETE, and read the rows first when you are not sure which ones it will touch."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "One INSERT, UPDATE or DELETE statement with $1, $2 … placeholders."},
                "values": _VALUES,
            },
            "required": ["sql"],
        },
    },
}


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error(code: str, message: str) -> str:
    return _json({"ok": False, "error": {"code": code, "message": message}})


def _values(kwargs: dict[str, Any]) -> list[Any] | None:
    # Named ``values``: the runtime reads a ``params`` object as nested tool arguments.
    values = kwargs.get("values")
    if values is None:
        return []
    return values if isinstance(values, list) else None


async def _run(entity_id: str, kwargs: dict[str, Any], *, write: bool) -> str:
    from sqlalchemy import select

    from packages.core.database import async_session
    from packages.core.models.workspace import Workspace
    from packages.core.services import workspace_database as wsdb

    context = runtime_tool_call_context_from_kwargs(kwargs)
    if not entity_id or not context.workspace_id:
        return _error("missing_workspace_context", "This tool works only inside a Workspace.")
    if runtime_tool_call_context_is_external_customer(kwargs):
        return _error("not_available_here", "A Workspace's database is not reachable from a conversation with an outside customer.")
    params = _values(kwargs)
    if params is None:
        return _error("bad_values", "`values` must be a list.")
    sql = str(kwargs.get("sql") or "").strip()
    if write and not sql:
        return _error("empty_statement", "Give one INSERT, UPDATE or DELETE statement in `sql`.")

    try:
        async with async_session() as db:
            owned = (await db.execute(
                select(Workspace.id).where(
                    Workspace.id == context.workspace_id,
                    Workspace.entity_id == entity_id,
                    Workspace.deleted_at.is_(None),
                )
            )).scalar_one_or_none()
            if owned is None:
                return _error("missing_workspace_context", "This tool works only inside a Workspace.")
            if not sql:
                result = {"tables": await wsdb.list_tables(db, workspace_id=context.workspace_id)}
                return _json({"ok": True, **result})
            try:
                if write:
                    result = await wsdb.write(db, workspace_id=context.workspace_id, sql=sql, params=params)
                else:
                    result = await wsdb.read(
                        db, workspace_id=context.workspace_id, sql=sql, params=params,
                        limit=int(kwargs.get("limit") or 100),
                    )
            except wsdb.WorkspaceDatabaseError as exc:
                if write:
                    # A refused change is recorded too: someone may want to know the AI tried.
                    await _audit(db, entity_id, context, "rows_change_refused", sql=sql, error=exc.code)
                raise
            if write:
                await _audit(db, entity_id, context, "rows_changed", sql=sql, rows=result.get("row_count"))
            else:
                await _audit(db, entity_id, context, "queried", sql=sql, rows=len(result.get("rows") or []))
    except wsdb.WorkspaceDatabaseError as exc:
        return _error(exc.code, exc.message)
    except (TypeError, ValueError):
        return _error("bad_values", "`limit` must be a whole number.")
    return _json({"ok": True, **result})


async def _audit(db: Any, entity_id: str, context: Any, action: str, **details: Any) -> None:
    """Record what the AI read or changed, like the same access by a person (``workspace_database.*``).

    The statement is kept, the values are not (they can be personal data). The
    change has already happened when this runs, so a failure to record it is
    logged rather than turned into a tool error the model would retry.
    """
    from packages.core.services.audit_service import log_ai_action

    if "sql" in details:
        details["sql"] = str(details["sql"])[:2000]
    try:
        await log_ai_action(
            db, entity_id, f"workspace_database.{action}", "workspace", context.workspace_id,
            context=context, details=details,
        )
        await db.commit()
    except Exception:  # noqa: BLE001 - see docstring
        logger.warning("workspace data audit entry was not written", exc_info=True)
        await db.rollback()


async def _workspace_data_read(entity_id: str = "", **kwargs: Any) -> str:
    return await _run(entity_id, kwargs, write=False)


async def _workspace_data_write(entity_id: str = "", **kwargs: Any) -> str:
    return await _run(entity_id, kwargs, write=True)


def get_tools() -> list[tuple[dict[str, Any], Any]]:
    return [(READ_SCHEMA, _workspace_data_read), (WRITE_SCHEMA, _workspace_data_write)]


__all__ = ["get_tools", "READ_TOOL", "WRITE_TOOL", "WORKSPACE_DATA_TOOLS"]
