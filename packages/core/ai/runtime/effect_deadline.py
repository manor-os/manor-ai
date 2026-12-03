"""Immutable Workflow deadlines for selected external Runtime actions."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from packages.core.ai.runtime.tool_effect_classification import RuntimeToolClassification, RuntimeToolEffect

_MAX_ACTION_KEYS = 64


def normalize_effect_project_guard(value: Any) -> dict[str, Any] | None:
    """Normalize the optional project fence frozen with an effect deadline."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"project_id", "allowed_stages", "state_matches"}:
        raise ValueError("workflow effect deadline project_guard must be an object")
    project_id = value.get("project_id")
    stages = value.get("allowed_stages")
    matches = value.get("state_matches", {})
    if not isinstance(project_id, str) or not 1 <= len(project_id.strip()) <= 200:
        raise ValueError("workflow effect deadline project_guard project_id is required")
    if (not isinstance(stages, list) or not 1 <= len(stages) <= 32
            or any(not isinstance(stage, str) or not 1 <= len(stage.strip()) <= 80 for stage in stages)):
        raise ValueError("workflow effect deadline project_guard allowed_stages must be a nonempty string array")
    if (not isinstance(matches, dict) or len(matches) > 32
            or any(not isinstance(key, str) or not 1 <= len(key) <= 300
                   or any(not part.strip() for part in key.split(".")) or value is None
                   for key, value in matches.items())):
        raise ValueError("workflow effect deadline project_guard state_matches must be an object")
    return {
        "project_id": project_id.strip(),
        "allowed_stages": list(dict.fromkeys(stage.strip() for stage in stages)),
        "state_matches": dict(matches),
    }


def normalize_effect_deadline(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("workflow effect deadline must be a timezone-aware ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("workflow effect deadline must be a timezone-aware ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("workflow effect deadline must be timezone-aware")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_effect_action_keys(values: Any) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple, set)):
        raise ValueError("workflow effect deadline action_keys must be a nonempty array")
    result = tuple(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))
    if not result or len(result) > _MAX_ACTION_KEYS or len(result) != len(values):
        raise ValueError("workflow effect deadline action_keys must be unique nonempty strings")
    return result


def workflow_effect_deadline_covers_action(action_key: str, action_keys: Iterable[str]) -> bool:
    declared_keys = set(action_keys)
    # ``chrome.browser.interact`` is the public Runtime action family for a
    # Workflow that must stop starting browser mutations. Specific Chrome
    # actions retain their stricter approval keys (for example a semantic
    # publish button is representational_communication.confirm), so matching
    # only the exact key would let a model omit or mislabel its intent and
    # bypass a declared deadline. Runtime excludes reads before this match.
    return action_key in declared_keys or (
        "chrome.browser.interact" in declared_keys
        and action_key.startswith("chrome.")
    )


def workflow_effect_deadline_expired(*, deadline_at: str | None, action_keys: Iterable[str] | None,
                                     classification: RuntimeToolClassification, now: datetime | None = None) -> bool:
    if not deadline_at or not action_keys or classification.effect is not RuntimeToolEffect.ACTION:
        return False
    action = classification.action
    if action is None or not workflow_effect_deadline_covers_action(action.action_key, action_keys):
        return False
    deadline = datetime.fromisoformat(deadline_at.replace("Z", "+00:00"))
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc) >= deadline.astimezone(timezone.utc)


async def workflow_effect_project_guard_blocked(*, guard: dict[str, Any] | None,
                                                action_keys: Iterable[str] | None,
                                                classification: RuntimeToolClassification,
                                                entity_id: str, workspace_id: str | None) -> str | None:
    """Re-read a frozen project before a guarded external effect.

    This deliberately runs immediately before provider I/O. It cannot undo an
    already-dispatched effect, but cancellation or an approval-payload change
    fences every later action in the run.
    """
    if guard is None or classification.effect is not RuntimeToolEffect.ACTION:
        return None
    action = classification.action
    if action is None or not action_keys or not workflow_effect_deadline_covers_action(action.action_key, action_keys):
        return None
    from packages.core.database import async_session
    from packages.core.models.workflow import WorkflowProject
    from sqlalchemy import select

    async with async_session() as db:
        project = await db.scalar(select(WorkflowProject).where(
            WorkflowProject.id == guard["project_id"],
            WorkflowProject.entity_id == entity_id,
            WorkflowProject.workspace_id == workspace_id,
        ).with_for_update())
        if project is None:
            return "workflow_effect_project_guard_missing"
        if project.current_stage in {"cancelled", "ended"}:
            return "workflow_effect_project_guard_cancelled"
        if project.current_stage not in guard["allowed_stages"]:
            return "workflow_effect_project_guard_stage_changed"
        value: Any = project.state or {}
        for path, expected in guard["state_matches"].items():
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if value != expected:
                return "workflow_effect_project_guard_state_changed"
            value = project.state or {}
    return None
