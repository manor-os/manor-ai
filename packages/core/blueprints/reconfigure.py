"""Reviewed, transactional in-place Blueprint upgrades (protocol 3).

Portable definitions are reconciled against a durable source/installed baseline.
Workspace identity and runtime records are never replaced or restored wholesale.
The caller owns commit; a savepoint also makes failures atomic for direct callers.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any

from sqlalchemy import delete, or_, select, update

from packages.core.blueprints.freshness import (
    BLUEPRINT_ID_KEY, BLUEPRINT_SETTINGS_KEY, BLUEPRINT_VERSION_KEY,
    CONTENT_FINGERPRINT_KEY, LAST_PARTIAL_UPGRADE_FINGERPRINT_KEY,
    LAST_PARTIAL_UPGRADE_VERSION_KEY, MATERIALIZED_UPGRADE_UNSUPPORTED_FINGERPRINT_KEY,
    SECTION_FINGERPRINTS_KEY, UPGRADE_UNSUPPORTED_FINGERPRINT_KEY,
    blueprint_content_fingerprint, blueprint_section_fingerprints,
    blueprint_upgrade_unsupported_fingerprint,
)
from packages.core.blueprints.upgrade import (
    BlueprintUpgradeIncompleteError, BlueprintUpgradePlanChangedError, LIVE_SETUP_STATE_KEYS, legacy_restore_point,
)
from packages.core.blueprints.registry import PACKAGE_RECORD_KEY, sync_installed_package
from packages.core.blueprints.upgrade_activity import active_runs, open_runs
from packages.core.change_origin import current_change_origin, runs_as_blueprint_upgrade, use_change_origin
from packages.core.models.blueprint_registry import WorkspaceBlueprintUpgrade
from packages.core.models.blueprint_upgrade import WorkspaceBlueprintUpgradeState

PROTOCOL_VERSION = 3
RUNTIME_KEY = "runtime_requirements"
DATABASE_KEY = "database_structure"
SERVICE_KEY = "service_code"
SERVER_KEY = "server_image"
RECORD_KEYS = (
    BLUEPRINT_ID_KEY, BLUEPRINT_VERSION_KEY, CONTENT_FINGERPRINT_KEY,
    SECTION_FINGERPRINTS_KEY, UPGRADE_UNSUPPORTED_FINGERPRINT_KEY,
    MATERIALIZED_UPGRADE_UNSUPPORTED_FINGERPRINT_KEY,
    LAST_PARTIAL_UPGRADE_FINGERPRINT_KEY, LAST_PARTIAL_UPGRADE_VERSION_KEY,
    "variable_declarations", "channel_requirements", "session_requirements",
    "synchronization_status", "upgrade_runtime_contract", "upgrade_protocol_version",
    "restore_point", PACKAGE_RECORD_KEY, *LIVE_SETUP_STATE_KEYS,
)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
    ).encode()).hexdigest()


def used_variable_payload(payload: dict) -> dict:
    """Remove declarations that cannot affect installation, including dead forms.

    Materialized personalization is itself a supported consumer. Other variables
    need an actual {{key}} occurrence outside the declaration list.
    """
    result = deepcopy(payload)
    contract = result.setdefault("contract", {})
    declarations = contract.pop("variables", [])
    used = set(re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", json.dumps(result)))
    contract["variables"] = [
        item for item in declarations
        if item.get("materialize") or item.get("key") in used
    ]
    return result


def runtime_contract(payload: dict) -> dict:
    return {
        "contract": {key: deepcopy(value) for key, value in (payload.get("contract") or {}).items()
                     if key != "variables"},
        "post_install_checks": deepcopy((payload.get("policy") or {}).get("post_install_checks", [])),
        "expected_baseline": deepcopy((payload.get("policy") or {}).get("expected_baseline")),
    }


async def _state(db, workspace, *, lock=False):
    statement = select(WorkspaceBlueprintUpgradeState).where(
        WorkspaceBlueprintUpgradeState.workspace_id == workspace.id,
        WorkspaceBlueprintUpgradeState.entity_id == workspace.entity_id,
    ).execution_options(populate_existing=True)
    if lock:
        statement = statement.with_for_update()
    return (await db.execute(statement)).scalar_one_or_none()


async def installed_runtime_contract(db, *, workspace) -> dict | None:
    """Return the current applied runtime contract without consulting source."""
    record = (workspace.settings or {}).get(BLUEPRINT_SETTINGS_KEY) or {}
    current = record.get("upgrade_runtime_contract")
    if isinstance(current, dict):
        return deepcopy(current)
    state = await _state(db, workspace)
    baseline = (state.baseline or {}).get("runtime") if state else None
    installed = (baseline or {}).get("installed")
    return deepcopy(installed) if isinstance(installed, dict) else None


async def capture_install_baseline(db, *, workspace, payload):
    from packages.core.blueprints.component_upgrade import capture_components
    from packages.core.blueprints.configuration_upgrade import capture_configuration

    await db.flush()
    baseline = {
        "components": await capture_components(db, workspace=workspace, payload=payload),
        "configuration": await capture_configuration(db, workspace=workspace, payload=payload),
        "runtime": {"source": runtime_contract(payload), "installed": runtime_contract(payload)},
    }
    state = await _state(db, workspace, lock=True)
    if state is None:
        db.add(WorkspaceBlueprintUpgradeState(
            workspace_id=workspace.id, entity_id=workspace.entity_id, baseline=baseline,
        ))
    else:
        state.baseline = baseline
        state.restore_point = None
        state.revision += 1
    await db.flush()


def _runtime_item(workspace, payload, baseline):
    record = (workspace.settings or {}).get(BLUEPRINT_SETTINGS_KEY) or {}
    previous = (baseline or {}).get("runtime")
    current = deepcopy(record.get("upgrade_runtime_contract"))
    if current is None:
        current = deepcopy(previous.get("installed")) if previous else {
            "channels": record.get("channel_requirements", []),
            "sessions": record.get("session_requirements", []),
            "live_setup_requirements": record.get("live_setup_requirements", []),
        }
    desired = runtime_contract(payload)
    action = "unchanged" if current == desired or (previous and previous.get("source") == desired) else (
        "update" if previous and current == previous.get("installed") else "keep_yours"
    )
    return {
        "key": RUNTIME_KEY, "kind": "runtime_requirements", "slug": RUNTIME_KEY,
        "name": "Runtime requirements, channels and sessions", "action": action,
        "current_content": current, "new_content": desired,
        "baseline_content": previous.get("source") if previous else None,
        "baseline_known": bool(previous), "changes": ["runtime setup contract"],
    }


async def _database_item(db, workspace, payload):
    """The structure changes this version would run on the Workspace's own database.

    None when the version carries none, so every other Blueprint plans exactly
    as before. The Workspace's side is what its database has applied.
    """
    from packages.core.blueprints.payload import database_migrations_from_recipe
    from packages.core.services import workspace_database

    migrations = database_migrations_from_recipe(payload.get("recipe") or {})
    if not migrations:
        return None
    runtime = await workspace_database.get_runtime(db, workspace.id)
    applied = runtime.schema_version if runtime else None
    pending = [migration for migration in migrations if migration.version > (applied or 0)]
    return {
        "key": DATABASE_KEY, "kind": "database", "slug": DATABASE_KEY,
        "name": "Database structure", "action": "update" if pending else "unchanged",
        "current_content": applied, "new_content": len(migrations),
        "baseline_content": applied, "baseline_known": True,
        "changes": [f"{migration.version}. {migration.name}" for migration in pending],
    }


async def _service_item(db, workspace, payload):
    """The Workspace's own service this version carries, against the release in use; None without one."""
    from packages.core.blueprints.payload import service_from_recipe
    from packages.core.services import workspace_service_runner

    desired = service_from_recipe(payload.get("recipe") or {})
    if desired is None:
        return None
    current = await workspace_service_runner.current_spec(db, workspace.id)
    same = current is not None and (
        workspace_service_runner.spec_fingerprint(current) == workspace_service_runner.spec_fingerprint(desired)
    )
    return {
        "key": SERVICE_KEY, "kind": "service", "slug": SERVICE_KEY,
        "name": "Service code", "action": "unchanged" if same else "update",
        "current_content": workspace_service_runner.spec_fingerprint(current) if current else None,
        "new_content": workspace_service_runner.spec_fingerprint(desired),
        "baseline_content": None, "baseline_known": True,
        "changes": [] if same else workspace_service_runner.describe_change(current, desired),
    }


