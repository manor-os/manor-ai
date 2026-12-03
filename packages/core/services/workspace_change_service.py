"""Read a Workspace's configuration changes and its Blueprint releases (DevOps B).

The change log is ``automation_revisions`` (see packages/core/change_log.py).
A Workspace's history is its own rows plus rows of shared Flows, Agents and
Skills it runs. A Flow, Agent or Skill row shows its content only to someone
who may view that resource, wherever it is homed (managing the Workspace is
not enough); content is always cleaned of credentials on the way out, and a
Flow binding's variables and settings stay hidden from someone who may not
edit it, as in the bindings list.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.change_log import (
    HIDDEN, hide_credentials, hide_credentials_in_text, is_omitted, sanitize_side,
)
from packages.core.change_origin import CHANGE_SOURCES
from packages.core.models.automation_revision import AutomationRevision

TARGET_KINDS = (
    "workspace_operation", "workflow_definition", "workflow_binding", "skill", "agent",
    "scheduled_job", "goal", "agent_initiative", "blueprint_release", "governance_policy",
)
#: Shared resources a Workspace may run without being their home.
SHARED_RESOURCE_TYPES = {"workflow_definition": "workflow", "agent": "agent", "skill": "skill"}
#: What a Flow binding keeps that its list shows only to people who may edit it.
BINDING_PRIVATE_FIELDS = ("variables", "config")
#: Context ids a row without VIEW leaves out: they can point into other Workspaces.
HIDDEN_ROW_CONTEXT_KEYS = ("conversation_id", "task_id", "workflow_run_id")
MAX_LIMIT = 200
#: How far ``reverted_by`` follows undos of undos.
UNDO_CHAIN_DEPTH = 20

#: How a person reads each kind in a change summary.
TARGET_LABELS = {
    "workspace_operation": "the Workspace's settings",
    "workflow_definition": "a Flow",
    "workflow_binding": "a Flow's place in this Workspace",
    "skill": "a Skill",
    "agent": "an Agent",
    "scheduled_job": "a schedule",
    "goal": "a goal",
    "agent_initiative": "an initiative",
    "blueprint_release": "the Blueprint version",
    "governance_policy": "the risk limits and budget",
}
_VERBS = {"create": "Added", "update": "Changed", "delete": "Removed"}


class ChangeNotFound(LookupError):
    """No such change in this Workspace's history."""


@dataclass(frozen=True)
class ChangeFilters:
    since: Optional[datetime] = None
    until: Optional[datetime] = None
    target_kind: Optional[str] = None
    target_id: Optional[str] = None
    source: Optional[str] = None
    cursor: Optional[str] = None
    limit: int = 50
    include_content: bool = False


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def encode_cursor(row: AutomationRevision) -> str:
    """``"<UTC time>Z,<id>"`` as padding-free base64url: no ``+``, ``/`` or
    ``=``, so it survives a hand-built URL."""
    stamp = _aware(row.created_at).astimezone(timezone.utc).replace(tzinfo=None).isoformat() + "Z"
    return base64.urlsafe_b64encode(f"{stamp},{row.id}".encode()).decode().rstrip("=")


def decode_cursor(value: str) -> tuple[datetime, str]:
    try:
        text = str(value or "")
        plain = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode()
        stamp, _, row_id = plain.rpartition(",")
        if not stamp.endswith("Z") or not row_id:
            raise ValueError
        return _aware(datetime.fromisoformat(stamp)), row_id
    except (ValueError, binascii.Error):
        raise ValueError("This page link is not valid; list the changes again.") from None


