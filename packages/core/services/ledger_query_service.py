"""Application adapters for the generic ledger query envelope.

The query engine is contract-neutral.  These small adapters only load and
validate records owned by installed Content, Finance, Recruiting, and Relationship contracts;
Blueprints choose the directory and contract, while the shared engine handles
filtering, grouping, pagination, and aggregates.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from packages.core.services.content_ledger import (
    CONTENT_LEDGER_CONTRACT_ID,
    DEFAULT_CONTENT_LEDGER_DIRECTORY,
    read_content_ledger,
)
from packages.core.services.finance_ledger import (
    DEFAULT_FINANCE_LEDGER_DIRECTORY,
    FINANCE_LEDGER_CONTRACT_ID,
    effective_finance_entries,
    read_finance_ledger,
)
from packages.core.services.relationship_ledger import (
    DEFAULT_RELATIONSHIP_LEDGER_DIRECTORY,
    RELATIONSHIP_LEDGER_CONTRACT_ID,
    read_relationship_ledger,
)
from packages.core.services.recruiting_ledger import (
    DEFAULT_RECRUITING_LEDGER_DIRECTORY,
    RECRUITING_LEDGER_CONTRACT_ID,
    read_recruiting_ledger,
)
from packages.core.services.ledger_query import LedgerQueryError, query_ledger_rows


QUERYABLE_LEDGER_CONTRACTS = frozenset({
    CONTENT_LEDGER_CONTRACT_ID,
    FINANCE_LEDGER_CONTRACT_ID,
    RECRUITING_LEDGER_CONTRACT_ID,
    RELATIONSHIP_LEDGER_CONTRACT_ID,
})
_LEDGER_ALIASES = {
    "content_ledger": CONTENT_LEDGER_CONTRACT_ID,
    "finance_ledger": FINANCE_LEDGER_CONTRACT_ID,
    "recruiting_ledger": RECRUITING_LEDGER_CONTRACT_ID,
    "hr_ledger": RECRUITING_LEDGER_CONTRACT_ID,
    "people_ledger": RECRUITING_LEDGER_CONTRACT_ID,
    "relationship_ledger": RELATIONSHIP_LEDGER_CONTRACT_ID,
}
_DEFAULT_DIRECTORIES = {
    CONTENT_LEDGER_CONTRACT_ID: DEFAULT_CONTENT_LEDGER_DIRECTORY,
    FINANCE_LEDGER_CONTRACT_ID: DEFAULT_FINANCE_LEDGER_DIRECTORY,
    RECRUITING_LEDGER_CONTRACT_ID: DEFAULT_RECRUITING_LEDGER_DIRECTORY,
    RELATIONSHIP_LEDGER_CONTRACT_ID: DEFAULT_RELATIONSHIP_LEDGER_DIRECTORY,
}
_LEDGER_RUNTIME_TOOLS = {
    CONTENT_LEDGER_CONTRACT_ID: ("read_content_ledger", "record_content_ledger"),
    FINANCE_LEDGER_CONTRACT_ID: ("read_finance_ledger", "record_finance_ledger"),
    RECRUITING_LEDGER_CONTRACT_ID: ("read_recruiting_ledger", "record_recruiting_ledger"),
    RELATIONSHIP_LEDGER_CONTRACT_ID: ("read_relationship_ledger", "record_relationship_ledger"),
}


# What an App page may show of a Ledger row (a ``ledger_records`` source): the
# row's own business fields and anything under ``payload``. Row and Workspace
# ids, provenance and identity bookkeeping never reach a page; the same names
# are refused anywhere in a ``payload`` path too.
LEDGER_APP_FORBIDDEN_FIELDS = frozenset({
    "entity_id", "workspace_id", "source_task_id", "source_workflow_run_id",
    "identity_fingerprint", "event_id", "entry_id", "idempotency_key",
    "identity_aliases", "identity_conflicts", "evidence_refs",
    # Same bookkeeping under the other contracts' names.
    "record_fingerprint", "reservation_id", "run_key", "contact_keys",
    "reverses_entry_id", "supersedes_entry_id",
})
LEDGER_APP_READABLE_FIELDS: dict[str, frozenset[str]] = {
    CONTENT_LEDGER_CONTRACT_ID: frozenset({
        "identity_key", "content_kind", "file_type", "status", "event", "recorded_at",
    }),
    FINANCE_LEDGER_CONTRACT_ID: frozenset({
        "entry_type", "status", "direction", "occurred_at", "recorded_at", "amount_minor", "currency",
        "tax_minor", "fee_minor", "account_ref", "counterparty_ref", "invoice_ref", "payment_ref",
        "source_system", "source_record_id", "memo",
    }),
    RECRUITING_LEDGER_CONTRACT_ID: frozenset({
        "record_key", "subject_type", "display_name", "role_title", "department", "location",
        "manager_ref", "stage", "status", "event", "channel", "occurred_at", "recorded_at",
    }),
    RELATIONSHIP_LEDGER_CONTRACT_ID: frozenset({
        "identity_key", "subject_type", "display_name", "relationship_type", "status", "stage",
        "event", "channel", "occurred_at", "recorded_at",
    }),
}


def ledger_app_field_error(contract_id: str, path: Iterable[str]) -> str | None:
    """Why an App page may not read ``path`` of a Ledger row, or ``None`` when it may."""

    parts = [str(part) for part in path]
    readable = LEDGER_APP_READABLE_FIELDS.get(contract_id, frozenset())
    forbidden = [part for part in parts if part in LEDGER_APP_FORBIDDEN_FIELDS]
    if forbidden:
        return f"{'.'.join(parts)} is Ledger bookkeeping ({forbidden[0]}), which an App page never shows"
    if parts[:1] == ["payload"] and len(parts) > 1:
        return None
    if len(parts) == 1 and parts[0] in readable:
        return None
    return (f"{'.'.join(parts)} is not a field an App page reads from this Ledger: use "
            f"{', '.join(sorted(readable))} or a payload.<name> path")


def _query_rows_with_channel_alias(
    rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    projected = []
    for source in rows:
        row = dict(source)
        payload = row.get("payload")
        channel = payload.get("channel") if isinstance(payload, Mapping) else None
        if isinstance(channel, str) and channel.strip():
            row["channel"] = channel.strip()
        projected.append(row)
    return projected


def workspace_queryable_ledger_configs(settings: object) -> dict[str, dict[str, Any]]:
    """Return installed, queryable ledger contracts from Workspace settings.

    Unknown application contracts are intentionally omitted until their
    validated query adapter is registered here. This prevents the runtime from
    advertising a query tool that can only return ``unsupported_contract``.
    """

    configs: dict[str, dict[str, Any]] = {}

    def visit(value: object, hinted_contract: str | None = None) -> None:
        if isinstance(value, str):
            contract_id = _LEDGER_ALIASES.get(value.strip().casefold(), value.strip())
            if contract_id in QUERYABLE_LEDGER_CONTRACTS:
                configs.setdefault(
                    contract_id,
                    {"contract_id": contract_id, "directory": _DEFAULT_DIRECTORIES[contract_id]},
                )
            return
        if isinstance(value, list):
            for item in value:
                visit(item, hinted_contract=hinted_contract)
            return
        if not isinstance(value, dict):
            return

        raw_contract = str(value.get("contract_id") or "").strip()
        contract_id = raw_contract or hinted_contract
        contract_id = _LEDGER_ALIASES.get(contract_id.casefold(), contract_id) if contract_id else ""
        if contract_id in QUERYABLE_LEDGER_CONTRACTS:
            directory = str(
                value.get("directory")
                or value.get("storage_directory")
                or _DEFAULT_DIRECTORIES[contract_id]
            ).strip()
            config = {
                "contract_id": contract_id,
                "directory": directory or _DEFAULT_DIRECTORIES[contract_id],
                "legacy_directories": tuple(
                    str(item).strip()
                    for item in (value.get("legacy_directories") or [])
                    if str(item).strip()
                ),
                "legacy_identity_fields": tuple(
                    str(item).strip()
                    for item in (value.get("legacy_identity_fields") or [])
                    if str(item).strip()
                ),
            }
            configs[contract_id] = config

        for key, child in value.items():
            key_text = str(key or "").strip().casefold()
            child_hint = _LEDGER_ALIASES.get(key_text) if key_text in _LEDGER_ALIASES else None
            if key_text in {"ledger_contracts", "ledger_configs"} or child_hint:
                visit(child, hinted_contract=child_hint)

    def scan_settings(value: object) -> None:
        if isinstance(value, list):
            for child in value:
                scan_settings(child)
            return
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            key_text = str(key or "").strip().casefold()
            child_hint = _LEDGER_ALIASES.get(key_text)
            if key_text in {"ledger_contracts", "ledger_configs"} or child_hint:
                visit(child, hinted_contract=child_hint)
            elif isinstance(child, (dict, list)):
                scan_settings(child)

    # The canonical list is authoritative, including an explicit empty list.
    # Legacy aliases are only a fallback for Workspaces not yet migrated.
    if isinstance(settings, dict) and "ledger_contracts" in settings:
        visit(settings.get("ledger_contracts"))
        return configs
    scan_settings(settings)
    return configs


def workspace_ledger_runtime_tools(
    settings: object,
    *,
    include_write: bool = False,
) -> set[str]:
    """Return contract tools implied by installed Workspace Ledger settings."""

    names: set[str] = set()
    for contract_id in workspace_queryable_ledger_configs(settings):
        read_name, write_name = _LEDGER_RUNTIME_TOOLS[contract_id]
        names.add(read_name)
        if include_write:
            names.add(write_name)
    return names


def workspace_ledger_read_tool(settings: object, contract: object) -> str | None:
    """Return the read tool of one Ledger contract installed in the Workspace."""

    text = str(contract or "").strip()
    contract_id = _LEDGER_ALIASES.get(text.casefold(), text)
    if contract_id not in workspace_queryable_ledger_configs(settings):
        return None
    return _LEDGER_RUNTIME_TOOLS[contract_id][0]


async def query_content_ledger(
    *,
    entity_id: str,
    workspace_id: str,
    directory: str = DEFAULT_CONTENT_LEDGER_DIRECTORY,
    legacy_directories: tuple[str, ...] = (),
    legacy_identity_fields: tuple[str, ...] = (),
    filters: Mapping[str, Any] | None = None,
    date_field: str | None = None,
    date_from: Any = None,
    date_to: Any = None,
    group_by: Iterable[str] = (),
    metrics: Iterable[str] = (),
    date_granularity: str | None = None,
    timezone_name: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
    view: str = "current",
) -> dict[str, Any]:
    """Query a current content projection or the complete lifecycle history."""

    snapshot = await read_content_ledger(
        entity_id=entity_id,
        workspace_id=workspace_id,
        directory=directory,
        legacy_directories=legacy_directories,
        legacy_identity_fields=legacy_identity_fields,
        # Query aggregates must not be limited to the recent read window.
        recent_limit=0,
        create_location=False,
    )
    if view not in {"current", "events"}:
        raise LedgerQueryError("invalid_query", "view must be current or events")
    source_rows = snapshot["rows"] if view == "current" else snapshot["recent_entries"]
    rows = []
    for source in source_rows:
        row = dict(source)
        # Content records use ``status`` as the lifecycle event vocabulary.
        # Expose the generic alias so callers can use the same filter across
        # content and finance contracts without embedding Stickman semantics.
        row.setdefault("event", row.get("status"))
        rows.append(row)
    return query_ledger_rows(
        rows,
        contract_id=CONTENT_LEDGER_CONTRACT_ID,
        revision_rows=snapshot["recent_entries"],
        filters=filters,
        date_field=date_field,
        date_from=date_from,
        date_to=date_to,
        group_by=group_by,
        metrics=metrics,
        date_granularity=date_granularity,
        timezone_name=timezone_name,
        limit=limit,
        cursor=cursor,
    )


async def query_finance_ledger(
    *,
    entity_id: str,
    workspace_id: str,
    directory: str = DEFAULT_FINANCE_LEDGER_DIRECTORY,
    filters: Mapping[str, Any] | None = None,
    date_field: str | None = None,
    date_from: Any = None,
    date_to: Any = None,
    group_by: Iterable[str] = (),
    metrics: Iterable[str] = (),
    date_granularity: str | None = None,
    timezone_name: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Query effective finance totals or explicit lifecycle events."""

    snapshot = await read_finance_ledger(
        entity_id=entity_id,
        workspace_id=workspace_id,
        directory=directory,
        # Query aggregates must not be limited to the recent read window.
        recent_limit=0,
        create_location=False,
    )
    clean_filters = dict(filters or {})
    clean_group_by = tuple(group_by)
    clean_metrics = tuple(metrics)
    monetary_metrics = {
        "sum_amount_minor",
        "sum_tax_minor",
        "sum_fee_minor",
        "sum_inflow_minor",
        "sum_outflow_minor",
    }
    lifecycle_amount_query = bool(
        monetary_metrics.intersection(clean_metrics)
        and ("status" in clean_filters or "status" in clean_group_by)
    )
    uses_effective_projection = bool(
        monetary_metrics.intersection(clean_metrics)
        and not lifecycle_amount_query
    )
    source_rows = (
        effective_finance_entries(snapshot["entries"])
        if uses_effective_projection
        else snapshot["entries"]
    )
    result = query_ledger_rows(
        source_rows,
        contract_id=FINANCE_LEDGER_CONTRACT_ID,
        revision_rows=snapshot["entries"],
        filters=clean_filters,
        date_field=date_field,
        date_from=date_from,
        date_to=date_to,
        group_by=clean_group_by,
        metrics=clean_metrics,
        date_granularity=date_granularity,
        currency_field="currency",
        timezone_name=timezone_name,
        limit=limit,
        cursor=cursor,
    )
    result["projection_kind"] = (
        "current" if uses_effective_projection else "events"
    )
    return result


