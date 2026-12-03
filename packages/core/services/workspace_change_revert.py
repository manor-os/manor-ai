"""Undo one change from a Workspace's history (DevOps B4).

An undo is a change of its own and never skips a check:

* Workspace settings (``workspace_operation``) become an operation draft that
  goes through the usual review and apply: stale/rebase, the governance
  fingerprint and the approval card all hold.
* A Flow, Skill, Agent, schedule, goal or Flow binding is put back through
  the route a person would use, called in process as the same caller, with
  every check of that route (``DIRECT_ROUTES``). A dry run previews it and
  gives a fingerprint; only that fingerprint confirms it, for that change.
  Undoing an addition removes the item through its delete route, only while
  nothing changed it since and nothing uses it. An undo stopped half way is
  finished by asking again: parts already put back count as done.
* A Blueprint update goes through the Blueprint undo while it is the latest
  one; an older one is moved back by previewing its earlier release as an
  upgrade.

The planner only reads. The caller turns a plan into the draft or the route
calls (``apps/api/routers/workspace_changes.py``).

Never undone: deletions, approval settings, credentials (the log keeps a
marker in their place), machine translations (the log leaves them out), and
one part of a Blueprint update or installation on its own.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.change_log import OPERATION_KEY_LABELS, contains_hidden, is_omitted, json_safe, sanitize_side
from packages.core.models.automation_revision import AutomationRevision
from packages.core.services import workspace_change_service as changes

_MODEL_LIST_KEYS = ("services", "capability_bindings", "skill_bindings", "processes")
_MODEL_DICT_KEYS = ("evaluation", "integration_scope", "channel_config")
_LIST_STATE_KEYS = frozenset({
    "services", "goals", "rules", "automations", "capability_bindings", "skill_bindings", "processes",
    "agent_mappings", "immediate_tasks", "workflow_attachments",
})
_EDITABLE_GOVERNANCE = ("max_risk_level", "budget_caps_per_kind")
_BUDGET_FIELDS = ("monthly_budget_credits", "monthly_budget_usd", "auto_pause_on_budget")
_HEARTBEAT_FIELDS = ("enabled", "cadence", "proactivity")
#: Keys the draft diff normalizes before comparing (rule metadata, integration scope).
_DIFF_NORMALIZED_KEYS = frozenset({"rules", "integration_scope"})

CHANGED_AGAIN = "These settings were changed again after that change. Look at how they are now before undoing it."
ALREADY_UNDONE = "This change is already undone: things look the way they did before it."
HIDDEN_REASON = ("It holds a saved password or key, which the history does not keep. "
                 "Enter it again by hand if you need the old one.")
DRAFT_MESSAGE = "Undoing this is a change of its own: review it, then apply it."
BLUEPRINT_UPDATE_PART = ("This came with a Blueprint update. Undo that update, or move to an earlier "
                         "release, instead of undoing this part on its own.")
INSTALL_PART = ("This came with the Workspace when it was set up, together with everything else it was "
                "installed with, so it can't be undone on its own. Change it by hand, or move to another "
                "Blueprint release with the upgrade tools.")


class RevertRefused(Exception):
    """An undo that cannot go ahead, with a message in plain words (R15)."""

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status = status
        self.detail = {"code": code, "message": message, **extra}


@dataclass(frozen=True)
class RestCall:
    """One request to a route, by its template (``{target_id}`` …) and the ids
    in it; ``keys`` are the logged fields it puts back."""

    method: str
    template: str
    args: dict[str, str]
    body: Any = None
    keys: tuple[str, ...] = ()


@dataclass
class RevertPlan:
    kind: str  # draft | direct | use_upgrade
    change_id: str
    target_kind: str
    target_id: str
    patches: list[dict] = field(default_factory=list)
    revertible_keys: list[str] = field(default_factory=list)
    non_revertible: list[dict] = field(default_factory=list)
    preview: list[dict] = field(default_factory=list)
    calls: list[RestCall] = field(default_factory=list)
    fingerprint: Optional[str] = None
    target_version: Optional[str] = None
    message: str = ""
    #: Whether rows the calls write about the target are marked as undoing the
    #: change (the Blueprint undo marks its own rows).
    marks_undo: bool = True
    #: The Blueprint update a one-step Blueprint undo must still find as the latest.
    upgrade_id: Optional[str] = None


_FIELD_LABELS = {
    "system_prompt": "instructions", "config": "settings", "trigger_config": "trigger settings",
    "cron_expr": "schedule", "every_seconds": "schedule", "run_at": "run time", "payload_message": "message",
    "execution_target": "what it runs", "target_value": "target", "mcp_actions": "connected app actions",
    "credentials": "saved passwords and keys", "webhook_token": "web address secret",
    "trigger_ref": "what starts it", "workspace_id": "Workspace",
}


def _label(key: str) -> str:
    """How a person reads a setting or field name."""
    return OPERATION_KEY_LABELS.get(key) or _FIELD_LABELS.get(key) or key.replace("_", " ")


label = _label


def _refused(key: str, reason: str) -> dict[str, str]:
    return {"key": key, "label": _label(key), "reason": reason}


def _distinct(refused: list[dict]) -> list[dict]:
    """Each part and reason once (a setting with several hidden parts is one entry)."""
    return list({(item["key"], item["reason"]): item for item in refused}.values())


def nothing_revertible(refused: list[dict]) -> RevertRefused:
    refused = _distinct(refused)
    reasons = list(dict.fromkeys(item["reason"] for item in refused))
    if len(reasons) == 1:
        message = reasons[0]
    else:
        message = " ".join(["None of this change can be undone automatically.", *reasons[:3]])
    return RevertRefused(422, "non_revertible", message, non_revertible=refused)


def check_state(compare: list[tuple[str, Any, Any, Any]], same: Callable[[str, Any, Any], bool],
                *, changed_again: str = CHANGED_AGAIN) -> list[str]:
    """``compare`` holds ``(key, before, after, current)`` of what an undo
    would write back; returns the keys still to put back. A key already as
    before is done (an earlier undo that stopped half way got that far). Any
    key that is neither as before nor as the change left it: a conflict
    showing all three values. Nothing left: already undone."""
    pending: list[str] = []
    conflicts: list[dict] = []
    for key, before, after, current in compare:
        if same(key, current, before):
            continue
        if same(key, current, after):
            pending.append(key)
        else:
            conflicts.append({"key": key, "label": _label(key), "before": before, "after": after,
                              "current": current})
    if conflicts:
        raise RevertRefused(409, "revert_conflict", changed_again, conflicts=json_safe(conflicts))
    if not pending:
        raise RevertRefused(409, "no_changes", ALREADY_UNDONE)
    return pending


def bound_fingerprint(change_id: str, token: str) -> str:
    """``token`` tied to the change it was shown for: a dry run of one change
    never confirms another change of the same item."""
    return f"{token}.c{hashlib.sha256(change_id.encode()).hexdigest()[:10]}"


def _refuse_row(row: AutomationRevision) -> None:
    if row.source is None or row.operation is None or (row.operation == "update" and row.before is None):
        # An edit logged without what it replaced (before the log kept it).
        raise RevertRefused(422, "history_too_old",
                            "This change was made before Manor kept what it needs to undo it.")
    if is_omitted(row.before) or is_omitted(row.after):
        raise RevertRefused(422, "too_large",
                            "This change is too large to undo automatically. Make it again by hand, "
                            "or add the item again from a Blueprint release.")
    if row.operation == "delete":
        raise RevertRefused(422, "delete_not_revertible",
                            "Something that was deleted can't be brought back automatically. "
                            "You can add it again from a Blueprint release.")
    if row.target_kind == "governance_policy":
        raise RevertRefused(422, "non_revertible",
                            "Risk limits and approvals are changed in the Workspace's execution and approval "
                            "settings, not by undoing a change.")
    if row.target_kind == "agent_initiative":
        raise RevertRefused(422, "non_revertible",
                            "Changes to an agent's initiative can't be undone automatically. "
                            "Edit the initiative itself.")
    if row.target_kind != "blueprint_release" and row.source == "blueprint_upgrade":
        raise RevertRefused(422, "use_blueprint_undo", BLUEPRINT_UPDATE_PART)
    if row.target_kind != "blueprint_release" and row.source == "install":
        raise RevertRefused(422, "part_of_install", INSTALL_PART)


# ── Workspace settings: an operation draft ──────────────────────────────────

def _clean(kind: str, key: str, value: Any) -> Any:
    """``value`` as the log keeps it: credentials as markers, no machine translations."""
    side = sanitize_side(kind, {key: value})
    return side.get(key) if isinstance(side, dict) else None


def _authored(entries: Any) -> list:
    from packages.core.proposals.change_executor import DERIVED_INDEX_SOURCE

    return [entry for entry in entries or [] if not (isinstance(entry, dict)
                                                       and entry.get("source") == DERIVED_INDEX_SOURCE)]


def _derived(entries: Any) -> list:
    from packages.core.proposals.change_executor import DERIVED_INDEX_SOURCE

    return [entry for entry in entries or [] if isinstance(entry, dict)
            and entry.get("source") == DERIVED_INDEX_SOURCE]


def _operation_comparable(key: str, value: Any) -> Any:
    if key in _LIST_STATE_KEYS:
        value = value or []
    elif value is None:
        value = {}
    if key == "automations":
        return _authored(value)
    picked = {"governance_policy": _EDITABLE_GOVERNANCE, "budget_policy": _BUDGET_FIELDS,
              "heartbeat_policy": _HEARTBEAT_FIELDS}.get(key)
    if picked and isinstance(value, dict):
        return {name: value.get(name) for name in picked}
    return value


def same_operation_value(key: str, left: Any, right: Any) -> bool:
    left, right = _operation_comparable(key, left), _operation_comparable(key, right)
    if key in _DIFF_NORMALIZED_KEYS:
        from packages.core.services.workspace_operation_service import _state_diff

        return key not in _state_diff({key: left}, {key: right})["changed_keys"]
    return left == right


def operation_inverse(row: AutomationRevision, current: dict, *, only: Optional[set[str]] = None) -> tuple[
    list[dict], list[str], list[dict], list[tuple[str, Any, Any, Any]],
]:
    """The draft patches that put ``row.before`` back (only the keys in
    ``only``, when given), the keys they cover, the parts left as they are
    (with why), and what to compare first."""
    from packages.core.strategist.planning_policy import PLANNING_POLICY_KEYS, normalize_planning_policy

    before = row.before if isinstance(row.before, dict) else {}
    after = row.after if isinstance(row.after, dict) else {}
    patches: list[dict] = []
    revertible: list[str] = []
    refused: list[dict] = []
    compare: list[tuple[str, Any, Any, Any]] = []
    model_update: dict[str, Any] = {}

    def now(key: str) -> Any:
        return _clean("workspace_operation", key, current.get(key))

    for key in sorted(set(before) | set(after)):
        if only is not None and key not in only:
            continue
        old, new = before.get(key), after.get(key)
        if key == "operating_model":
            live = current.get("operating_model") or {}
            kept_old, kept_new, kept_now = {}, {}, {}
            for name in sorted(set(old or {}) | set(new or {})):
                part_old, part_new = (old or {}).get(name), (new or {}).get(name)
                if contains_hidden(part_old) or contains_hidden(part_new):
                    refused.append(_refused(key, HIDDEN_REASON))
                else:
                    # A part that change added goes back to empty (None), as
                    # readers take a missing one.
                    model_update[name] = part_old
                    kept_old[name], kept_new[name] = part_old, part_new
                    kept_now[name] = _clean("workspace_operation", name, live.get(name))
            if kept_old:
                revertible.append(key)
                compare.append((key, kept_old, kept_new, kept_now))
            continue
        if contains_hidden(old) or contains_hidden(new):
            refused.append(_refused(key, HIDDEN_REASON))
            continue
        if key == "rules":
            patches.append({"op": "rules.replace", "payload": {"rules": old or []}})
        elif key == "goals":
            if not row.draft_id:
                refused.append(_refused(key, "These goals follow the goals themselves. Undo the change to "
                                             "the goal instead."))
                continue
            patches.append({"op": "goals.replace", "payload": {"goals": old or []}})
        elif key == "agent_mappings":
            patches.append({"op": "agent_mappings.replace", "payload": {"agent_mappings": old or []}})
        elif key in _MODEL_LIST_KEYS:
            model_update[key] = old or []
        elif key in _MODEL_DICT_KEYS:
            model_update[key] = old or {}
        elif key == "knowledge_policy":
            model_update["knowledge"] = old or {}
        elif key == "strategist":
            plain = {name: value for name, value in (old or {}).items() if name not in PLANNING_POLICY_KEYS}
            model_update["strategist"] = {**plain, **normalize_planning_policy(old or {})}
        elif key == "automations":
            if _derived(old) != _derived(new):
                refused.append(_refused(key, "Some of these follow the Workspace's schedules and flow "
                                             "triggers. Undo the change to that schedule or flow instead."))
            if _authored(old) == _authored(new):
                continue
            model_update["automations"] = _derived(current.get("automations")) + _authored(old)
        elif key == "budget_policy":
            patches.append({"op": "budget_policy.update",
                            "payload": {name: (old or {}).get(name) for name in _BUDGET_FIELDS}})
        elif key == "heartbeat_policy":
            patches.append({"op": "heartbeat_policy.update", "payload": {
                name: value for name, value in (old or {}).items() if name in _HEARTBEAT_FIELDS}})
        elif key == "governance_policy":
            if (old or {}).get("approval") != (new or {}).get("approval"):
                refused.append(_refused(key, "Approval rules are changed in the Workspace's execution and "
                                             "approval settings."))
            editable = {name: (old or {}).get(name) for name in _EDITABLE_GOVERNANCE
                        if (old or {}).get(name) != (new or {}).get(name)}
            if not editable:
                continue
            patches.append({"op": "governance_policy.update", "payload": editable})
        elif key == "immediate_tasks":
            refused.append(_refused(key, "The tasks that change started have already been created."))
            continue
        elif key == "workflow_attachments":
            refused.append(_refused(key, "The flows it attached are already set up. Undo the change that "
                                         "added each flow to take it off."))
            continue
        elif key == "workspace_settings":
            refused.append(_refused(key, "The Workspace's purpose and basic settings come back by undoing "
                                         "the Blueprint update that changed them."
                                    if row.source == "blueprint_upgrade" else
                                    "Change the Workspace's purpose and basic settings back in its "
                                    "settings."))
            continue
        else:
            refused.append(_refused(key, "This setting can't be undone automatically."))
            continue
        revertible.append(key)
        compare.append((key, old, new, now(key)))
    if model_update:
        patches.append({"op": "operating_model.update", "payload": {"operating_model": model_update}})
    return patches, revertible, refused, compare


async def _plan_operation(db: AsyncSession, workspace: Any, row: AutomationRevision) -> RevertPlan:
    from packages.core.services.workspace_operation_service import _snapshot_workspace_state

    current = await _snapshot_workspace_state(db, workspace)
    patches, revertible, refused, compare = operation_inverse(row, current)
    if not revertible:
        raise nothing_revertible(refused)
    pending = check_state(compare, same_operation_value)
    if pending != revertible:
        patches, revertible, _refused_again, _compare = operation_inverse(row, current, only=set(pending))
    return RevertPlan(kind="draft", change_id=row.id, target_kind=row.target_kind, target_id=row.target_id,
                      patches=patches, revertible_keys=revertible, non_revertible=_distinct(refused),
                      message=DRAFT_MESSAGE)


# ── Blueprint updates ──────────────────────────────────────────────────────

async def _plan_release(db: AsyncSession, workspace: Any, row: AutomationRevision) -> RevertPlan:
    from packages.core.blueprints.freshness import installed_blueprint_record
    from packages.core.blueprints.reconfigure import _state
    from packages.core.blueprints.registry import installed_release_version

    state = await _state(db, workspace)
    point = state.restore_point if state and isinstance(state.restore_point, dict) else {}
    upgrade_id = (row.context or {}).get("upgrade_id")
    installed = installed_release_version(installed_blueprint_record(workspace.settings))
    common = {"change_id": row.id, "target_kind": row.target_kind, "target_id": row.target_id}
    if row.reverts_change_id is None and upgrade_id and point.get("upgrade_id") == upgrade_id:
        return RevertPlan(
            kind="direct", **common,
            preview=[{"field": "version", "before": (row.before or {}).get("version"), "current": installed}],
            calls=[RestCall("POST", "/api/v1/workspaces/{workspace_id}/blueprint/revert",
                            {"workspace_id": workspace.id})],
            fingerprint=bound_fingerprint(row.id, f"u{upgrade_id}"), marks_undo=False, upgrade_id=upgrade_id,
            message="This puts back what that Blueprint update changed. Nothing changes until you confirm "
                    "with this fingerprint.",
        )
    target = (row.before or {}).get("version")
    if not target:
        raise RevertRefused(422, "no_previous_version", "There is no earlier release to go back to.")
    if installed and str(installed) == str(target):
        raise RevertRefused(409, "no_changes", f"The Workspace already runs version {target}.")
    return RevertPlan(kind="use_upgrade", **common, target_version=str(target),
                      message=(f"Go back to version {target} by previewing it as an upgrade: edits made in "
                               "this Workspace since then are kept."))


# ── Flows, Skills, Agents, schedules, goals, Flow bindings: their own routes ─

@dataclass(frozen=True)
class DirectRoute:
    """How a person changes one kind: the route, the fields it takes, its edit
    token, and the fields it empties when sent a null (it skips a null in any
    other field)."""

    path: str
    fields: frozenset[str]
    version_field: Optional[str] = None
    null_fields: frozenset[str] = frozenset()


DIRECT_ROUTES: dict[str, DirectRoute] = {
    "workflow_definition": DirectRoute("/api/v1/workflows/{target_id}", frozenset({"name", "steps", "variables"}),
                                       "expected_version"),
    "skill": DirectRoute("/api/v1/skills/{target_id}", frozenset({
        "system_prompt", "tools", "input_schema", "output_format", "config"}), "expected_edit_version"),
    "agent": DirectRoute("/api/v1/agents/{target_id}", frozenset({"system_prompt", "config"})),
    "scheduled_job": DirectRoute("/api/v1/jobs/{target_id}", frozenset({
        "name", "job_type", "schedule_kind", "cron_expr", "every_seconds", "run_at", "timezone",
        "payload_message", "agent_id", "execution_type", "execution_target", "execution_script",
        "default_delivery_mode"})),
    # goals.service.update_goal empties only these on a null.
    "goal": DirectRoute("/api/v1/goals/{target_id}", frozenset({
        "title", "target_value", "deadline", "period", "status", "stat_id", "measurement_source",
        "measurement_cadence"}), null_fields=frozenset({
            "deadline", "period", "stat_id", "measurement_source", "measurement_cadence"})),
    # workflow_service.update_binding empties only these on a null.
    "workflow_binding": DirectRoute("/api/v1/workflows/bindings/{target_id}", frozenset({
        "workflow_id", "business_line", "name", "trigger_type", "trigger_config", "variables", "config",
        "enabled", "status"}), null_fields=frozenset({"business_line", "name"})),
}
#: Agent access the log keeps as ``{bound: [...], unbound: [...]}`` (services/agent_access_log.py).
ACCESS_KEYS = ("tools", "skills", "mcp_actions")
#: Skill settings no edit carries: credentials and where the files live stay as stored.
KEPT_SKILL_CONFIG_KEYS = ("env_var_values", "credentials_configured", "minio_dir")
#: Logged keys that are not a field a route takes, with why they stay.
_PSEUDO_FIELD_REASONS = {
    "credentials": "Saved passwords and keys can't be put back by undoing. Enter them again in the "
                   "skill's settings.",
    "webhook_token": "The flow's web address secret can't be put back. Share its current address instead.",
    "trigger_ref": "What starts this flow can't be set back automatically. Choose it again in the flow's settings.",
    "workspace_id": "Moving a flow to another Workspace can't be undone automatically.",
}
_UNKNOWN_FIELD = "This part can't be set back automatically."
_EMPTY_BEFORE = "This was empty before, and its settings page can't empty it automatically."
_ITEM_CHANGED_AGAIN = "This item was changed again after that change. Look at how it is now before undoing it."
_ADDED_THEN_CHANGED = ("This was changed after it was added, and removing it would throw those changes away "
                       "too, so it was left as it is. Delete it yourself if you no longer need it.")
_EVERY_ACTION = ("Access to every action of a connected app can't be set back automatically. "
                 "Change it in the agent's settings.")
_SKILL_IN_USE = "Agents still use this skill. Take it off those agents first."


def _target_models() -> dict[str, type]:
    from packages.core.models.goal import Goal
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.skill import Skill
    from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition
    from packages.core.models.workspace import Agent

    return {"workflow_definition": WorkflowDefinition, "workflow_binding": WorkflowBinding, "skill": Skill,
            "agent": Agent, "scheduled_job": ScheduledJob, "goal": Goal}


def _edit_token(target: Any, version_field: Optional[str]) -> int:
    name = "edit_version" if version_field == "expected_edit_version" else "version"
    value = getattr(target, name, None)
    return value if isinstance(value, int) else 0


def _fingerprint(change_id: str, target: Any, route: DirectRoute) -> str:
    return bound_fingerprint(change_id, f"r{int(target.revision or 1)}.v{_edit_token(target, route.version_field)}")


def _comparable_field(kind: str, key: str, value: Any) -> Any:
    from decimal import Decimal, InvalidOperation

    if kind == "skill" and key == "config" and isinstance(value, dict):
        value = {name: item for name, item in value.items() if name not in KEPT_SKILL_CONFIG_KEYS}
    if kind == "goal" and key == "target_value" and value is not None:
        try:
            return Decimal(str(value)).normalize()  # the column reads back at its own scale
        except (InvalidOperation, ValueError):
            return value
    return value


def _same_field(kind: str) -> Callable[[str, Any, Any], bool]:
    def same(key: str, left: Any, right: Any) -> bool:
        return _comparable_field(kind, key, left) == _comparable_field(kind, key, right)

    return same


def _access_now(change: Any, granted: set[str]) -> dict[str, list[str]]:
    """How the access the change named stands now, in its own shape."""
    named = set((change or {}).get("bound") or []) | set((change or {}).get("unbound") or [])
    has, lacks = sorted(named & granted), sorted(named - granted)
    return {key: ids for key, ids in (("bound", has), ("unbound", lacks)) if ids}


def _access_calls(target_id: str, key: str, change: dict) -> list[RestCall]:
    """The binds and unbinds that take back what ``change`` gave and took."""
    gave, took = list(change.get("bound") or []), list(change.get("unbound") or [])
    args, keys = {"target_id": target_id}, (key,)
    if key == "skills":
        template = "/api/v1/skills/agents/{target_id}/bindings/{skill_id}"
        return ([RestCall("DELETE", template, {**args, "skill_id": skill}, keys=keys) for skill in gave]
                + [RestCall("POST", template, {**args, "skill_id": skill}, keys=keys) for skill in took])
    calls = []
    if gave:
        calls.append(RestCall("DELETE", "/api/v1/agents/{target_id}/tools", args, {"tool_ids": gave}, keys))
    if took:
        calls.append(RestCall("POST", "/api/v1/agents/{target_id}/tools", args, {"tool_ids": took}, keys))
    return calls


def _names_every_action(change: Any) -> bool:
    """Whether the access change names a connected app's every action (``*``),
    which the bind route refuses and the unbind route turns into a list."""
    from packages.core.services.agent_service import AgentMCPActionToolIdFactory

    named = [*((change or {}).get("bound") or []), *((change or {}).get("unbound") or [])]
    return any((ref := AgentMCPActionToolIdFactory.parse(item)) is not None and ref.action == "*" for item in named)


async def _assert_removable(db: AsyncSession, row: AutomationRevision, target: Any) -> None:
    if row.target_kind == "skill":
        from packages.core.models.skill import AgentSkillBinding

        used = (await db.execute(select(AgentSkillBinding.id).where(
            AgentSkillBinding.skill_id == target.id, AgentSkillBinding.status == "active",
        ).limit(1))).scalar_one_or_none()
        if used is not None:
            raise RevertRefused(409, "TARGET_IN_USE", _SKILL_IN_USE)
        return
    if row.target_kind not in ("workflow_binding", "workflow_definition"):
        return
    from packages.core.proposals.change_executor import ChangeApplyError, _assert_deletable

    try:
        await _assert_deletable(db, target, row.target_kind)
    except ChangeApplyError as exc:
        raise RevertRefused(409, "TARGET_IN_USE",
                            "This is still used by schedules or other flows. Remove those first.") from exc


async def _plan_direct(db: AsyncSession, workspace: Any, row: AutomationRevision) -> RevertPlan:
    from packages.core.revisions import row_values

    route = DIRECT_ROUTES.get(row.target_kind)
    model = _target_models().get(row.target_kind)
    if route is None or model is None:
        raise RevertRefused(422, "non_revertible", "This change can't be undone automatically.")
    target = await db.get(model, row.target_id, populate_existing=True)
    if target is None or getattr(target, "deleted_at", None) is not None or (
        getattr(target, "entity_id", None) != row.entity_id
    ):
        raise RevertRefused(409, "target_gone", "That item no longer exists, so this change can't be undone.")
    kind = row.target_kind
    before = row.before if isinstance(row.before, dict) else {}
    after = row.after if isinstance(row.after, dict) else {}
    same = _same_field(kind)
    common = {"change_id": row.id, "target_kind": kind, "target_id": row.target_id,
              "fingerprint": _fingerprint(row.id, target, route)}

    if row.operation == "create":
        # Removing it also drops everything done to it since: only while it is
        # still as added. Any later logged change (an edit, access it was
        # given, a pause) moved its revision; unlogged writes show in its fields.
        keys = sorted(key for key in after if key in route.fields and not contains_hidden(after[key]))
        now = {key: _clean(kind, key, value) for key, value in row_values(target, keys).items()}
        changed = [key for key in keys if not same(key, now.get(key), after.get(key))]
        if changed or int(target.revision or 1) != int(row.revision or 1):
            raise RevertRefused(409, "revert_conflict", _ADDED_THEN_CHANGED, conflicts=json_safe([
                {"key": key, "label": _label(key), "before": None, "after": after.get(key),
                 "current": now.get(key)}
                for key in changed]))
        await _assert_removable(db, row, target)
        return RevertPlan(kind="direct", **common,
                          preview=[{"field": "exists", "before": False, "current": True}],
                          calls=[RestCall("DELETE", route.path, {"target_id": row.target_id})],
                          message="Undoing this removes what that change added. Nothing changes until you "
                                  "confirm with this fingerprint.")

    refused: list[dict] = []
    compare: list[tuple[str, Any, Any, Any]] = []
    body: dict[str, Any] = {}  # what the item's PUT puts back, by key
    own_calls: dict[str, list[RestCall]] = {}  # keys put back by a call of their own
    args = {"target_id": row.target_id}
    plain_keys = sorted(key for key in set(before) | set(after) if key not in ACCESS_KEYS)
    live = row_values(target, plain_keys)
    for key in plain_keys:
        old, new = before.get(key), after.get(key)
        if key == "reason_code":
            continue  # bookkeeping beside a status, not a field
        if key in _PSEUDO_FIELD_REASONS:
            refused.append(_refused(key, _PSEUDO_FIELD_REASONS[key]))
            continue
        if contains_hidden(old) or contains_hidden(new):
            refused.append(_refused(key, HIDDEN_REASON))
            continue
        toggles = kind == "scheduled_job" and key == "enabled"
        if not toggles and key not in route.fields:
            refused.append(_refused(key, _UNKNOWN_FIELD))
            continue
        if old is None and key not in route.null_fields:
            refused.append(_refused(key, _EMPTY_BEFORE))
            continue
        if toggles:
            own_calls[key] = [RestCall("POST", "/api/v1/jobs/{target_id}/toggle", args, {"enabled": bool(old)},
                                       (key,))]
        elif kind == "skill" and key == "config":
            stored = dict(getattr(target, "config", None) or {})
            body[key] = {**(old or {}), **{name: stored[name] for name in KEPT_SKILL_CONFIG_KEYS if name in stored}}
        else:
            body[key] = old
        compare.append((key, old, new, _clean(kind, key, live.get(key))))

    access_keys = [key for key in ACCESS_KEYS if isinstance(after.get(key), dict)]
    if access_keys:
        from packages.core.services.agent_access_log import agent_access

        granted = await agent_access(db, row.target_id)
        for key in access_keys:
            if _names_every_action(after[key]):
                refused.append(_refused(key, _EVERY_ACTION))
                continue
            compare.append((key, before.get(key), after[key], _access_now(after[key], granted.get(key, set()))))
            own_calls[key] = _access_calls(row.target_id, key, after[key])

    if not compare:
        raise nothing_revertible(refused)
    pending = check_state(compare, same, changed_again=_ITEM_CHANGED_AGAIN)
    calls: list[RestCall] = []
    put = {key: value for key, value in body.items() if key in pending}
    if put:
        keys = tuple(put)
        if route.version_field:
            put[route.version_field] = _edit_token(target, route.version_field) or 1
        calls.append(RestCall("PUT", route.path, args, put, keys))
    for key in pending:
        calls.extend(own_calls.get(key, ()))
    return RevertPlan(
        kind="direct", **common, calls=calls, non_revertible=_distinct(refused), revertible_keys=pending,
        preview=json_safe([{"field": key, "before": old, "current": current}
                           for key, old, _new, current in compare if key in pending]),
        message="Nothing changes until you confirm with this fingerprint.",
    )


# ── Entry points ───────────────────────────────────────────────────────────


async def plan_revert(db: AsyncSession, *, workspace: Any, change_id: str, user_id: str,
                      role: str | None) -> RevertPlan:
    """What undoing ``change_id`` takes. Raises ``ChangeNotFound`` for a change
    outside this Workspace's history and ``RevertRefused`` when it can't be
    undone; reads only."""
    row = await changes.load_change(db, workspace=workspace, change_id=change_id)
    if row.target_kind in ("workspace_operation", "blueprint_release") and row.target_id != workspace.id:
        raise changes.ChangeNotFound(change_id)
    if not await changes.content_visible(db, row, workspace=workspace, user_id=user_id, role=role):
        # The history lists the change (B3) without its values; undoing it
        # would show and write them, so it is refused, not hidden.
        raise RevertRefused(403, "not_allowed",
                            "You can't open this item, so you can't undo changes to it.")
    _refuse_row(row)
    if row.target_kind == "blueprint_release":
        return await _plan_release(db, workspace, row)
    if row.target_kind == "workspace_operation":
        return await _plan_operation(db, workspace, row)
    return await _plan_direct(db, workspace, row)


async def latest_revert_row(db: AsyncSession, *, change_id: str, target_kind: str,
                            target_id: str) -> Optional[str]:
    """The newest row written as an undo of ``change_id``."""
    return (await db.execute(select(AutomationRevision.id).where(
        AutomationRevision.reverts_change_id == change_id,
        AutomationRevision.target_kind == target_kind,
        AutomationRevision.target_id == target_id,
    ).order_by(AutomationRevision.created_at.desc(), AutomationRevision.id.desc()).limit(1))).scalar_one_or_none()