async def shared_target_ids(db: AsyncSession, workspace: Any) -> dict[str, set[str]]:
    """Flows bound here, Agents deployed or mapped here, and their Skills."""
    from packages.core.models.skill import AgentSkillBinding
    from packages.core.models.workflow import WorkflowBinding
    from packages.core.models.workspace import AgentSubscription
    from packages.core.services.reusable_resource_locks import reusable_skill_ids_from_runtime_state

    workflows = set((await db.execute(select(WorkflowBinding.workflow_id).where(
        WorkflowBinding.workspace_id == workspace.id, WorkflowBinding.entity_id == workspace.entity_id,
    ))).scalars())
    agents = set((await db.execute(select(AgentSubscription.agent_id).where(
        AgentSubscription.workspace_id == workspace.id, AgentSubscription.status == "active",
    ))).scalars())
    model = workspace.operating_model if isinstance(getattr(workspace, "operating_model", None), dict) else {}
    agents |= {str(row.get("agent_id")) for row in model.get("agent_mappings") or []
               if isinstance(row, dict) and row.get("agent_id")}
    skills = reusable_skill_ids_from_runtime_state({"skill_bindings": model.get("skill_bindings")})
    if agents:
        skills |= set((await db.execute(select(AgentSkillBinding.skill_id).where(
            AgentSkillBinding.agent_id.in_(sorted(agents)), AgentSkillBinding.status == "active",
        ))).scalars())
    return {"workflow_definition": workflows, "agent": agents, "skill": skills}


async def scope_clause(db: AsyncSession, workspace: Any):
    shared = await shared_target_ids(db, workspace)
    clauses = [AutomationRevision.workspace_id == workspace.id]
    for kind, ids in shared.items():
        if ids:
            clauses.append(and_(AutomationRevision.target_kind == kind,
                                AutomationRevision.target_id.in_(sorted(ids))))
    return and_(AutomationRevision.entity_id == workspace.entity_id, or_(*clauses))


async def _gone_descriptors(db: AsyncSession, *, kind: str, resource_type: str, target_ids: set[str],
                            entity_id: str) -> dict[str, Any]:
    """Deleted resources whose latest delete row kept who owned them."""
    from packages.core.services import resource_access

    deletes = (await db.execute(select(AutomationRevision).where(
        AutomationRevision.target_kind == kind, AutomationRevision.target_id.in_(sorted(target_ids)),
        AutomationRevision.entity_id == entity_id, AutomationRevision.operation == "delete",
    ).order_by(AutomationRevision.revision.desc()))).scalars().all()
    found: dict[str, Any] = {}
    for row in deletes:
        before = row.before if isinstance(row.before, dict) else {}
        if row.target_id in found or not (before.get("visibility") or before.get("owner_user_id")):
            continue
        found[row.target_id] = resource_access.ResourceDescriptor(
            resource_type=resource_type, resource_id=row.target_id, entity_id=entity_id,
            owner_user_id=before.get("owner_user_id"),
            workspace_id=before.get("workspace_id", row.workspace_id),
            visibility=str(before.get("visibility") or resource_access.Visibility.ENTITY),
        )
    return found


async def _visible_content_ids(db: AsyncSession, rows: list[AutomationRevision], *, workspace: Any,
                               user_id: str, role: str | None) -> set[str]:
    """Change ids whose content this user may read.

    Every Flow, Agent and Skill row needs VIEW on that resource (R12), wherever
    it is homed: managing this Workspace does not open a private Skill homed in
    it. Other kinds are the Workspace's own settings, which managing it opens.
    """
    from packages.core.models.skill import Skill
    from packages.core.models.workflow import WorkflowDefinition
    from packages.core.models.workspace import Agent
    from packages.core.services import resource_access

    models = {"workflow_definition": WorkflowDefinition, "agent": Agent, "skill": Skill}
    visible = {row.id for row in rows if row.target_kind not in models}
    for kind, model in models.items():
        kind_rows = [row for row in rows if row.target_kind == kind]
        if not kind_rows:
            continue
        resource_type = SHARED_RESOURCE_TYPES[kind]
        targets = {row.target_id for row in kind_rows}
        found = (await db.execute(select(model).where(model.id.in_(sorted(targets))))).scalars().all()
        descriptors = {item.id: resource_access.ResourceDescriptor.from_row(item, resource_type) for item in found}
        # A resource that no longer exists is decided by the ownership its
        # delete row kept, when it kept any (delete rows keep content fields
        # today, so mostly it did not); else by the row's home: one homed here
        # was this Workspace's own, which its managers read; elsewhere, hidden.
        gone = targets - set(descriptors)
        if gone:
            descriptors |= await _gone_descriptors(db, kind=kind, resource_type=resource_type,
                                                   target_ids=gone, entity_id=workspace.entity_id)
        readable = await resource_access.readable_resource_ids(
            db, descriptors=list(descriptors.values()), entity_id=workspace.entity_id, user_id=user_id, role=role,
        ) if descriptors else set()
        visible |= {row.id for row in kind_rows if row.target_id in readable
                    or (row.target_id not in descriptors and row.workspace_id == workspace.id)}
    return visible