async def query_relationship_ledger(
    *,
    entity_id: str,
    workspace_id: str,
    directory: str = DEFAULT_RELATIONSHIP_LEDGER_DIRECTORY,
    filters: Mapping[str, Any] | None = None,
    date_field: str | None = None,
    date_from: Any = None,
    date_to: Any = None,
    group_by: Iterable[str] = (),
    metrics: Iterable[str] = (),
    date_granularity: str | None = None,
    timezone_name: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
    view: str = "current",
) -> dict[str, Any]:
    """Query the current relationship projection or immutable interaction events."""

    snapshot = await read_relationship_ledger(
        entity_id=entity_id,
        workspace_id=workspace_id,
        directory=directory,
        recent_limit=0,
        create_location=False,
    )
    if view not in {"current", "events"}:
        raise LedgerQueryError("invalid_query", "view must be current or events")
    source_rows = _query_rows_with_channel_alias(
        snapshot["rows"] if view == "current" else snapshot["entries"]
    )
    return query_ledger_rows(
        source_rows,
        contract_id=RELATIONSHIP_LEDGER_CONTRACT_ID,
        revision_rows=snapshot["entries"],
        filters=filters,
        date_field=date_field,
        date_from=date_from,
        date_to=date_to,
        group_by=group_by,
        metrics=metrics,
        date_granularity=date_granularity,
        timezone_name=timezone_name,
        limit=limit,
        cursor=cursor,
    )