async def _server_item(db, workspace, payload):
    """The independent server this version carries, against the one in use; None without one.

    Applying it records the server ready to release (its secrets never travel,
    so a release here is a person's or an agent's step, rehearsed then).
    """
    from packages.core.blueprints.payload import server_from_recipe
    from packages.core.services import workspace_server_runner as server

    desired = server_from_recipe(payload.get("recipe") or {})
    if desired is None or desired["mode"] == "author_hosted":
        # Run by its author: the author's releases reach every install at once, nothing to upgrade here.
        return None
    current = await server.current_recipe(db, workspace.id)
    wanted = server.recipe_fingerprint(desired)
    same = server.recipe_fingerprint(current) == wanted or (
        await server.pending_blueprint_build(db, workspace.id, wanted) is not None)
    return {
        "key": SERVER_KEY, "kind": "server", "slug": SERVER_KEY,
        "name": "Server", "action": "unchanged" if same else "update",
        "current_content": server.recipe_fingerprint(current), "new_content": wanted,
        "baseline_content": None, "baseline_known": True,
        "changes": [] if same else server.describe_recipe_change(current, desired),
    }


async def _apply_database(db, workspace, payload, by_user_id):
    from packages.core.blueprints.payload import database_migrations_from_recipe
    from packages.core.services import workspace_database

    try:
        await workspace_database.provision(db, workspace_id=workspace.id, entity_id=workspace.entity_id)
        await workspace_database.apply_migrations(
            db, workspace_id=workspace.id, user_id=by_user_id,
            migrations=database_migrations_from_recipe(payload.get("recipe") or {}),
        )
    except workspace_database.WorkspaceDatabaseError as exc:
        raise BlueprintUpgradeIncompleteError(f"The database structure could not be updated: {exc.message}") from exc


async def _rehearse_runtime_change(db, workspace, payload, *, structure: bool, service: bool, by_user_id):
    """Run the version's structure changes and/or service on a copy of the Workspace's data first.

    The same rehearsal a release or a structure change from a coding tool goes
    through; nothing of the upgrade is written unless it passes. A Workspace
    without its own database yet has no data to break, so it has none.
    The rehearsal works in sessions of its own and touches only its copy.
    """
    if not (structure or service):
        return
    from packages.core import database
    from packages.core.blueprints.payload import database_migrations_from_recipe, service_from_recipe
    from packages.core.blueprints.upgrade import BlueprintUpgradeRehearsalFailedError
    from packages.core.services import workspace_database
    from packages.core.services.workspace_runtime_rehearsal import rehearse

    runtime = await workspace_database.get_runtime(db, workspace.id)
    if runtime is None or runtime.status != "ready":
        return
    recipe = payload.get("recipe") or {}
    report = await rehearse(
        database.async_session, workspace_id=workspace.id, cause="blueprint_upgrade",
        migrations=database_migrations_from_recipe(recipe) if structure else None,
        spec=service_from_recipe(recipe) if service else None, requested_by=by_user_id,
    )
    if not report.passed:
        raise BlueprintUpgradeRehearsalFailedError(
            f"The update was not applied. {report.summary()}",
            {"id": report.id, "with_data": report.with_data, "steps": report.steps},
        )


