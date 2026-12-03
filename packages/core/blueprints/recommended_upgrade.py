"""The same conservative v3 upgrade for an interactive or authorized worker actor."""
from packages.core.blueprints import reconfigure
from packages.core.blueprints.installer import InstallError, resolve_install_variables
from packages.core.blueprints.freshness import BLUEPRINT_VERSION_KEY, installed_blueprint_record
from packages.core.blueprints.setup_preflight import BlueprintSetupPreflightFactory
from packages.core.services.workspace_update_offer import default_resolutions


class UpgradeNeedsReview(ValueError):
    def __init__(self, reason, *, active_runs=None, requirements=None):
        super().__init__("This update needs a review before it can be applied.")
        self.reason = reason
        self.active_runs = active_runs or []
        self.requirements = requirements or []


async def apply_recommended(db, *, workspace, source, version, source_id, actor, delivery_sync=False,
                            source_managed_trial=False):
    """Caller owns authorization, lifecycle lock and commit. Never starts work."""
    usable = reconfigure.used_variable_payload(source)
    declarations = {item["key"] for item in usable.get("contract", {}).get("variables", [])}
    values = {key: value for key, value in (workspace.settings or {}).get(
        "blueprint_personalization", {},
    ).items() if key in declarations}
    try:
        payload, personalization = resolve_install_variables(usable, values)
    except InstallError as exc:
        raise UpgradeNeedsReview("variables") from exc
    intended = await reconfigure.plan(
        db, workspace=workspace, payload=payload, source_payload=source,
        current_version=version, source_blueprint_id=source_id, channel_config_ids={}, actor=actor,
        source_managed_trial=source_managed_trial,
    )
    if intended["active_runs"]:
        raise UpgradeNeedsReview("active_runs", active_runs=intended["active_runs"])
    record = installed_blueprint_record(workspace.settings)
    same_release = (record.get(BLUEPRINT_VERSION_KEY) == version
                    and record.get("content_fingerprint") == intended["blueprint_fingerprint"])
    choices = default_resolutions(intended["items"])
    if source_managed_trial:
        managed = {item["key"] for item in intended["items"] if not item.get("blocked_reason")
                   and (item["kind"] in {"agent", "workflow", "skill"}
                        or item["key"] == "workspace_configuration:operating_model/app_view")}
        for choice in choices:
            if choice["key"] in managed:
                choice["resolution"] = "use_blueprint"
    unchanged = same_release and all(item["resolution"] == "keep_yours" for item in choices)
    runtime = next(item for item in intended["items"] if item["key"] == reconfigure.RUNTIME_KEY)
    keeps_runtime = runtime["current_content"] != runtime["new_content"] and (
        runtime["action"] == "unchanged"
        or any(item["key"] == runtime["key"] and item["resolution"] == "keep_yours" for item in choices)
    )
    if delivery_sync:
        # A delivery writes definitions, not credentials. Only a change to
        # account-backed routing needs an existing authorized customer route.
        from packages.core.services.workspace_readiness import channel_type_has_account_model

        current = runtime["current_content"]
        previous_channels = (current.get("contract") or current).get("channels") or []
        changed_channels = [
            spec for spec in (payload.get("contract") or {}).get("channels") or []
            if not keeps_runtime and spec not in previous_channels
            and spec.get("required", True) and channel_type_has_account_model(spec.get("channel_type"))
        ]
        preflight = await BlueprintSetupPreflightFactory.from_contract(
            db, contract={"channels": changed_channels}, entity_id=workspace.entity_id,
            user_id=actor.id, workspace_id=workspace.id, existing_routes_only=True,
        )
    elif keeps_runtime:
        retained = await reconfigure.retained_runtime_payload(db, workspace=workspace, payload=payload)
        preflight = await BlueprintSetupPreflightFactory.from_contract(
            db, contract=retained["contract"], entity_id=workspace.entity_id,
            user_id=actor.id, workspace_id=workspace.id, selected_channel_config_ids={},
        )
    else:
        preflight = await BlueprintSetupPreflightFactory.from_payload(
            db, payload=payload, entity_id=workspace.entity_id,
            user_id=actor.id, workspace_id=workspace.id, selected_channel_config_ids={},
        )
    if not preflight.ready:
        raise UpgradeNeedsReview("setup", requirements=[{
            "label": item.label, "reason": item.reason, "kind": item.kind.value,
        } for item in preflight.blocking_requirements])
    if unchanged:
        kept = [item["key"] for item in intended["items"] if item["current_content"] != item["new_content"]]
        return {"upgrade_protocol_version": 3, "deliveries_queued": 0, "deliveries_held": 0, "notices": [],
                "updated": [], "kept_yours": kept, "fully_synchronized": not kept,
                "synchronization_status": "customized" if kept else "current", "version": version,
                "can_revert": bool(intended.get("can_revert"))}
    result = await reconfigure.apply(
        db, workspace=workspace, payload=payload, source_payload=source, actor=actor, by_user_id=actor.id,
        current_version=version, source_blueprint_id=source_id, personalization=personalization,
        expected_blueprint_fingerprint=intended["blueprint_fingerprint"],
        expected_plan_fingerprint=intended["plan_fingerprint"], configuration_resolutions=choices,
        source_managed_trial=source_managed_trial,
        channel_config_ids={}, resolved_channel_config_ids={} if delivery_sync else {
            item.requirement_key: item.resource_id for item in preflight.requirements
            if item.requirement_key and item.resource_id
        },
    )
    return {**result, "version": version}