async def query_recruiting_ledger(
    *,
    entity_id: str,
    workspace_id: str,
    directory: str = DEFAULT_RECRUITING_LEDGER_DIRECTORY,
    filters: Mapping[str, Any] | None = None,
    date_field: str | None = None,
    date_from: Any = None,
    date_to: Any = None,
    group_by: Iterable[str] = (),
    metrics: Iterable[str] = (),
    date_granularity: str | None = None,
    timezone_name: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
    view: str = "current",
) -> dict[str, Any]:
    """Query the current people projection or immutable lifecycle events."""

    snapshot = await read_recruiting_ledger(
        entity_id=entity_id,
        workspace_id=workspace_id,
        directory=directory,
        recent_limit=0,
        create_location=False,
    )
    if view not in {"current", "events"}:
        raise LedgerQueryError("invalid_query", "view must be current or events")
    source_rows = _query_rows_with_channel_alias(
        snapshot["rows"] if view == "current" else snapshot["entries"]
    )
    return query_ledger_rows(
        source_rows,
        contract_id=RECRUITING_LEDGER_CONTRACT_ID,
        revision_rows=snapshot["entries"],
        filters=filters,
        date_field=date_field,
        date_from=date_from,
        date_to=date_to,
        group_by=group_by,
        metrics=metrics,
        date_granularity=date_granularity,
        timezone_name=timezone_name,
        limit=limit,
        cursor=cursor,
    )