async def plan(db, *, workspace, payload, source_payload=None, current_version=None,
               source_blueprint_id=None, channel_config_ids=None, actor=None, source_managed_trial=False):
    from packages.core.blueprints.component_upgrade import plan_components
    from packages.core.blueprints.configuration_upgrade import plan_configuration

    state = await _state(db, workspace)
    baseline = state.baseline if state else None
    record = (workspace.settings or {}).get(BLUEPRINT_SETTINGS_KEY) or {}
    component_plan = await plan_components(db, workspace=workspace, payload=payload,
                                           baseline=(baseline or {}).get("components"), actor=actor)
    configuration_plan = await plan_configuration(db, workspace=workspace, payload=payload,
                                                  baseline=(baseline or {}).get("configuration"), actor=actor)
    if source_managed_trial:
        for item in configuration_plan["items"]:
            if (item["key"] == "workspace_configuration:operating_model/app_view"
                    and item["action"] == "unchanged" and item["current_content"] != item["new_content"]):
                item["action"] = "update"
    items = [*component_plan["items"], *configuration_plan["items"],
             _runtime_item(workspace, payload, baseline)]
    database_item = await _database_item(db, workspace, payload)
    if database_item:
        items.append(database_item)
    service_item = await _service_item(db, workspace, payload)
    if service_item:
        items.append(service_item)
    server_item = await _server_item(db, workspace, payload)
    if server_item:
        items.append(server_item)
    upstream = blueprint_content_fingerprint(source_payload or payload)
    material = {
        "workspace_id": workspace.id, "revision": state.revision if state else None,
        "items": items, "upstream": upstream, "version": current_version,
        "channels": channel_config_ids or {}, "record": _metadata(workspace),
        "usage_guide": (payload.get("manifest") or {}).get("usage_guide"),
        "routing": await _routing_state(db, workspace=workspace),
    }
    point = state.restore_point if state else None
    blocking, waiting = await open_runs(db, workspace=workspace)
    # A run waiting for a person continues on its own snapshot, unless this update removes its Workflow:
    # then answering it would find no Workflow, so the update waits for it.
    removed = {current["id"] for key, current in component_plan.get("current", {}).items()
               if current.get("kind") == "workflow" and current.get("id") and any(
                   item["key"] == key and item["new_content"] is None for item in component_plan["items"])}
    blocking += [run for run in waiting if run.get("workflow_id") in removed]
    waiting = [run for run in waiting if run.get("workflow_id") not in removed]
    return {
        "upgrade_protocol_version": PROTOCOL_VERSION,
        "blueprint_fingerprint": upstream, "plan_fingerprint": fingerprint(material),
        "blueprint_name": (source_payload or payload).get("manifest", {}).get("title"),
        "installed_version": record.get(BLUEPRINT_VERSION_KEY), "current_version": current_version,
        "synchronization_status": record.get("synchronization_status"),
        "blueprint_id": source_blueprint_id or record.get(BLUEPRINT_ID_KEY),
        "items": items, "active_runs": blocking, "waiting_runs": waiting,
        "baseline_known": bool(baseline), "can_revert": bool(point),
        "restore_point": {**{key: point.get(key) for key in ("from_version", "to_version")},
                          "applied_at": point.get("applied_at") or point.get("upgraded_at"),
                          "blueprint_version": point.get("to_version"),
                          # Undoing would also undo these structure changes, and lose the rows in what they made.
                          **({"database": point["database"]} if point.get("database") else {}),
                          **({"service": point["service"]} if point.get("service") else {}),
                          **({"server": point["server"]} if point.get("server") else {})}
        if point else None,
        "unsupported_changes": [],
        "_components": component_plan, "_configuration": configuration_plan,
    }


def public_plan(value):
    return {key: item for key, item in value.items() if not key.startswith("_")}


def _metadata(workspace, *, include_usage_guide=True):
    settings = workspace.settings or {}
    record = settings.get(BLUEPRINT_SETTINGS_KEY) or {}
    result = {
        "record": {key: deepcopy(record[key]) for key in RECORD_KEYS if key in record},
        "settings": {key: deepcopy(settings[key]) for key in ("blueprint_personalization",)
                     if key in settings},
    }
    if include_usage_guide:
        result["usage_guide"] = {key: deepcopy(record[key]) for key in ("usage_guide",) if key in record}
    return result


def _restore_metadata(workspace, before):
    settings = deepcopy(workspace.settings or {})
    record = settings.setdefault(BLUEPRINT_SETTINGS_KEY, {})
    for key in RECORD_KEYS:
        record.pop(key, None)
    record.update(deepcopy(before["record"]))
    if "usage_guide" in before:
        record.pop("usage_guide", None)
        record.update(deepcopy(before["usage_guide"]))
    settings.pop("blueprint_personalization", None)
    settings.update(deepcopy(before["settings"]))
    workspace.settings = settings


def _choices(items, resolutions):
    result = {}
    known = {item["key"]: item for item in items}
    for resolution in resolutions:
        key, choice = resolution.get("key"), resolution.get("resolution")
        if key not in known or key in result or choice not in ("keep_yours", "use_blueprint"):
            raise BlueprintUpgradePlanChangedError("Invalid or duplicate configuration choice. Refresh the preview.")
        result[key] = choice
    # Kept local edits to components the author did not change default to
    # keep_yours; every other difference needs an explicit choice.
    if any(item["action"] not in {"unchanged", "customized"} and item["key"] not in result for item in items):
        raise BlueprintUpgradePlanChangedError("Review every configuration difference before applying.")
    return result


async def _lock(db, workspace, *, waiting_blocks: bool = False):
    from packages.core.services.reusable_resource_locks import lock_reusable_resource_lifecycle
    from packages.core.services.workspace_access import lock_workspace_access_boundary

    await lock_reusable_resource_lifecycle(db, entity_id=workspace.entity_id)
    row = await lock_workspace_access_boundary(db, workspace_id=workspace.id, entity_id=workspace.entity_id)
    if row is None or row.deleted_at is not None:
        raise BlueprintUpgradePlanChangedError("Workspace is no longer available.")
    blocking, waiting = await open_runs(db, workspace=row)
    # Undo may retire Workflows the update added, so it still waits for every open run.
    if blocking or (waiting_blocks and waiting):
        raise BlueprintUpgradePlanChangedError("Workspace has active executions. Wait for them to finish and refresh the preview.")
    return row


def workspace_settings_fields(workspace) -> dict:
    """The Workspace's purpose and basic settings, as its ``workspace_settings``
    change-log key reads them."""
    from packages.core.blueprints.configuration_upgrade import _PROTECTED_SETTINGS

    return deepcopy({
        "kind": workspace.kind, "status": workspace.status,
        "operating_context": workspace.operating_context, "primary_work": workspace.primary_work,
        **{f"settings.{key}": value for key, value in (workspace.settings or {}).items()
           if key not in _PROTECTED_SETTINGS and key != BLUEPRINT_SETTINGS_KEY},
    })


async def _workspace_settings_snapshot(db, workspace):
    """What an update may change on the Workspace itself, for its change row."""
    from packages.core.governance.policy import policy_from_dict, policy_to_dict
    from packages.core.models.governance import GovernancePolicy

    policy = (await db.execute(select(GovernancePolicy.policy).where(
        GovernancePolicy.workspace_id == workspace.id, GovernancePolicy.entity_id == workspace.entity_id,
    ))).scalar_one_or_none()
    return deepcopy({
        "operation_revision": int(workspace.operation_revision or 0),
        "operating_model": workspace.operating_model or {},
        "governance_policy": policy_to_dict(policy_from_dict(policy)) if policy is not None else None,
        "heartbeat_policy": {"enabled": bool(workspace.heartbeat_enabled),
                             "cadence": workspace.heartbeat_cadence or "daily"},
        "workspace_settings": workspace_settings_fields(workspace),
    })