async def _binding_settings_visible(db: AsyncSession, rows: list[AutomationRevision], *, workspace: Any,
                                    user_id: str, role: str | None) -> set[str]:
    """Workspaces whose Flow bindings' variables and settings this user may read
    (``routers/workflows.py`` lists them only to people who may edit them)."""
    from packages.core.services.workspace_access import user_writable_workspace_ids

    homes = {row.workspace_id for row in rows if row.target_kind == "workflow_binding" and row.workspace_id}
    if not homes:
        return set()
    return await user_writable_workspace_ids(
        db, entity_id=workspace.entity_id, workspace_ids=homes, user_id=user_id, role=role,
    )


def _shown_side(row: AutomationRevision, side: Any, *, binding_settings_visible: bool) -> Any:
    if side is None:
        return None
    clean = sanitize_side(row.target_kind, side)
    if row.target_kind == "workflow_binding" and not binding_settings_visible and isinstance(clean, dict):
        clean = {key: HIDDEN if key in BINDING_PRIVATE_FIELDS else value for key, value in clean.items()}
    return clean


def default_summary(row: AutomationRevision) -> str:
    """A plain sentence for a change whose writer gave none (or whose own may
    name what the reader may not view)."""
    if row.target_kind == "blueprint_release":
        version = (row.after or {}).get("version") if isinstance(row.after, dict) else None
        if row.reverts_change_id:
            return "Undid a Blueprint update" + (f", back to version {version}" if version else "")
        return "Updated the Workspace from its Blueprint" + (f" to version {version}" if version else "")
    verb = _VERBS.get(row.operation or "update", "Changed")
    return f"{verb} {TARGET_LABELS.get(row.target_kind, 'a setting')}"


def _changed_fields(row: AutomationRevision) -> list[str]:
    sides = [side for side in (row.before, row.after) if isinstance(side, dict) and not is_omitted(side)]
    if not sides and isinstance(row.patch, dict):
        # Rows from before the change log kept only the new values.
        sides = [row.patch]
    return sorted({str(key) for side in sides for key in side})


def _shown_context(row: AutomationRevision, *, content_visible: bool) -> dict[str, Any]:
    context = hide_credentials(dict(row.context or {}))
    if not content_visible:
        # A hidden row drops where the change ran (a conversation, task or run,
        # maybe in another Workspace); install/update ids and the approving
        # person stay.
        context = {key: value for key, value in context.items() if key not in HIDDEN_ROW_CONTEXT_KEYS}
    return context


def change_to_dict(row: AutomationRevision, *, include_content: bool, content_visible: bool,
                   reverted_by: Optional[str] = None, binding_settings_visible: bool = True) -> dict[str, Any]:
    summary = hide_credentials_in_text(row.summary) if row.summary and content_visible else None
    item: dict[str, Any] = {
        "id": row.id, "target_kind": row.target_kind, "target_id": row.target_id,
        "revision": row.revision, "operation": row.operation or "update",
        "source": row.source, "summary": summary or default_summary(row),
        "actor": {"kind": row.changed_by_kind, "id": row.changed_by_id, "client": row.actor_client},
        "draft_id": row.draft_id, "reverts_change_id": row.reverts_change_id, "reverted_by": reverted_by,
        "context": _shown_context(row, content_visible=content_visible),
        "changed_fields": _changed_fields(row),
        "content_too_large": is_omitted(row.before) or is_omitted(row.after),
        "content_hidden": not content_visible,
        "created_at": row.created_at.isoformat(),
    }
    if include_content and content_visible:
        item["before"], item["after"] = (
            _shown_side(row, side, binding_settings_visible=binding_settings_visible)
            for side in (row.before, row.after)
        )
    return item


