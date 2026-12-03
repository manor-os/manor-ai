"""The Workspace change log: one append-only ``automation_revisions`` row per
configuration change, written in the writer's own transaction.

Cleaning (R12): credentials and machine translations never enter a row, and a
revert never writes them back. A changed credential shows as a changed field
with a marker in its place (``change_log_secrets``). ``update`` rows keep only
the fields that changed; a side over ``MAX_SIDE_BYTES`` becomes a digest and
the row cannot be reverted.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.change_log_secrets import (  # noqa: F401 — readers of the log import the markers from here
    CREDENTIAL_UPDATED, HIDDEN, HIDDEN_TEXT, contains_hidden, hide_credentials, hide_credentials_in_text,
)
from packages.core.change_origin import (
    ACTOR_KINDS, CHANGE_SOURCES, ChangeOrigin, current_change_origin, current_reverting_change,
)
from packages.core.models.automation_revision import AutomationRevision
from packages.core.models.base import generate_ulid

OPERATIONS = ("create", "update", "delete")
MAX_SIDE_BYTES = 256 * 1024
# Credentials these kinds keep beside their settings. They leave the row
# entirely, so a revert keeps whatever is stored; replacing one is logged as a
# pseudo-field (``_credential_marks``).
SKILL_SECRET_CONFIG_KEYS = ("env_var_values", "credentials_configured")
BINDING_SECRET_TRIGGER_KEYS = ("webhook_token",)
OMITTED_KEY = "_omitted"


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    return str(value)


def _comparable(target_kind: str, value: Any) -> Any:
    """A side without what is never a person's edit; other credentials are
    still in place, so a replaced one compares as changed."""
    from packages.core.services.viewer_language import without_machine_translations

    if value is None:
        return None
    clean = without_machine_translations(json_safe(value))
    if target_kind == "skill" and isinstance(clean, dict) and isinstance(clean.get("config"), dict):
        clean["config"] = {
            key: item for key, item in clean["config"].items() if key not in SKILL_SECRET_CONFIG_KEYS
        }
    if (
        target_kind == "workflow_binding" and isinstance(clean, dict)
        and isinstance(clean.get("trigger_config"), dict)
    ):
        # A webhook binding's token is its inbound URL's secret.
        clean["trigger_config"] = {
            key: item for key, item in clean["trigger_config"].items() if key not in BINDING_SECRET_TRIGGER_KEYS
        }
    return clean


def sanitize_side(target_kind: str, value: Any) -> Any:
    """What a row may keep of one side of a change."""
    return hide_credentials(_comparable(target_kind, value))


def _credential_marks(target_kind: str, before: Any, after: Any) -> dict[str, str]:
    """Pseudo-fields for replaced credentials that left the sides entirely."""
    def held(side: Any, field: str, keys: tuple[str, ...]) -> dict:
        values = side.get(field) if isinstance(side, dict) else None
        return {key: values.get(key) for key in keys} if isinstance(values, dict) else {}

    if target_kind == "skill":
        old, new = (held(side, "config", SKILL_SECRET_CONFIG_KEYS) for side in (before, after))
        return {"credentials": CREDENTIAL_UPDATED} if old and new and old != new else {}
    if target_kind == "workflow_binding":
        old, new = (held(side, "trigger_config", BINDING_SECRET_TRIGGER_KEYS).get("webhook_token")
                    for side in (before, after))
        # The inbound URL changed or stopped. A first token comes with its trigger.
        return {"webhook_token": CREDENTIAL_UPDATED} if old and old != new else {}
    return {}


def changed_only(before: Any, after: Any) -> tuple[Any, Any]:
    if not isinstance(before, dict) or not isinstance(after, dict):
        return before, after
    changed = [key for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]
    return {key: before.get(key) for key in changed}, {key: after.get(key) for key in changed}


def update_sides(target_kind: str, before: Any, after: Any) -> tuple[Any, Any]:
    """The sides an ``update`` row keeps: the fields that really changed. Both
    empty: nothing did. A replaced credential keeps its field, with the same
    marker on both sides."""
    old, new = changed_only(_comparable(target_kind, before), _comparable(target_kind, after))
    if isinstance(old, dict) and isinstance(old.get("operating_model"), dict) and isinstance(
            new.get("operating_model"), dict):
        old["operating_model"], new["operating_model"] = changed_only(old["operating_model"], new["operating_model"])
    old, new = hide_credentials(old), hide_credentials(new)
    marks = _credential_marks(target_kind, before, after)
    if marks:
        old, new = {**old, **dict.fromkeys(marks)}, {**new, **marks}
    return old, new


def _capped(value: Any) -> Any:
    if value is None:
        return None
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) <= MAX_SIDE_BYTES:
        return value
    return {OMITTED_KEY: "too_large", "sha256": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded)}


def is_omitted(side: Any) -> bool:
    return isinstance(side, dict) and OMITTED_KEY in side


def build_change_row(
    *, target_kind: str, target_id: str, workspace_id: str | None, entity_id: str | None,
    revision: int, operation: str, before: Any, after: Any, summary: str | None = None,
    draft_id: str | None = None, reverts_change_id: str | None = None,
    causation_id: str | None = None, patch: dict | None = None,
    origin: ChangeOrigin | None = None, source: str | None = None,
    actor: tuple[str, str | None] | None = None,
) -> AutomationRevision:
    """The row ``record_change`` writes; callers without a ``db`` (a sync
    helper holding an ORM row) ``object_session(row).add()`` it themselves."""
    if operation not in OPERATIONS:
        raise ValueError(f"unknown change operation {operation!r}")
    origin = origin or current_change_origin()
    context = dict(origin.context)
    inherited_draft = context.pop("draft_id", None)
    resolved_source = source or origin.source
    if resolved_source not in CHANGE_SOURCES:
        raise ValueError(f"unknown change source {resolved_source!r}")
    actor_kind, actor_id = actor if actor is not None else (origin.actor_kind, origin.actor_id)
    if actor_kind not in ACTOR_KINDS:
        raise ValueError(f"unknown actor kind {actor_kind!r}")
    if operation == "update":
        before, after = update_sides(target_kind, before, after)
    else:
        before, after = sanitize_side(target_kind, before), sanitize_side(target_kind, after)
    reverting = current_reverting_change()
    if reverts_change_id is None and reverting is not None and (
        reverting.target_kind, reverting.target_id,
    ) == (target_kind, str(target_id)):
        reverts_change_id = reverting.change_id
    return AutomationRevision(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id,
        target_kind=target_kind, target_id=str(target_id), revision=int(revision),
        patch=sanitize_side(target_kind, patch) or None,
        changed_by_kind=actor_kind, changed_by_id=actor_id, causation_id=causation_id,
        operation=operation, before=_capped(before), after=_capped(after),
        source=resolved_source, actor_client=origin.actor_client,
        draft_id=draft_id or inherited_draft, reverts_change_id=reverts_change_id,
        context=hide_credentials(context) or None,
        summary=hide_credentials_in_text(summary or "")[:300] or None,
    )


async def record_change(
    db: AsyncSession, *, target_kind: str, target_id: str, workspace_id: str | None,
    entity_id: str | None, revision: int, operation: str, before: Any, after: Any,
    summary: str | None = None, draft_id: str | None = None,
    reverts_change_id: str | None = None, causation_id: str | None = None,
    patch: dict | None = None, origin: ChangeOrigin | None = None,
    source: str | None = None, actor: tuple[str, str | None] | None = None,
) -> AutomationRevision:
    """Append one change row in the caller's transaction. A failure here
    fails the change: there is no savepoint and nothing is swallowed."""
    row = build_change_row(
        target_kind=target_kind, target_id=target_id, workspace_id=workspace_id,
        entity_id=entity_id, revision=revision, operation=operation, before=before, after=after,
        summary=summary, draft_id=draft_id, reverts_change_id=reverts_change_id,
        causation_id=causation_id, patch=patch, origin=origin, source=source, actor=actor,
    )
    db.add(row)
    await db.flush()
    return row


#: Keys of a Workspace operation change, the same as the draft diff (``_state_diff``).
OPERATION_STATE_KEYS = (
    "services", "goals", "rules", "automations", "evaluation", "knowledge_policy",
    "capability_bindings", "skill_bindings", "integration_scope", "channel_config",
    "processes", "strategist", "agent_mappings", "governance_policy", "budget_policy",
    "heartbeat_policy", "immediate_tasks", "workflow_attachments",
)
_MODEL_KEY_ALIASES = {"knowledge": "knowledge_policy", "governance": "governance_policy"}
#: How a person reads each key in a change summary.
OPERATION_KEY_LABELS = {
    "services": "services", "goals": "goals", "rules": "rules", "automations": "automations",
    "evaluation": "scorecard", "knowledge_policy": "knowledge settings",
    "capability_bindings": "tool access", "skill_bindings": "skills",
    "integration_scope": "integrations", "channel_config": "channels", "processes": "processes",
    "strategist": "planning", "agent_mappings": "agent assignments",
    "governance_policy": "risk limits", "budget_policy": "budget",
    "heartbeat_policy": "how often it works on its own", "immediate_tasks": "tasks",
    "workflow_attachments": "flows", "operating_model": "App page and other settings",
    "workspace_settings": "purpose and basic settings",
}
CHANGE_REVERT_EVENT_PREFIX = "change_revert:"


def operation_summary(keys: Any) -> str:
    labels = [OPERATION_KEY_LABELS.get(key, key) for key in sorted(keys)]
    if not labels:
        return "Changed the Workspace's settings"
    joined = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
    return f"Changed the Workspace's {joined}"


def operation_sides(before_model: Any, after_model: Any) -> tuple[dict, dict]:
    """Two ``operating_model`` dicts as change-log keys: projected keys by name,
    everything else (``app_view`` …) under ``operating_model``."""
    before_model = before_model if isinstance(before_model, dict) else {}
    after_model = after_model if isinstance(after_model, dict) else {}
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    extra_before: dict[str, Any] = {}
    extra_after: dict[str, Any] = {}
    for key in sorted(set(before_model) | set(after_model)):
        old, new = before_model.get(key), after_model.get(key)
        if old == new:
            continue
        name = _MODEL_KEY_ALIASES.get(key, key)
        if name in OPERATION_STATE_KEYS:
            before[name], after[name] = old, new
        else:
            extra_before[key], extra_after[key] = old, new
    if extra_before or extra_after:
        before["operating_model"], after["operating_model"] = extra_before, extra_after
    return before, after


async def record_operation_change(
    db: AsyncSession, workspace: Any, *, before: dict, after: dict, summary: str | None = None,
    draft_id: str | None = None, reverts_change_id: str | None = None,
    causation_id: str | None = None, source: str | None = None,
    actor: tuple[str, str | None] | None = None,
) -> AutomationRevision | None:
    """One ``workspace_operation`` row at the Workspace's current operation_revision.

    Call it after the caller moved ``operation_revision`` up, holding the
    Workspace row. When the log already holds that number (an older row
    for the same Workspace), the Workspace's revision moves above it first,
    so the row and the Workspace still name the same revision.
    """
    changed, landed = update_sides("workspace_operation", before, after)
    if not changed and not landed:
        return None
    revision = int(workspace.operation_revision or 0)
    logged = int((await db.execute(
        select(func.coalesce(func.max(AutomationRevision.revision), 0)).where(
            AutomationRevision.target_kind == "workspace_operation",
            AutomationRevision.target_id == str(workspace.id),
        )
    )).scalar_one())
    if logged >= revision:
        revision = logged + 1
        workspace.operation_revision = revision
    return await record_change(
        db, target_kind="workspace_operation", target_id=workspace.id, workspace_id=workspace.id,
        entity_id=workspace.entity_id, revision=revision,
        operation="update", before=before, after=after,
        summary=summary or operation_summary(landed), draft_id=draft_id,
        reverts_change_id=reverts_change_id, causation_id=causation_id, source=source, actor=actor,
    )