async def _record_workspace_settings(db, *, workspace, before, summary=None):
    """One ``workspace_operation`` row for what moved on the Workspace itself."""
    from packages.core.change_log import changed_only, operation_sides, record_operation_change, update_sides

    after = await _workspace_settings_snapshot(db, workspace)
    old, new = operation_sides(before["operating_model"], after["operating_model"])
    # The stored policy is the source; the operating model only mirrors it.
    old["governance_policy"], new["governance_policy"] = before["governance_policy"], after["governance_policy"]
    old["heartbeat_policy"], new["heartbeat_policy"] = before["heartbeat_policy"], after["heartbeat_policy"]
    old["workspace_settings"], new["workspace_settings"] = changed_only(
        before["workspace_settings"], after["workspace_settings"])
    if not any(update_sides("workspace_operation", old, new)):
        return
    if int(workspace.operation_revision or 0) == before["operation_revision"]:
        # Policy alone is a Workspace change too: older drafts must rebase.
        workspace.operation_revision = before["operation_revision"] + 1
    await record_operation_change(db, workspace, before=old, after=new, summary=summary)


async def _record_release(db, *, workspace, state, **change):
    """One ``blueprint_release`` row for the Workspace, above every logged one;
    the upgrade state's revision follows it."""
    from sqlalchemy import func

    from packages.core.change_log import record_change
    from packages.core.models.automation_revision import AutomationRevision

    logged = int((await db.execute(select(func.coalesce(func.max(AutomationRevision.revision), 0)).where(
        AutomationRevision.target_kind == "blueprint_release", AutomationRevision.target_id == workspace.id,
    ))).scalar_one())
    if logged >= int(state.revision or 0):
        state.revision = logged + 1
    return await record_change(
        db, target_kind="blueprint_release", target_id=workspace.id, workspace_id=workspace.id,
        entity_id=workspace.entity_id, revision=int(state.revision), operation="update", **change,
    )


def _goes_back(before: dict, after: dict) -> bool:
    """An apply that moved the install to an older release of the same Blueprint."""
    from packages.core.blueprints.registry import installed_release_version, version_sort_key

    if not before.get(BLUEPRINT_ID_KEY) or before.get(BLUEPRINT_ID_KEY) != after.get(BLUEPRINT_ID_KEY):
        return False
    old, new = installed_release_version(before), installed_release_version(after)
    return bool(old and new and version_sort_key(new) < version_sort_key(old))