async def _reverted_by(db: AsyncSession, workspace: Any, ids: list[str]) -> dict[str, str]:
    """For each change undone now, the undo doing it: the latest undo of it
    that is not itself undone. An undone undo puts the change back in effect."""
    undos: dict[str, list[str]] = {}
    frontier, seen = list(ids), set()
    for _ in range(UNDO_CHAIN_DEPTH):
        frontier = [change_id for change_id in frontier if change_id not in seen]
        if not frontier:
            break
        seen.update(frontier)
        rows = (await db.execute(select(AutomationRevision.reverts_change_id, AutomationRevision.id).where(
            AutomationRevision.reverts_change_id.in_(frontier),
            AutomationRevision.entity_id == workspace.entity_id,
        ).order_by(AutomationRevision.created_at.desc(), AutomationRevision.id.desc()))).all()
        for reverted, by in rows:
            undos.setdefault(reverted, []).append(by)  # newest first
        frontier = [by for _reverted, by in rows]

    memo: dict[str, Optional[str]] = {}

    def undone_by(change_id: str, depth: int = 0) -> Optional[str]:
        if change_id not in memo:
            memo[change_id] = None  # a cycle (never written) reads as in effect
            if depth < UNDO_CHAIN_DEPTH:
                memo[change_id] = next((by for by in undos.get(change_id, ())
                                        if undone_by(by, depth + 1) is None), None)
        return memo[change_id]

    return {change_id: by for change_id in ids if (by := undone_by(change_id))}


async def history_complete_since(db: AsyncSession, workspace: Any) -> Optional[str]:
    """When this Workspace's full history starts: its first change logged with
    a source. Earlier changes may be missing, or listed from the old log
    without who, where or before/after.

    None means no change of this Workspace has been logged yet, so nothing
    says from when the history is whole. Deliberately no fallback to the
    later of the log's start and the Workspace's ``created_at``: the log's
    start is not stored, and finding the first sourced row anywhere scans the
    table (no index leads with ``created_at``); ``created_at`` alone would
    claim a whole history for a Workspace older than the log.
    """
    first = (await db.execute(select(func.min(AutomationRevision.created_at)).where(
        AutomationRevision.workspace_id == workspace.id, AutomationRevision.source.is_not(None),
    ))).scalar_one_or_none()
    return first.isoformat() if first else None


async def _items(db: AsyncSession, rows: list[AutomationRevision], *, workspace: Any, user_id: str,
                 role: str | None, include_content: bool) -> list[dict[str, Any]]:
    visible = await _visible_content_ids(db, rows, workspace=workspace, user_id=user_id, role=role)
    editable = await _binding_settings_visible(db, rows, workspace=workspace, user_id=user_id, role=role)
    reverted = await _reverted_by(db, workspace, [row.id for row in rows])
    return [
        change_to_dict(row, include_content=include_content, content_visible=row.id in visible,
                       reverted_by=reverted.get(row.id),
                       binding_settings_visible=row.workspace_id in editable)
        for row in rows
    ]