def queryable_ledger_contract_id(value: object) -> str | None:
    """Canonical id of a queryable contract named by id or alias, else ``None``."""

    text = str(value or "").strip()
    contract_id = _LEDGER_ALIASES.get(text.casefold(), text)
    return contract_id if contract_id in QUERYABLE_LEDGER_CONTRACTS else None


async def query_installed_workspace_ledger(
    config: Mapping[str, Any],
    *,
    entity_id: str,
    workspace_id: str,
    filters: Mapping[str, Any] | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Query the current rows of one installed contract at its configured location.

    ``config`` is an entry of ``workspace_queryable_ledger_configs``; callers
    never choose the directory themselves.
    """

    contract_id = str(config.get("contract_id") or "")
    common = {
        "entity_id": entity_id,
        "workspace_id": workspace_id,
        "directory": str(config.get("directory") or _DEFAULT_DIRECTORIES.get(contract_id, "")),
        "filters": filters,
        "limit": limit,
    }
    if contract_id == CONTENT_LEDGER_CONTRACT_ID:
        return await query_content_ledger(
            **common,
            legacy_directories=tuple(config.get("legacy_directories") or ()),
            legacy_identity_fields=tuple(config.get("legacy_identity_fields") or ()),
        )
    if contract_id == FINANCE_LEDGER_CONTRACT_ID:
        return await query_finance_ledger(**common)
    if contract_id == RECRUITING_LEDGER_CONTRACT_ID:
        return await query_recruiting_ledger(**common)
    if contract_id == RELATIONSHIP_LEDGER_CONTRACT_ID:
        return await query_relationship_ledger(**common)
    raise LedgerQueryError("unsupported_contract", f"{contract_id or 'Ledger'} is not queryable")


__all__ = [
    "LEDGER_APP_FORBIDDEN_FIELDS",
    "LEDGER_APP_READABLE_FIELDS",
    "LedgerQueryError",
    "QUERYABLE_LEDGER_CONTRACTS",
    "ledger_app_field_error",
    "query_content_ledger",
    "query_finance_ledger",
    "query_installed_workspace_ledger",
    "query_recruiting_ledger",
    "query_relationship_ledger",
    "queryable_ledger_contract_id",
    "workspace_queryable_ledger_configs",
    "workspace_ledger_read_tool",
    "workspace_ledger_runtime_tools",
]