@runs_as_blueprint_upgrade(new_upgrade=True)
async def apply(db, *, workspace, payload, source_payload, by_user_id, actor,
                current_version, source_blueprint_id, expected_blueprint_fingerprint,
                expected_plan_fingerprint, configuration_resolutions,
                personalization=None, channel_config_ids=None, resolved_channel_config_ids=None,
                source_managed_trial=False):
    """Apply a reviewed plan. Its change rows share this upgrade's id."""
    from packages.core.blueprints.component_upgrade import apply_components
    from packages.core.blueprints.configuration_upgrade import (
        apply_configuration, effective_configuration_policy, validate_configuration,
    )
    from packages.core.blueprints.installer import (
        _assert_runtime_compatible, _bind_blueprint_channel_configs,
        sync_workspace_live_setup_requirements,
    )
    from packages.core.blueprints.payload import validate_payload

    validate_payload(payload)
    _assert_runtime_compatible(payload)
    async with db.begin_nested():
        workspace = await _lock(db, workspace)
        intended = await plan(
            db, workspace=workspace, payload=payload, source_payload=source_payload,
            current_version=current_version, source_blueprint_id=source_blueprint_id,
            channel_config_ids=channel_config_ids, actor=actor, source_managed_trial=source_managed_trial,
        )
        if (intended["blueprint_fingerprint"] != expected_blueprint_fingerprint
                or intended["plan_fingerprint"] != expected_plan_fingerprint):
            raise BlueprintUpgradePlanChangedError("Workspace or Blueprint changed. Refresh and review the new preview.")
        if intended["active_runs"]:
            raise BlueprintUpgradePlanChangedError("Workspace has active executions. Wait for them to finish and refresh the preview.")
        choices = _choices(intended["items"], configuration_resolutions)
        await _rehearse_runtime_change(
            db, workspace, payload, by_user_id=by_user_id,
            structure=any(item["key"] == DATABASE_KEY and item["action"] == "update"
                          and choices.get(DATABASE_KEY) == "use_blueprint" for item in intended["items"]),
            service=any(item["key"] == SERVICE_KEY and item["action"] == "update"
                        and choices.get(SERVICE_KEY) == "use_blueprint" for item in intended["items"]),
        )
        component_keys = {item["key"] for item in intended["_components"]["items"]}
        configuration_keys = {item["key"] for item in intended["_configuration"]["items"]}
        component_choices = {key: value for key, value in choices.items() if key in component_keys}
        configuration_choices = {key: value for key, value in choices.items() if key in configuration_keys}
        # Check the reviewed configuration before any write: the component step
        # below retires a removed agent's subscriptions, which this plan also covers.
        await validate_configuration(
            db, workspace=workspace, plan=intended["_configuration"], choices=configuration_choices,
        )
        state = await _state(db, workspace, lock=True)
        baseline_before = deepcopy(state.baseline) if state else None
        metadata_before = _metadata(workspace)
        from packages.core.blueprints.release_fence import release_since

        release_since_before = release_since((workspace.settings or {}).get(BLUEPRINT_SETTINGS_KEY) or {}, state)
        workspace_before = await _workspace_settings_snapshot(db, workspace)
        policy = await effective_configuration_policy(
            db, workspace=workspace, payload=payload, plan=intended["_configuration"], choices=configuration_choices,
        )
        components = await apply_components(
            db, workspace=workspace, payload=payload, plan=intended["_components"], choices=component_choices,
            by_user_id=by_user_id, actor=actor, effective_policy=policy,
        )
        configuration = await apply_configuration(
            db, workspace=workspace, payload=payload, plan=intended["_configuration"], choices=configuration_choices,
            by_user_id=by_user_id, actor=actor, validated=True,
            reference_remaps={kind + "s": {
                previous["id"]: components["component_ids"][key]
                for key, previous in intended["_components"].get("current", {}).items()
                if previous.get("kind") == kind and previous.get("id")
                and components["component_ids"].get(key)
                and previous["id"] != components["component_ids"][key]
            } for kind in ("agent", "skill", "workflow")},
        )
        runtime = next(item for item in intended["items"] if item["key"] == RUNTIME_KEY)
        use_runtime = runtime["current_content"] == runtime["new_content"] or (
            runtime["action"] != "unchanged" and choices.get(RUNTIME_KEY) == "use_blueprint"
        )
        channels = await _remap_channel_agents(
            db, workspace=workspace, replacements=components.get("agent_replacements", {}),
        )
        if use_runtime:
            changes = await _bind_blueprint_channel_configs(
                db, workspace=workspace,
                channel_requirements=list((payload.get("contract") or {}).get("channels") or []),
                selected_channel_config_ids=resolved_channel_config_ids or channel_config_ids or {},
                user_id=by_user_id,
            )
            # A route can be retargeted by isolation and explicit setup in the
            # same transaction. Keep the original before and final after only.
            combined = {entry["id"]: entry for entry in channels}
            for entry in changes:
                if entry["id"] in combined:
                    combined[entry["id"]]["after"] = entry["after"]
                else:
                    combined[entry["id"]] = entry
            channels = list(combined.values())
            await sync_workspace_live_setup_requirements(db, workspace=workspace, payload=payload)
        kept = list(components["kept"]) + list(configuration["kept"])
        database = next((item for item in intended["items"] if item["key"] == DATABASE_KEY), None)
        use_database = bool(database and database["action"] == "update" and choices.get(DATABASE_KEY) == "use_blueprint")
        if database and database["action"] == "update" and not use_database:
            kept.append(DATABASE_KEY)
        service = next((item for item in intended["items"] if item["key"] == SERVICE_KEY), None)
        use_service = bool(service and service["action"] == "update" and choices.get(SERVICE_KEY) == "use_blueprint")
        if service and service["action"] == "update" and not use_service:
            kept.append(SERVICE_KEY)
        service_versions, service_updated = None, []
        if use_service:
            from packages.core.blueprints.payload import service_from_recipe
            from packages.core.services import workspace_database, workspace_service_runner

            # Recorded in this transaction and started at the next call, so a
            # failure anywhere below takes it back with everything else.
            try:
                await workspace_database.provision(db, workspace_id=workspace.id, entity_id=workspace.entity_id)
                service_versions = await workspace_service_runner.record_release(
                    db, workspace_id=workspace.id, entity_id=workspace.entity_id,
                    spec=service_from_recipe(payload.get("recipe") or {}), user_id=by_user_id,
                    note=f"Blueprint update to {current_version}" if current_version else "Blueprint update",
                )
            except (workspace_database.WorkspaceDatabaseError, workspace_service_runner.WorkspaceServiceError) as exc:
                raise BlueprintUpgradeIncompleteError(f"The service could not be updated: {exc.message}") from exc
            service_updated.append({"kind": service["kind"], "name": service["name"], "key": SERVICE_KEY})
        server_item = next((item for item in intended["items"] if item["key"] == SERVER_KEY), None)
        use_server = bool(server_item and server_item["action"] == "update" and choices.get(SERVER_KEY) == "use_blueprint")
        if server_item and server_item["action"] == "update" and not use_server:
            kept.append(SERVER_KEY)
        server_build_id = None
        if use_server:
            from packages.core.blueprints.payload import server_from_recipe
            from packages.core.services import workspace_database, workspace_server_runner

            try:
                await workspace_database.provision(db, workspace_id=workspace.id, entity_id=workspace.entity_id)
                server_build_id = (await workspace_server_runner.record_from_blueprint(
                    db, entity_id=workspace.entity_id, workspace_id=workspace.id, name=workspace.name or "App",
                    recipe=server_from_recipe(payload.get("recipe") or {}), user_id=by_user_id, open_entry=False,
                    note=f"Blueprint update to {current_version}" if current_version else "Blueprint update",
                )).id
            except (workspace_database.WorkspaceDatabaseError, workspace_server_runner.ServerError) as exc:
                raise BlueprintUpgradeIncompleteError(f"The server could not be updated: {exc.message}") from exc
            service_updated.append({"kind": "server", "name": server_item["name"], "key": SERVER_KEY})
        runtime_updated = []
        if runtime["current_content"] != runtime["new_content"]:
            if use_runtime:
                runtime_updated.append({"kind": runtime["kind"], "name": runtime["name"], "key": RUNTIME_KEY})
            else:
                kept.append(RUNTIME_KEY)
        # The component/configuration writers verify the persisted projections.
        # Acknowledged customizations are represented explicitly, not as a claim
        # that every local byte matches upstream.
        customized = bool(kept) or any(
            item["action"] == "unchanged" and item.get("current_content") != item.get("new_content")
            for item in intended["items"]
        )
        settings = deepcopy(workspace.settings or {})
        record = settings.setdefault(BLUEPRINT_SETTINGS_KEY, {})
        record.update({
            BLUEPRINT_ID_KEY: source_blueprint_id or record.get(BLUEPRINT_ID_KEY),
            BLUEPRINT_VERSION_KEY: current_version or record.get(BLUEPRINT_VERSION_KEY),
            CONTENT_FINGERPRINT_KEY: intended["blueprint_fingerprint"],
            SECTION_FINGERPRINTS_KEY: blueprint_section_fingerprints(source_payload),
            UPGRADE_UNSUPPORTED_FINGERPRINT_KEY: blueprint_upgrade_unsupported_fingerprint(source_payload),
            MATERIALIZED_UPGRADE_UNSUPPORTED_FINGERPRINT_KEY: blueprint_upgrade_unsupported_fingerprint(payload),
            "variable_declarations": deepcopy((source_payload.get("contract") or {}).get("variables", [])),
            "synchronization_status": "customized" if customized else "current",
            "upgrade_protocol_version": PROTOCOL_VERSION,
            "usage_guide": (payload.get("manifest") or {}).get("usage_guide"),
        })
        for key in (LAST_PARTIAL_UPGRADE_FINGERPRINT_KEY, LAST_PARTIAL_UPGRADE_VERSION_KEY, "restore_point"):
            record.pop(key, None)
        await sync_installed_package(db, record)
        if use_runtime:
            record["upgrade_runtime_contract"] = runtime_contract(payload)
            record["channel_requirements"] = deepcopy((payload.get("contract") or {}).get("channels", []))
            record["session_requirements"] = deepcopy((payload.get("contract") or {}).get("sessions", []))
        if personalization is not None:
            settings["blueprint_personalization"] = deepcopy(personalization)
        workspace.settings = settings
        await db.flush()
        baseline = {
            "components": components["baseline"], "configuration": configuration["baseline"],
            "runtime": {"source": runtime["new_content"], "installed":
                        runtime["new_content"] if use_runtime else runtime["current_content"]},
        }
        if state is None:
            state = WorkspaceBlueprintUpgradeState(workspace_id=workspace.id, entity_id=workspace.entity_id,
                                                    baseline=baseline, revision=1)
            db.add(state)
        else:
            state.baseline = baseline
            state.revision += 1
        applied_at = datetime.now(timezone.utc)
        restore = {
            "protocol_version": PROTOCOL_VERSION, "applied_at": applied_at.isoformat(),
            "from_version": intended["installed_version"], "to_version": current_version,
            # When the release this update replaces was put in place: an undo
            # puts that release back, and drift counts changes from then.
            "release_since": release_since_before,
            "components": components["restore"], "configuration": configuration["restore"],
            "channels": channels,
            "metadata_before": metadata_before, "metadata_after": _metadata(workspace),
        }
        if use_database:
            restore["database"] = {"before": database["current_content"], "after": database["new_content"]}
        if service_versions:
            restore["service"] = {"before": service_versions[0], "after": service_versions[1]}
        if server_build_id:
            restore["server"] = {"build_id": server_build_id}
        # The history row is the durable receipt; the state keeps the one
        # undo-able restore point, which names it.
        history = WorkspaceBlueprintUpgrade(
            id=current_change_origin().context["upgrade_id"],
            workspace_id=workspace.id, entity_id=workspace.entity_id,
            package_ref=record.get(BLUEPRINT_ID_KEY),
            from_version=intended["installed_version"], to_version=current_version,
            from_integrity=(metadata_before["record"].get(PACKAGE_RECORD_KEY) or {}).get("integrity"),
            to_integrity=(record.get(PACKAGE_RECORD_KEY) or {}).get("integrity"),
            choices=choices, restore=restore, baseline_before=baseline_before,
            applied_by=by_user_id, applied_at=applied_at,
        )
        db.add(history)
        state.restore_point = {**restore, "baseline_before": baseline_before, "upgrade_id": history.id}
        await db.flush()
        from packages.core.blueprints.release_fence import write_release_fence

        await _record_workspace_settings(db, workspace=workspace, before=workspace_before)
        await _record_release(
            db, workspace=workspace, state=state,
            before={"version": intended["installed_version"],
                    "content_fingerprint": metadata_before["record"].get(CONTENT_FINGERPRINT_KEY)},
            after={"version": current_version, "content_fingerprint": intended["blueprint_fingerprint"]},
            summary=f"Updated the Workspace to version {current_version} of its Blueprint",
        )
        await write_release_fence(db, workspace)
        from packages.core.services.delivery_auto_sync import (
            capture_source_upgrade, pause_on_revert, record_target_upgrade,
        )

        await record_target_upgrade(db, workspace, history.id, not customized)
        # Going back changes only this Workspace (R11): a client who follows it
        # never gets a release older than the one they have, and the provider
        # this Workspace follows does not move it forward again with its next update.
        went_back = _goes_back(metadata_before["record"], record)
        deliveries_queued, deliveries_held = await capture_source_upgrade(
            db, workspace, history.id, downgrade=went_back,
        )
        notices: list[str] = []
        if deliveries_held:
            notices.append(
                "Only this Workspace went back to the older version; the clients who follow it did not "
                "change. To take a client back as well, publish an update to that client's delivery."
                if went_back else
                "Clients who follow this Workspace already have a newer version, so they keep it. To give a "
                "client this version, publish an update to that client's delivery.")
        if went_back and await pause_on_revert(db, workspace):
            notices.append("Automatic updates from your provider are paused, so their next update does "
                           "not undo going back. Turn them on again when you are ready.")
        if use_database:
            # Last, after everything that can refuse: the Workspace's database
            # commits on its own connection and would not roll back with the rest.
            await _apply_database(db, workspace, payload, by_user_id)
            runtime_updated.append({"kind": database["kind"], "name": database["name"], "key": DATABASE_KEY})
        return {
            "deliveries_queued": deliveries_queued,
            "deliveries_held": deliveries_held,
            "notices": notices,
            "upgrade_protocol_version": PROTOCOL_VERSION,
            "updated": components["updated"] + configuration["updated"] + runtime_updated + service_updated + [
                {"kind": "channel", "name": item.get("name")} for item in channels
            ],
            "kept_yours": kept, "can_revert": True,
            "fully_synchronized": not customized,
            "synchronization_status": "customized" if customized else "current",
        }