async def list_changes(db: AsyncSession, *, workspace: Any, user_id: str, role: str | None,
                       filters: ChangeFilters) -> dict[str, Any]:
    if filters.target_kind and filters.target_kind not in TARGET_KINDS:
        raise ValueError(f"target_kind must be one of {', '.join(TARGET_KINDS)}")
    if filters.source and filters.source not in CHANGE_SOURCES:
        raise ValueError(f"source must be one of {', '.join(CHANGE_SOURCES)}")
    limit = max(1, min(int(filters.limit or 50), MAX_LIMIT))
    query = select(AutomationRevision).where(await scope_clause(db, workspace))
    if filters.since:
        query = query.where(AutomationRevision.created_at >= _aware(filters.since))
    if filters.until:
        query = query.where(AutomationRevision.created_at < _aware(filters.until))
    if filters.target_kind:
        query = query.where(AutomationRevision.target_kind == filters.target_kind)
    if filters.target_id:
        query = query.where(AutomationRevision.target_id == filters.target_id)
    if filters.source:
        query = query.where(AutomationRevision.source == filters.source)
    if filters.cursor:
        stamp, row_id = decode_cursor(filters.cursor)
        query = query.where(or_(AutomationRevision.created_at < stamp,
                                and_(AutomationRevision.created_at == stamp, AutomationRevision.id < row_id)))
    rows = list((await db.execute(query.order_by(
        AutomationRevision.created_at.desc(), AutomationRevision.id.desc(),
    ).limit(limit + 1))).scalars())
    more, rows = len(rows) > limit, rows[:limit]
    return {
        "items": await _items(db, rows, workspace=workspace, user_id=user_id, role=role,
                              include_content=filters.include_content),
        "next_cursor": encode_cursor(rows[-1]) if more and rows else None,
        "history_complete_since": await history_complete_since(db, workspace),
    }


async def load_change(db: AsyncSession, *, workspace: Any, change_id: str) -> AutomationRevision:
    row = (await db.execute(select(AutomationRevision).where(
        AutomationRevision.id == change_id, await scope_clause(db, workspace),
    ))).scalar_one_or_none()
    if row is None:
        raise ChangeNotFound(change_id)
    return row


async def content_visible(db: AsyncSession, row: AutomationRevision, *, workspace: Any, user_id: str,
                          role: str | None) -> bool:
    """Whether this user may read every value of ``row``: VIEW on a Flow, Agent
    or Skill, and write access to a Flow binding's Workspace (its variables and
    settings). An undo shows and writes those values, so it needs the same."""
    if row.id not in await _visible_content_ids(db, [row], workspace=workspace, user_id=user_id, role=role):
        return False
    if row.target_kind == "workflow_binding" and row.workspace_id:
        editable = await _binding_settings_visible(db, [row], workspace=workspace, user_id=user_id, role=role)
        return row.workspace_id in editable
    return True


async def get_change(db: AsyncSession, *, workspace: Any, user_id: str, role: str | None,
                     change_id: str) -> dict[str, Any]:
    row = await load_change(db, workspace=workspace, change_id=change_id)
    return (await _items(db, [row], workspace=workspace, user_id=user_id, role=role, include_content=True))[0]


#: Where a drifted plan item sits in a Blueprint (other kinds: ``recipe``).
SECTION_BY_KIND = {
    "skill": "embedded", "agent": "embedded", "knowledge_pack": "embedded", "knowledge_document": "embedded",
    "governance": "policy", "runtime_requirements": "contract",
}
#: How a person reads each plan item kind in a drift message.
DRIFT_LABELS = {
    "skill": "Skill", "agent": "Agent", "workflow": "Flow", "goal": "goal", "scheduled_job": "schedule",
    "subscription": "service", "stat": "Stat", "workspace_configuration": "setting",
    "governance": "set of approval rules and risk limits", "knowledge_pack": "knowledge pack",
    "knowledge_document": "Knowledge document",
    "custom_field": "custom field", "runtime_requirements": "set of setup requirements",
}
#: Why there is nothing to compare with when the installed release is gone.
BASELINE_MISSING = ("Manor can't find the exact release this Workspace installed, so there is nothing to "
                    "compare it with.")


class DriftBaselineUnavailable(Exception):
    """The installed release can't be compared with; the message says why, in plain words."""


