"""Tools for a Workspace's own service.

A service declares what each of its endpoints does (``read``, ``write`` or
``external``). There is one tool per effect, and each tool calls only the
endpoints declared with its effect, checked here against the declaration on
record. So what a call may do, and whether it asks for approval, follows from
the tool's name alone; a model cannot reach a ``write`` endpoint through the
read tool.

* ``workspace_service_read``: list the endpoints, or call a ``read`` one.
* ``workspace_service_write``: call one that changes this Workspace's own data.
* ``workspace_service_external``: call one that acts outside Manor.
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

READ_TOOL = "workspace_service_read"
WRITE_TOOL = "workspace_service_write"
EXTERNAL_TOOL = "workspace_service_external"
TOOL_EFFECTS = {READ_TOOL: "read", WRITE_TOOL: "write", EXTERNAL_TOOL: "external"}
WORKSPACE_SERVICE_TOOLS = frozenset(TOOL_EFFECTS)

_CALL_PROPERTIES = {
    "endpoint": {"type": "string", "description": "The endpoint's name, as listed by workspace_service_read."},
    "path_values": {
        "type": "object",
        "description": "A value for each {placeholder} in the endpoint's path, e.g. {\"title\": \"Pottery\"}.",
    },
    "query": {"type": "object", "description": "Query-string values, when the endpoint reads any."},
    "body": {"description": "The JSON body to send (POST, PUT, PATCH)."},
}


def _schema(name: str, description: str, *, endpoint_required: bool) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": _CALL_PROPERTIES,
                **({"required": ["endpoint"]} if endpoint_required else {}),
            },
        },
    }


READ_SCHEMA = _schema(
    READ_TOOL,
    "Use this Workspace's own service (its business software). Call with no `endpoint` first: it lists every "
    "endpoint with what it does and whether it reads, changes data or acts outside. With `endpoint`, calls one "
    "that only reads. Changing endpoints go through workspace_service_write or workspace_service_external.",
    endpoint_required=False,
)
WRITE_SCHEMA = _schema(
    WRITE_TOOL,
    "Call an endpoint of this Workspace's own service that changes this Workspace's own data (declared "
    "`write`), such as signing someone up or updating an order. Repeating the same tool call does not repeat "
    "the change. List the endpoints with workspace_service_read first.",
    endpoint_required=True,
)
EXTERNAL_SCHEMA = _schema(
    EXTERNAL_TOOL,
    "Call an endpoint of this Workspace's own service that acts outside Manor (declared `external`), such as "
    "sending, charging or posting. List the endpoints with workspace_service_read first.",
    endpoint_required=True,
)


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _error(code: str, message: str) -> str:
    return _json({"ok": False, "error": {"code": code, "message": message}})


def _object(kwargs: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = kwargs.get(key)
    if value is None:
        return {}
    return value if isinstance(value, dict) else None


async def _run(tool: str, entity_id: str, kwargs: dict[str, Any]) -> str:
    from sqlalchemy import select

    from packages.core.database import async_session
    from packages.core.models.workspace import Workspace
    from packages.core.services import workspace_service_runner as runner

    effect = TOOL_EFFECTS[tool]
    context = runtime_tool_call_context_from_kwargs(kwargs)
    workspace_id = context.workspace_id
    if not entity_id or not workspace_id:
        return _error("missing_workspace_context", "This tool works only inside a Workspace.")
    if runtime_tool_call_context_is_external_customer(kwargs):
        return _error("not_available_here", "A Workspace's service is not reachable from a conversation with an outside customer.")
    path_values, query = _object(kwargs, "path_values"), _object(kwargs, "query")
    if path_values is None or query is None:
        return _error("bad_arguments", "`path_values` and `query` must be objects.")

    async with async_session() as db:
        owned = (await db.execute(select(Workspace.id).where(
            Workspace.id == workspace_id, Workspace.entity_id == entity_id, Workspace.deleted_at.is_(None),
        ))).scalar_one_or_none()
        if owned is None:
            return _error("missing_workspace_context", "This tool works only inside a Workspace.")
        spec = await runner.current_spec(db, workspace_id)
    if spec is None:
        return _error("no_service", "This Workspace does not have its own service.")

    name = str(kwargs.get("endpoint") or "").strip()
    if not name:
        if tool != READ_TOOL:
            return _error("bad_arguments", "Name the `endpoint` to call.")
        return _json({"ok": True, "endpoints": [
            {**endpoint.as_dict(), "call_with": next(t for t, e in TOOL_EFFECTS.items() if e == endpoint.effect)}
            for endpoint in spec.endpoints
        ]})
    endpoint = spec.endpoint(name)
    if endpoint is None:
        return _error("no_such_endpoint", f"This Workspace's service has no endpoint {name!r}.")
    if endpoint.effect != effect:
        right = next(t for t, e in TOOL_EFFECTS.items() if e == endpoint.effect)
        return _error("wrong_tool", f"{name} is declared {endpoint.effect!r}; call it with {right}.")

    try:
        result = await runner.call(
            async_session, workspace_id=workspace_id, endpoint_name=name, params=path_values, query=query,
            body=kwargs.get("body"),
            # A repeated tool call (a retry after a lost answer) must not do the thing twice.
            idempotency_key=(f"tool-call:{context.runtime_tool_call_id}" if effect != "read" and context.runtime_tool_call_id else None),
            run_id=context.task_id or context.conversation_id,
        )
    except runner.WorkspaceServiceError as exc:
        await _audit(async_session, entity_id, context, endpoint=name, effect=effect, error=exc.code)
        return _error(exc.code, exc.message)
    await _audit(async_session, entity_id, context, endpoint=name, effect=effect, status=result.status,
                 version=result.version)
    return _json({"ok": 200 <= result.status < 300, "status": result.status, "body": result.body,
                  "service_version": result.version})


async def _audit(session_factory: Any, entity_id: str, context: Any, **details: Any) -> None:
    """Record an endpoint call by the AI, like the same call by a person (``workspace_database.service_called``).

    The call has already happened when this runs, so a failure to record it is
    logged rather than turned into a tool error the model would retry.
    """
    from packages.core.services.audit_service import log_ai_action

    try:
        async with session_factory() as db:
            await log_ai_action(
                db, entity_id, "workspace_database.service_called", "workspace", context.workspace_id,
                context=context, details=details,
            )
            await db.commit()
    except Exception:  # noqa: BLE001 - see docstring
        logger.warning("workspace service audit entry was not written", exc_info=True)


async def _workspace_service_read(entity_id: str = "", **kwargs: Any) -> str:
    return await _run(READ_TOOL, entity_id, kwargs)


async def _workspace_service_write(entity_id: str = "", **kwargs: Any) -> str:
    return await _run(WRITE_TOOL, entity_id, kwargs)


async def _workspace_service_external(entity_id: str = "", **kwargs: Any) -> str:
    return await _run(EXTERNAL_TOOL, entity_id, kwargs)


def get_tools() -> list[tuple[dict[str, Any], Any]]:
    return [
        (READ_SCHEMA, _workspace_service_read),
        (WRITE_SCHEMA, _workspace_service_write),
        (EXTERNAL_SCHEMA, _workspace_service_external),
    ]


__all__ = ["get_tools", "READ_TOOL", "WRITE_TOOL", "EXTERNAL_TOOL", "WORKSPACE_SERVICE_TOOLS", "TOOL_EFFECTS"]