async def _remap_channel_agents(db, *, workspace, replacements):
    """Reconcile changed subscription/Agent references, never conversations."""
    from packages.core.models.channel import ChannelConfig
    from packages.core.models.document import Channel
    from packages.core.models.workspace import AgentSubscription
    from packages.core.services.channel_bindings import snapshot_channel_binding, preserve_channel_binding_route_order

    candidates = (await db.execute(select(Channel).where(
        Channel.entity_id == workspace.entity_id, Channel.workspace_id == workspace.id,
        or_(Channel.agent_id.in_(sorted(replacements)), Channel.agent_subscription_id.is_not(None)),
        Channel.status == "active",
    ).order_by(Channel.id))).scalars().all()
    subscriptions = (await db.execute(select(AgentSubscription).where(
        AgentSubscription.entity_id == workspace.entity_id, AgentSubscription.workspace_id == workspace.id,
    ))).scalars().all()
    subscriptions_by_id = {row.id: row for row in subscriptions}
    candidates = [row for row in candidates if (
        row.agent_id in replacements or (
            row.agent_subscription_id in subscriptions_by_id
            and (row.agent_id != subscriptions_by_id[row.agent_subscription_id].agent_id
                 or subscriptions_by_id[row.agent_subscription_id].status != "active")
        )
    )]
    account_ids = sorted({(row.config or {}).get("channel_config_id") for row in candidates
                          if (row.config or {}).get("channel_config_id")})
    accounts = (await db.execute(select(ChannelConfig).where(
        ChannelConfig.id.in_(account_ids), ChannelConfig.entity_id == workspace.entity_id,
    ).order_by(ChannelConfig.id).with_for_update().execution_options(populate_existing=True))).scalars().all() if account_ids else []
    by_id = {account.id: account for account in accounts}
    changes = []
    for candidate in candidates:
        row = await db.get(Channel, candidate.id, populate_existing=True, with_for_update=True)
        account = by_id.get((row.config or {}).get("channel_config_id"))
        if (account is None or account.status != "active" or account.owner_user_id != row.user_id
                or account.channel_type != row.type or account.workspace_id not in (None, workspace.id)):
            raise BlueprintUpgradePlanChangedError("An existing channel account needs repair before its Agent can be upgraded.")
        before = snapshot_channel_binding(row)
        new_agent_id = replacements.get(row.agent_id, row.agent_id)
        if row.agent_subscription_id:
            subscription = subscriptions_by_id.get(row.agent_subscription_id)
            if (subscription is None or subscription.workspace_id != workspace.id
                    or subscription.entity_id != workspace.entity_id):
                raise BlueprintUpgradePlanChangedError("Channel subscription changed during Agent upgrade.")
            new_agent_id = subscription.agent_id
        if row.type == "twilio_voice":
            from packages.core.services.voice.call_sessions import cancel_unconnected_call_sessions_for_binding
            await cancel_unconnected_call_sessions_for_binding(
                db, channel_config_id=account.id, channel_binding_id=row.id,
                reason="Blueprint Agent was upgraded before the call connected.",
            )
        row.agent_id = new_agent_id
        if row.agent_subscription_id and subscriptions_by_id[row.agent_subscription_id].status != "active":
            row.status = "inactive"
        preserve_channel_binding_route_order(row, before["updated_at"])
        await db.flush()
        changes.append({"id": row.id, "kind": "channel", "name": row.name,
                        "before": before, "after": snapshot_channel_binding(row)})
    return changes