def drift_items(plan: dict) -> list[dict[str, Any]]:
    """The items of a plan of the installed release that differ from the
    Workspace now, in plain words (R15). Machine translations never count."""
    from packages.core.services.viewer_language import without_machine_translations

    items = []
    for item in plan.get("items") or []:
        current = without_machine_translations(item.get("current_content"))
        wanted = without_machine_translations(item.get("new_content"))
        if item.get("action") == "unchanged" and current == wanted:
            continue
        label = DRIFT_LABELS.get(item.get("kind"), "setting")
        if current is None:
            message = f"This {label} was removed after the release was installed."
        elif wanted is None:
            message = f"This {label} was added after the release was installed."
        else:
            message = f"This {label} was changed after the release was installed."
        items.append({"key": item.get("key"), "kind": item.get("kind"), "name": item.get("name"),
                      "action": item.get("action"), "section": SECTION_BY_KIND.get(item.get("kind"), "recipe"),
                      "message": message})
    return items


async def _release_time(db: AsyncSession, workspace: Any, record: dict) -> Optional[datetime]:
    """When the installed release was put in place: its fence (an undo's
    fence keeps the time of the release it put back), else the latest
    upgrade still in effect, else unknown."""
    from packages.core.blueprints.release_fence import fence_since
    from packages.core.models.blueprint_registry import WorkspaceBlueprintUpgrade

    since = fence_since(record)
    if since:
        try:
            return _aware(datetime.fromisoformat(since))
        except ValueError:
            pass
    return (await db.execute(select(func.max(WorkspaceBlueprintUpgrade.applied_at)).where(
        WorkspaceBlueprintUpgrade.workspace_id == workspace.id,
        WorkspaceBlueprintUpgrade.entity_id == workspace.entity_id,
        WorkspaceBlueprintUpgrade.reverted_at.is_(None),
    ))).scalar_one_or_none()


async def _changes_since(db: AsyncSession, workspace: Any, since: Optional[datetime], *, user_id: Optional[str],
                         role: Optional[str]) -> tuple[list[dict[str, Any]], bool]:
    """Who changed what after the release, newest first, and whether the list
    was cut at ``MAX_LIMIT``; installs and Blueprint updates are the release
    itself, not changes to it (R12). Listed like the change history: without
    content, a row the reader may not VIEW with the generic summary."""
    query = select(AutomationRevision).where(
        await scope_clause(db, workspace),
        AutomationRevision.source.is_not(None),
        AutomationRevision.source.not_in(("install", "blueprint_upgrade")),
        AutomationRevision.context["upgrade_id"].astext.is_(None),
        AutomationRevision.context["install_id"].astext.is_(None),
    )
    if since is not None:
        query = query.where(AutomationRevision.created_at >= since)
    rows = list((await db.execute(query.order_by(
        AutomationRevision.created_at.desc(), AutomationRevision.id.desc(),
    ).limit(MAX_LIMIT + 1))).scalars())
    truncated = len(rows) > MAX_LIMIT
    items = await _items(db, rows[:MAX_LIMIT], workspace=workspace, user_id=user_id, role=role,
                         include_content=False)
    return items, truncated


