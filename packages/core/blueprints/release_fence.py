"""The revision numbers a Workspace had when a Blueprint release was applied (R13).

Drift's fast path compares these numbers instead of re-planning: equal means
nothing revisioned changed since the release. Stored in ``settings._blueprint``.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from packages.core.blueprints.freshness import BLUEPRINT_ID_KEY, BLUEPRINT_SETTINGS_KEY

FENCE_KEY = "release_fence"


async def workspace_component_revisions(db, workspace) -> dict[str, int]:
    """``"<target_kind>:<id>" → revision`` for every revisioned row this
    Workspace owns or runs (bound Flows, deployed Agents and their Skills).

    The Workspace's own clocks (``scheduler_service.is_derived_clock``: its
    heartbeat, briefing, goal measurement and Stat schedules, Initiative
    drivers) are left out: they come and go with settings and lifecycle that
    have their own revisions, and are never part of a release."""
    from packages.core.models.agent_initiative import AgentInitiative
    from packages.core.models.goal import Goal
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.skill import AgentSkillBinding, Skill
    from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition
    from packages.core.models.workspace import Agent, AgentSubscription
    from packages.core.services.scheduler_service import is_derived_clock

    found: dict[str, int] = {}

    async def collect(model, kind: str, condition) -> None:
        for row_id, revision in (await db.execute(select(model.id, model.revision).where(condition))).all():
            found[f"{kind}:{row_id}"] = int(revision or 1)

    for model, kind in (
        (WorkflowDefinition, "workflow_definition"), (WorkflowBinding, "workflow_binding"),
        (Skill, "skill"), (Agent, "agent"), (Goal, "goal"), (AgentInitiative, "agent_initiative"),
    ):
        await collect(model, kind, (model.workspace_id == workspace.id) & (model.entity_id == workspace.entity_id))
    jobs = (await db.execute(select(
        ScheduledJob.id, ScheduledJob.revision, ScheduledJob.job_id, ScheduledJob.execution_type,
        ScheduledJob.execution_target, ScheduledJob.agent_initiative_id,
    ).where(ScheduledJob.workspace_id == workspace.id, ScheduledJob.entity_id == workspace.entity_id))).all()
    for job in jobs:
        if not is_derived_clock(SimpleNamespace(**job._mapping)):
            found[f"scheduled_job:{job.id}"] = int(job.revision or 1)
    bound = select(WorkflowBinding.workflow_id).where(WorkflowBinding.workspace_id == workspace.id)
    await collect(WorkflowDefinition, "workflow_definition", WorkflowDefinition.id.in_(bound))
    deployed = select(AgentSubscription.agent_id).where(
        AgentSubscription.workspace_id == workspace.id, AgentSubscription.status == "active",
    )
    await collect(Agent, "agent", Agent.id.in_(deployed))
    skills = select(AgentSkillBinding.skill_id).where(
        AgentSkillBinding.agent_id.in_(deployed), AgentSkillBinding.status == "active",
    )
    await collect(Skill, "skill", Skill.id.in_(skills))
    return dict(sorted(found.items()))


async def workspace_configuration_fingerprint(db, workspace) -> str:
    """One hash of what an update reads from the Workspace itself: approval
    rules and risk limits, operating model, heartbeat, kind, purpose and the
    settings a release can carry (``reconfigure._workspace_settings_snapshot``,
    the same reader as its change row). Governance has its own revision, and
    these fields can be written without moving ``operation_revision``, so
    their content is compared. Machine translations, lifecycle status and
    local bookkeeping settings (delivery links, caches) never count."""
    import hashlib
    import json

    from packages.core.blueprints.exporter import portable_setting_keys
    from packages.core.blueprints.reconfigure import _workspace_settings_snapshot
    from packages.core.change_log import json_safe
    from packages.core.services.viewer_language import without_machine_translations

    snapshot = await _workspace_settings_snapshot(db, workspace)
    snapshot.pop("operation_revision", None)
    carried = {f"settings.{key}" for key in portable_setting_keys(workspace.settings)}
    snapshot["workspace_settings"] = {
        key: value for key, value in snapshot["workspace_settings"].items()
        if key != "status" and (not key.startswith("settings.") or key in carried)
    }
    content = without_machine_translations(json_safe(snapshot))
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _release(record: dict, state) -> dict[str, Any]:
    """Which release a fence was written for, and the upgrade state it saw.

    An update outside the reviewed path (a legacy upgrade, adopting a team
    package, a backfill) moves the state's revision or the installed release
    without writing a fence; the fence then says nothing about this release."""
    from packages.core.blueprints.registry import installed_release_version

    return {
        "blueprint_id": record.get(BLUEPRINT_ID_KEY),
        "version": installed_release_version(record),
        "state_revision": int(state.revision) if state is not None and state.revision is not None else None,
    }


def fence_since(record: dict) -> str | None:
    """When the release this fence vouches for was put in place: ``since``
    (an undo keeps the time of the release it put back), else ``recorded_at``."""
    fence = record.get(FENCE_KEY) if isinstance(record, dict) else None
    if not isinstance(fence, dict):
        return None
    value = fence.get("since") or fence.get("recorded_at")
    return str(value) if value else None


def release_since(record: dict, state) -> str | None:
    """``fence_since`` when the fence still names the installed release and
    upgrade state, else None (an update outside the reviewed path moved it)."""
    fence = record.get(FENCE_KEY) if isinstance(record, dict) else None
    if not isinstance(fence, dict) or fence.get("release") != _release(record, state):
        return None
    return fence_since(record)


async def write_release_fence(db, workspace, *, since: str | None = None) -> dict[str, Any]:
    """Record the Workspace's revisions as the applied release's fence.
    ``since``: when that release was first put in place, if earlier (an undo)."""
    from packages.core.blueprints.reconfigure import _state

    await db.flush()
    record = (workspace.settings or {}).get(BLUEPRINT_SETTINGS_KEY) or {}
    fence = {
        "operation_revision": int(workspace.operation_revision or 0),
        "configuration": await workspace_configuration_fingerprint(db, workspace),
        "components": await workspace_component_revisions(db, workspace),
        "release": _release(record, await _state(db, workspace)),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        **({"since": since} if since else {}),
    }
    settings = deepcopy(workspace.settings or {})
    settings.setdefault(BLUEPRINT_SETTINGS_KEY, {})[FENCE_KEY] = fence
    workspace.settings = settings
    await db.flush()
    return fence


async def fence_matches(db, workspace) -> bool | None:
    """True when nothing revisioned moved since the release and the
    Workspace's own configuration is as it was; None without a fence. False
    also when the fence can't vouch for the installed release: it was written
    for another release or upgrade state, before it covered the configuration,
    or the upgrade baseline is gone (a legacy upgrade clears it)."""
    from packages.core.blueprints.reconfigure import _state

    record = (workspace.settings or {}).get(BLUEPRINT_SETTINGS_KEY) or {}
    fence = record.get(FENCE_KEY)
    if not isinstance(fence, dict):
        return None
    state = await _state(db, workspace)
    if state is None or not state.baseline or fence.get("release") != _release(record, state):
        return False
    if int(fence.get("operation_revision") or 0) != int(workspace.operation_revision or 0):
        return False
    if fence.get("configuration") != await workspace_configuration_fingerprint(db, workspace):
        return False
    return await workspace_component_revisions(db, workspace) == dict(fence.get("components") or {})
