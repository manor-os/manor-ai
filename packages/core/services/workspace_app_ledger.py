"""Rows of an installed Workspace Ledger, as an App page's ``ledger_records`` source.

The source is validated when the page is saved (``workspace_app_view``): which
Ledger, a ``query_ledger`` filter, and only fields a Ledger lets a page read.
This reader runs that one bounded query and returns just those fields, each
row named by its ``key_field`` value. Ids and bookkeeping never leave it.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any, Mapping

logger = logging.getLogger(__name__)

LEDGER_READ_TIMEOUT_SECONDS = 10.0
# One read, newest first; an App list shows the most recent rows.
LEDGER_ROW_LIMIT = 500
# An item id travels back as a card action's input and a context id (the data route caps both at 128).
MAX_LEDGER_ITEM_ID = 128
# A Workspace's clients see what is shared with them, never its Ledgers.
_LEDGER_HIDDEN_ROLES = frozenset({"client"})


def ledger_cursor(key: str) -> str:
    """A short, stable page cursor for one row: the data route caps ``cursor`` at 128 characters."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _value_at(row: Mapping[str, Any], path: list[str]) -> Any:
    current: Any = row
    for part in path:
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _scalar_text(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value).strip()


def ledger_rows(rows: list[Mapping[str, Any]], source: dict[str, Any]) -> list[dict[str, Any]]:
    """The App rows of query results: one per distinct key, only the source's declared fields."""
    stages = set(source.get("stages") or ())
    stage_field = source.get("stage_field")
    label_fields = source.get("label_fields") or []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        key = _scalar_text(_value_at(row, source["key_field"]))
        if not key or len(key) > MAX_LEDGER_ITEM_ID or key in seen:
            continue
        stage = _scalar_text(_value_at(row, stage_field)) if stage_field else ""
        if stages and stage not in stages:
            continue
        seen.add(key)
        fields = {".".join(path): _value_at(row, path) for path in source["fields"]}
        label = " · ".join(text for text in (_scalar_text(fields.get(".".join(path))) for path in label_fields) if text)
        recorded = row.get("recorded_at")
        result.append({"id": key, "_cursor": ledger_cursor(key), "label": label or key,
                       "stage": stage or None, "updated_at": recorded if isinstance(recorded, str) else None,
                       "fields": fields})
    return result


async def ledger_source_rows(
    workspace: Any, user: Any, source: dict[str, Any], *, after_id: str | None, limit: int,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    """One page of a ``ledger_records`` source, after the row whose cursor is ``after_id``.

    A Ledger that is configured but has no records yet lists nothing; one that
    cannot be read within ``timeout`` seconds is ``source_unavailable``.
    """
    from packages.core.services.ledger_query_service import (
        query_installed_workspace_ledger,
        queryable_ledger_contract_id,
        workspace_queryable_ledger_configs,
    )
    from packages.core.services.workspace_app_data import AppDataError

    if str(getattr(user, "role", "") or "").strip().lower() in _LEDGER_HIDDEN_ROLES:
        raise AppDataError("ledger_not_visible", "This list is not shared with clients.")
    contract_id = queryable_ledger_contract_id(source.get("ledger"))
    config = workspace_queryable_ledger_configs(getattr(workspace, "settings", None)).get(contract_id or "")
    if config is None:
        return []
    timeout = LEDGER_READ_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        result = await asyncio.wait_for(
            query_installed_workspace_ledger(
                config, entity_id=workspace.entity_id, workspace_id=workspace.id,
                filters=source.get("filter") or {}, limit=LEDGER_ROW_LIMIT,
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        raise AppDataError("source_unavailable", "The Workspace Ledger took too long to read; try again shortly.") from None
    except Exception as exc:
        if getattr(exc, "code", "") == "ledger_not_installed":  # nothing recorded yet
            return []
        logger.warning("App ledger source %s is unavailable", contract_id, exc_info=True)
        raise AppDataError("source_unavailable", "The Workspace Ledger could not be read.") from exc
    rows = ledger_rows(list(result.get("rows") or []), source)
    start = 0
    if after_id:
        start = next((index + 1 for index, row in enumerate(rows) if row["_cursor"] == after_id), -1)
        if start < 0:
            raise AppDataError("invalid_cursor", "The component cursor is invalid.")
    return rows[start:start + limit]