async def workspace_drift(db: AsyncSession, *, workspace: Any, user_id: Optional[str], role: Optional[str],
                          deep: bool, plan_installed: Callable[[], Awaitable[Optional[dict]]],
                          package_ref: Optional[str] = None) -> dict[str, Any]:
    """Has the Workspace moved away from the Blueprint release it installed?

    Fast path (R13): the release fence still matches (``fence_matches``), so
    nothing revisioned moved: ``in_sync`` without planning. Anything else
    (``deep``, no fence, a moved revision or an untrusted fence) asks
    ``plan_installed`` for a plan of that exact release against the Workspace
    (None when that release can't be found, ``DriftBaselineUnavailable`` when
    it can't be compared: ``baseline_unknown`` with a plain ``reason``)."""
    from packages.core.blueprints.freshness import BLUEPRINT_ID_KEY, installed_blueprint_record
    from packages.core.blueprints.registry import installed_release_version, package_releases
    from packages.core.blueprints.release_fence import fence_matches

    record = installed_blueprint_record(workspace.settings)
    result: dict[str, Any] = {"reason": None, "sections_changed": [], "items": []}
    if not record.get(BLUEPRINT_ID_KEY):
        result.update(status="not_from_blueprint", method="none")
    elif not deep and await fence_matches(db, workspace) is True:
        result.update(status="in_sync", method="fence")
    else:
        try:
            plan = await plan_installed()
        except DriftBaselineUnavailable as exc:
            plan, reason = None, str(exc)
        else:
            reason = BASELINE_MISSING
        if plan is None:
            result.update(status="baseline_unknown", method="plan", reason=reason)
        else:
            items = drift_items(plan)
            result.update(status="drifted" if items else "in_sync", method="plan", items=items,
                          sections_changed=sorted({item["section"] for item in items}))
        record = installed_blueprint_record(workspace.settings)
    from_blueprint = bool(record.get(BLUEPRINT_ID_KEY))
    releases = (await package_releases(db, package_ref)) if package_ref and from_blueprint else None
    since = await _release_time(db, workspace, record) if from_blueprint else None
    changes, truncated = (await _changes_since(db, workspace, since, user_id=user_id, role=role)
                          if from_blueprint else ([], False))
    return {
        "status": result.pop("status"), "method": result.pop("method"),
        "installed_version": installed_release_version(record) if from_blueprint else None,
        "latest_version": ((releases or {}).get("tags") or {}).get("latest"),
        **result,
        "since": since.isoformat() if since else None,
        "changes_since_release": changes,
        "changes_truncated": truncated,
        "history_complete_since": await history_complete_since(db, workspace),
    }


async def release_history(db: AsyncSession, *, workspace: Any, package_ref: Optional[str]) -> dict[str, Any]:
    """The listed releases of the Workspace's Blueprint and its upgrade history.

    ``can_revert`` / ``restore_point`` describe what ``POST …/blueprint/revert``
    would undo now (either upgrade protocol), as the upgrade preview reports it.
    """
    from packages.core.blueprints.freshness import installed_blueprint_record
    from packages.core.blueprints.reconfigure import _state
    from packages.core.blueprints.registry import installed_release_version, package_releases
    from packages.core.models.blueprint_registry import WorkspaceBlueprintUpgrade

    installed = installed_release_version(installed_blueprint_record(workspace.settings))
    releases = (await package_releases(db, package_ref)) if package_ref else None
    upgrades = (await db.execute(select(WorkspaceBlueprintUpgrade).where(
        WorkspaceBlueprintUpgrade.workspace_id == workspace.id,
        WorkspaceBlueprintUpgrade.entity_id == workspace.entity_id,
    ).order_by(
        WorkspaceBlueprintUpgrade.applied_at.desc(), WorkspaceBlueprintUpgrade.id.desc(),
    ).limit(MAX_LIMIT))).scalars().all()
    state = await _state(db, workspace)
    point = state.restore_point if state and isinstance(state.restore_point, dict) else None
    return {
        "package_ref": package_ref,
        "installed_version": installed,
        "tags": (releases or {}).get("tags") or {},
        "versions": [{**version, "is_installed": version["version"] == installed}
                     for version in (releases or {}).get("versions") or []],
        "history": [{
            "upgrade_id": row.id, "from_version": row.from_version, "to_version": row.to_version,
            "applied_by": row.applied_by, "applied_at": row.applied_at.isoformat(),
            "reverted_at": row.reverted_at.isoformat() if row.reverted_at else None,
        } for row in upgrades],
        "can_revert": bool(point),
        "restore_point": {
            "from_version": point.get("from_version"), "to_version": point.get("to_version"),
            "applied_at": point.get("applied_at") or point.get("upgraded_at"),
        } if point else None,
    }