async def _routing_state(db, *, workspace):
    from packages.core.models.document import Channel
    from packages.core.services.channel_bindings import snapshot_channel_binding

    rows = (await db.execute(select(Channel).where(
        Channel.entity_id == workspace.entity_id, Channel.workspace_id == workspace.id,
    ).order_by(Channel.id))).scalars().all()
    return [{"id": row.id, **snapshot_channel_binding(row)} for row in rows]


async def _channel_restore_rows(db, *, workspace, entries):
    from packages.core.models.channel import ChannelConfig
    from packages.core.models.document import Channel
    from packages.core.services.channel_bindings import snapshot_channel_binding

    prepared = []
    account_ids = sorted({entry.get("after", {}).get("config", {}).get("channel_config_id")
                          for entry in entries} - {None})
    accounts = (await db.execute(select(ChannelConfig).where(
        ChannelConfig.id.in_(account_ids), ChannelConfig.entity_id == workspace.entity_id,
    ).order_by(ChannelConfig.id).with_for_update().execution_options(populate_existing=True))).scalars().all() if account_ids else []
    by_id = {account.id: account for account in accounts}
    for entry in sorted(entries, key=lambda item: str(item.get("id"))):
        after = entry.get("after") or {}
        account = by_id.get((after.get("config") or {}).get("channel_config_id"))
        row = await db.get(Channel, entry.get("id"), populate_existing=True, with_for_update=True)
        if (row is None or row.entity_id != workspace.entity_id or row.workspace_id != workspace.id
                or snapshot_channel_binding(row) != after or account is None
                or account.entity_id != workspace.entity_id or account.status != "active"
                or account.channel_type != row.type or account.owner_user_id != after.get("user_id")
                or account.workspace_id not in (None, workspace.id)):
            raise BlueprintUpgradePlanChangedError("A channel binding or its account changed after the upgrade.")
        before = entry.get("before")
        if before is not None and (
            set(before) != set(after) or any(before[key] != after[key] for key in ("entity_id", "workspace_id", "type"))
            or (before.get("config") or {}).get("channel_config_id") != account.id
        ):
            raise BlueprintUpgradePlanChangedError("Invalid channel restore receipt.")
        if before and before.get("status") == "active" and (row.type == "slack" or row.status != "active"):
            conflict = (await db.execute(select(Channel.id).where(
                Channel.entity_id == workspace.entity_id, Channel.type == row.type,
                Channel.status == "active", Channel.config["channel_config_id"].astext == account.id,
                Channel.id != row.id,
            ).limit(1))).scalar_one_or_none()
            if conflict:
                raise BlueprintUpgradePlanChangedError("Channel routing changed after the upgrade.")
        prepared.append((row, account, before))
    return prepared


@runs_as_blueprint_upgrade(new_upgrade=False)
async def revert(db, *, workspace, by_user_id, actor):
    """Undo the last upgrade; its change rows carry that upgrade's id."""
    from packages.core.blueprints.component_upgrade import validate_components_restore, revert_components
    from packages.core.blueprints.configuration_upgrade import validate_configuration_restore, revert_configuration
    from packages.core.services.channel_bindings import (
        CHANNEL_BINDING_SNAPSHOT_FIELDS, preserve_channel_binding_route_order,
    )

    async with db.begin_nested():
        workspace = await _lock(db, workspace, waiting_blocks=True)
        state = await _state(db, workspace, lock=True)
        point = deepcopy(state.restore_point) if state else None
        if not point or legacy_restore_point(state):
            raise BlueprintUpgradePlanChangedError("There is no applied upgrade to undo.")
        if _metadata(workspace, include_usage_guide="usage_guide" in point["metadata_after"]) != point["metadata_after"]:
            raise BlueprintUpgradePlanChangedError("Workspace setup changed after the upgrade; undo would overwrite it.")
        await validate_components_restore(db, workspace=workspace, restore=point["components"], actor=actor)
        await validate_configuration_restore(db, workspace=workspace, restore=point["configuration"], actor=actor)
        database = point.get("database")
        if database:
            from packages.core.services import workspace_database

            runtime = await workspace_database.get_runtime(db, workspace.id)
            if runtime is None or runtime.schema_version != database["after"]:
                raise BlueprintUpgradePlanChangedError(
                    "The database structure changed after the upgrade; undo it there first."
                )
        service = point.get("service")
        if service:
            from packages.core.services import workspace_database as service_database

            runtime = await service_database.get_runtime(db, workspace.id)
            if runtime is None or runtime.service_version != service["after"]:
                raise BlueprintUpgradePlanChangedError(
                    "The service was released again after the upgrade; switch it there first."
                )
        server_point = point.get("server")
        if server_point:
            from packages.core.models.workspace_runtime import WorkspaceServerRelease

            released = await db.scalar(select(WorkspaceServerRelease.id).where(
                WorkspaceServerRelease.workspace_id == workspace.id,
                WorkspaceServerRelease.build_id == server_point["build_id"]).limit(1))
            if released:
                raise BlueprintUpgradePlanChangedError(
                    "The server from this update was released; switch the server back there first."
                )
        channels = await _channel_restore_rows(db, workspace=workspace, entries=point["channels"])
        workspace_before = await _workspace_settings_snapshot(db, workspace)
        with use_change_origin(context={"upgrade_id": point.get("upgrade_id")}):
            configuration = await revert_configuration(
                db, workspace=workspace, restore=point["configuration"], actor=actor, by_user_id=by_user_id,
            )
            components = await revert_components(
                db, workspace=workspace, restore=point["components"], actor=actor,
                by_user_id=by_user_id, validated=True,
            )
        for row, account, before in channels:
            if row.type == "twilio_voice":
                from packages.core.services.voice.call_sessions import cancel_unconnected_call_sessions_for_binding
                await cancel_unconnected_call_sessions_for_binding(
                    db, channel_config_id=account.id, channel_binding_id=row.id,
                    reason="Blueprint channel binding was reverted before the call connected.",
                )
            if before is None:
                await db.delete(row)
            else:
                for field in CHANNEL_BINDING_SNAPSHOT_FIELDS:
                    setattr(row, field, deepcopy(before[field]))
                row.user_id = account.owner_user_id
                preserve_channel_binding_route_order(row, before["updated_at"])
        _restore_metadata(workspace, point["metadata_before"])
        # Do not resurrect an older v3 receipt, or a v2 restore point that
        # receipts written before restore points left settings still carry.
        settings = deepcopy(workspace.settings)
        settings[BLUEPRINT_SETTINGS_KEY].pop("restore_point", None)
        workspace.settings = settings
        state.restore_point = None
        state.baseline = point["baseline_before"] or {}
        state.revision += 1
        if point.get("upgrade_id"):
            await db.execute(update(WorkspaceBlueprintUpgrade).where(
                WorkspaceBlueprintUpgrade.id == point["upgrade_id"],
                WorkspaceBlueprintUpgrade.workspace_id == workspace.id,
            ).values(reverted_at=datetime.now(timezone.utc)))
        from packages.core.blueprints.release_fence import write_release_fence
        from packages.core.models.automation_revision import AutomationRevision

        undone = (await db.execute(select(AutomationRevision.id).where(
            AutomationRevision.target_kind == "blueprint_release",
            AutomationRevision.target_id == workspace.id,
            AutomationRevision.context["upgrade_id"].astext == str(point.get("upgrade_id") or ""),
        ).order_by(AutomationRevision.created_at.desc()).limit(1))).scalar_one_or_none()
        with use_change_origin(context={"upgrade_id": point.get("upgrade_id")}):
            await _record_workspace_settings(
                db, workspace=workspace, before=workspace_before,
                summary="Put the Workspace's settings back as they were before the Blueprint update",
            )
            await _record_release(
                db, workspace=workspace, state=state,
                before={"version": point.get("to_version")}, after={"version": point.get("from_version")},
                reverts_change_id=undone, summary="Undid the last Blueprint update",
            )
        await write_release_fence(db, workspace, since=point.get("release_since"))
        await db.flush()
        from packages.core.services.delivery_auto_sync import pause_on_revert

        await pause_on_revert(db, workspace)
        if server_point:
            from packages.core.models.workspace_runtime import WorkspaceServerBuild

            # Never released: the server this update brought is simply taken away again.
            await db.execute(delete(WorkspaceServerBuild).where(
                WorkspaceServerBuild.id == server_point["build_id"], WorkspaceServerBuild.workspace_id == workspace.id))
        service_reverted = []
        if service:
            from packages.core.services import workspace_service_runner

            # The earlier release comes back; its container starts at the next call.
            await workspace_service_runner.point_at(db, workspace_id=workspace.id, version=service["before"])
            service_reverted = [{"kind": "service", "name": "Service code", "key": SERVICE_KEY}]
        database_reverted = []
        if database:
            # Last, for the same reason the upgrade applied it last.
            try:
                await workspace_database.revert_to(db, workspace_id=workspace.id, version=database["before"] or 0)
            except workspace_database.WorkspaceDatabaseError as exc:
                raise BlueprintUpgradePlanChangedError(
                    f"The database structure could not be put back: {exc.message}"
                ) from exc
            database_reverted = [{"kind": "database", "name": "Database structure", "key": DATABASE_KEY}]
        return {"upgrade_protocol_version": PROTOCOL_VERSION, "can_revert": False,
                "reverted": (configuration or {}).get("reverted", []) + (components or {}).get("reverted", [])
                + service_reverted + database_reverted
                + ([{"kind": "server", "name": "Server", "key": SERVER_KEY}] if server_point else [])}


async def invalidate_after_legacy_upgrade(db, *, workspace):
    """An old client must not leave a v3 receipt claiming a different state."""
    state = await _state(db, workspace, lock=True)
    settings = deepcopy(workspace.settings or {})
    record = settings.setdefault(BLUEPRINT_SETTINGS_KEY, {})
    # Legacy callers invalidate the v3 baseline after their update. Preserve
    # the installed runtime receipt first, or optional setup policy is lost.
    installed = ((state.baseline or {}).get("runtime") or {}).get("installed") if state else None
    if not isinstance(record.get("upgrade_runtime_contract"), dict) and isinstance(installed, dict):
        record["upgrade_runtime_contract"] = deepcopy(installed)
    if state is not None:
        # The legacy apply() keeps its own undo in this row; drop only a v3 one.
        if not legacy_restore_point(state):
            state.restore_point = None
        state.baseline = {}
        state.revision += 1
    record.pop("synchronization_status", None)
    record.pop("upgrade_protocol_version", None)
    workspace.settings = settings


def _restore_embedded_tool_declarations(result: dict, source: dict) -> None:
    """Keep a retained runtime payload structurally valid without widening it."""
    embedded = source.get("embedded") or {}
    required_tools = {
        str(tool)
        for agent in embedded.get("agents") or []
        if isinstance(agent, dict)
        for tool in agent.get("tool_bindings") or []
        if str(tool)
    }
    required_tools.update(
        str(tool)
        for skill in embedded.get("skills") or []
        if isinstance(skill, dict)
        for tool in skill.get("tools") or []
        if str(tool)
    )
    if not required_tools:
        return

    contract = result.setdefault("contract", {})
    requires = contract.setdefault("requires", {})
    declared = list(requires.get("tools") or [])
    declared_set = set(declared)
    source_order = list(
        ((source.get("contract") or {}).get("requires") or {}).get("tools") or []
    )
    additions = [
        tool
        for tool in source_order
        if tool in required_tools and tool not in declared_set
    ]
    declared_set.update(additions)
    additions.extend(sorted(required_tools - declared_set))
    requires["tools"] = [*declared, *additions]


async def retained_runtime_payload(db, *, workspace, payload):
    """Validate retained requirements when an operator keeps the installed setup."""
    state = await _state(db, workspace)
    record = (workspace.settings or {}).get(BLUEPRINT_SETTINGS_KEY) or {}
    saved = record.get("upgrade_runtime_contract")
    if saved is None and state:
        saved = ((state.baseline or {}).get("runtime") or {}).get("installed")
    result = deepcopy(payload)
    if isinstance(saved, dict) and isinstance(saved.get("contract"), dict):
        result["contract"] = deepcopy(saved["contract"])
        result.setdefault("policy", {}).update({
            "post_install_checks": deepcopy(saved.get("post_install_checks", [])),
            "expected_baseline": deepcopy(saved.get("expected_baseline")),
        })
    else:
        # Legacy installations have only their durable channel/session setup
        # declarations. Never substitute the unaccepted upstream requirements.
        result["contract"] = {"requires": {}, "variables": [],
                              "channels": deepcopy(record.get("channel_requirements", [])),
                              "sessions": deepcopy(record.get("session_requirements", []))}
        result.setdefault("policy", {})["post_install_checks"] = []
    _restore_embedded_tool_declarations(result, payload)
    return result
