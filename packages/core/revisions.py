"""Execution-config revision bookkeeping (M11).

Every operator/system change to one of the revisioned execution-config
rows (``ScheduledJob`` / ``AgentInitiative`` / ``WorkflowBinding`` /
``WorkflowDefinition`` / ``Goal`` / ``Agent`` / ``Skill``) goes through
``bump_revision``: the integer ``revision`` column is incremented inside
the caller's transaction (so CAS checks see a consistent value), and an
append-only ``AutomationRevision`` audit row records what changed and
who caused it. The audit row is written in the same transaction
(``change_log.record_change``): if it fails, the mutation fails too.

``assert_revision`` is the optimistic-concurrency precheck used by the
M7 validator and the M10 apply path (``expected_revision`` CAS).
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from packages.core import change_log
from packages.core.change_origin import current_change_origin
from packages.core.models.automation_revision import AutomationRevision

# ORM table name → automation_revisions.target_kind discriminator.
TARGET_KIND_BY_TABLE: dict[str, str] = {
    "scheduled_jobs": "scheduled_job",
    "agent_initiatives": "agent_initiative",
    "workflow_bindings": "workflow_binding",
    "workflow_definitions": "workflow_definition",
    "goals": "goal",
    "agents": "agent",
    "skills": "skill",
}

# Fields whose value change alters what the agent/skill actually DOES.
# Everything else on those rows is presentation (name, display_name,
# description, avatar_url, tags, category, slug, is_public, version label)
# and must never move the revision — cosmetic churn would otherwise flood
# the audit trail and invalidate config-version attribution in the ledger.
AGENT_CONTENT_REVISION_FIELDS: frozenset[str] = frozenset(
    {"system_prompt", "config", "status"}
)
SKILL_CONTENT_REVISION_FIELDS: frozenset[str] = frozenset(
    {"system_prompt", "tools", "input_schema", "output_format", "config", "status"}
)
SCHEDULED_JOB_SCHEDULE_REVISION_FIELDS: frozenset[str] = frozenset(
    {
        "schedule_kind",
        "cron_expr",
        "every_seconds",
        "run_at",
        "timezone",
        "delete_after_run",
    }
)
SCHEDULED_JOB_CONTENT_REVISION_FIELDS: frozenset[str] = (
    SCHEDULED_JOB_SCHEDULE_REVISION_FIELDS
    | frozenset(
        {
            "job_type",
            "payload_message",
            "agent_id",
            "agent_initiative_id",
            "execution_type",
            "execution_target",
            "execution_script",
            "conversation_id",
            "default_delivery_mode",
            "goal_id",
            "goal_step_id",
            "enabled",
        }
    )
)
AGENT_INITIATIVE_CONTENT_REVISION_FIELDS: frozenset[str] = frozenset(
    {
        "agent_subscription_id",
        "workspace_id",
        "name",
        "instruction",
        "trigger_kind",
        "trigger_source",
        "trigger_config",
        "condition_config",
        "decision_policy",
        "delivery_policy",
        "interruption_policy",
        "status",
    }
)


def content_patch_for(
    row: Any,
    updates: dict,
    fields: frozenset[str],
    *,
    include_none: bool = False,
) -> dict:
    """Return the subset of ``updates`` that actually CHANGES a
    behavior-affecting field of ``row``.

    Same-value writes drop out (``getattr(row, key) != value``), so an
    idempotent re-install / no-op PATCH never bumps. Call this BEFORE the
    ``setattr`` loop that applies the update.
    """
    patch: dict = {}
    for key, value in updates.items():
        if key not in fields or (value is None and not include_none):
            continue
        if not hasattr(row, key):
            continue
        current = getattr(row, key)
        # ARRAY columns come back as list; normalize tuple/list comparison.
        if isinstance(current, (list, tuple)) and isinstance(value, (list, tuple)):
            if list(current) == list(value):
                continue
        elif current == value:
            continue
        patch[key] = value
    return patch


WORKFLOW_DEFINITION_CONTENT_FIELDS: frozenset[str] = frozenset({"steps", "name", "variables"})
WORKFLOW_BINDING_CONTENT_FIELDS: frozenset[str] = frozenset({
    "workflow_id", "workspace_id", "business_line", "name", "trigger_type",
    "trigger_config", "variables", "config", "enabled", "status",
})
GOAL_CONTENT_FIELDS: frozenset[str] = frozenset({
    "title", "metric_key", "target_value", "deadline", "period", "status", "stat_id",
    "measurement_source", "measurement_cadence",
})
CONTENT_FIELDS_BY_KIND: dict[str, frozenset[str]] = {
    "workflow_definition": WORKFLOW_DEFINITION_CONTENT_FIELDS,
    "workflow_binding": WORKFLOW_BINDING_CONTENT_FIELDS,
    "skill": SKILL_CONTENT_REVISION_FIELDS,
    "agent": AGENT_CONTENT_REVISION_FIELDS,
    "scheduled_job": SCHEDULED_JOB_CONTENT_REVISION_FIELDS,
    "agent_initiative": AGENT_INITIATIVE_CONTENT_REVISION_FIELDS,
    "goal": GOAL_CONTENT_FIELDS,
}


def row_values(row: Any, keys: Any) -> dict:
    """The row's current values for ``keys`` — read BEFORE the setattr loop."""
    return {key: getattr(row, key) for key in keys if hasattr(row, key)}


def content_change_for(
    row: Any, updates: dict, fields: frozenset[str], *, include_none: bool = False,
) -> tuple[dict, dict]:
    """``(before, after)`` of the behavior fields ``updates`` really changes."""
    after = content_patch_for(row, updates, fields, include_none=include_none)
    return row_values(row, after), dict(after)


def content_snapshot(row: Any, fields: frozenset[str] | None = None) -> dict:
    keys = fields if fields is not None else CONTENT_FIELDS_BY_KIND[target_kind_for(row)]
    return {key: getattr(row, key) for key in sorted(keys) if hasattr(row, key)}


_KIND_WORDS = {
    "scheduled_job": ("a", "schedule"), "agent_initiative": ("an", "initiative"), "workflow_binding": ("a", "flow"),
    "workflow_definition": ("a", "flow"), "goal": ("a", "goal"), "agent": ("an", "agent"), "skill": ("a", "skill"),
}


def row_label(row: Any) -> str:
    """How a change summary names a row: ``the flow “Intake”``, or ``a flow``
    when it has no name. Never its id."""
    article, word = _KIND_WORDS[target_kind_for(row)]
    name = str(getattr(row, "name", None) or getattr(row, "title", None) or "").strip()
    return f"the {word} “{name}”" if name else f"{article} {word}"


class StaleRevisionError(Exception):
    """The row's revision no longer matches the expected one (CAS miss)."""

    def __init__(self, *, target_kind: str, target_id: str, expected: int, actual: int):
        self.target_kind = target_kind
        self.target_id = target_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"{target_kind} {target_id}: expected revision {expected}, "
            f"row is at {actual}"
        )


def target_kind_for(row: Any) -> str:
    """Infer the audit ``target_kind`` from the ORM row's table name."""
    table_name = getattr(getattr(row, "__table__", None), "name", None)
    kind = TARGET_KIND_BY_TABLE.get(str(table_name))
    if kind is None:
        raise ValueError(
            f"row of table {table_name!r} is not revisioned; expected one of "
            f"{sorted(TARGET_KIND_BY_TABLE)}"
        )
    return kind


async def assert_revision(row: Any, expected: Optional[int]) -> None:
    """Raise ``StaleRevisionError`` when the row's revision differs from
    ``expected``. ``expected=None`` skips the check (no CAS requested)."""
    if expected is None:
        return
    actual = int(getattr(row, "revision", 1) or 1)
    if actual != int(expected):
        raise StaleRevisionError(
            target_kind=target_kind_for(row),
            target_id=str(getattr(row, "id", "?")),
            expected=int(expected),
            actual=actual,
        )


# Callers pass ``TaskActor`` kinds as ``changed_by_kind``; the change log
# knows only user / agent / system (``change_origin.ACTOR_KINDS``).
TASK_ACTOR_CHANGE_KINDS: dict[str, str] = {
    "manor": "agent",  # the Manor master agent acting for the Workspace
    "supervisor": "agent",
    "client": "user",
}


def _logged_max(target_kind: str, target_id: str):
    return (
        select(func.coalesce(func.max(AutomationRevision.revision), 0))
        .where(AutomationRevision.target_kind == target_kind, AutomationRevision.target_id == target_id)
        .scalar_subquery()
    )


def _next_revision(model: Any, target_kind: str, row: Any, step: int):
    # max(revision + step, every logged revision + 1)
    return func.greatest(model.revision + step, _logged_max(target_kind, str(row.id)) + 1)


async def _move_revision(db: AsyncSession, row: Any, target_kind: str, *, step: int) -> int:
    """Move ``row.revision`` up by ``step`` and above every logged revision
    of the row, in one ``UPDATE … RETURNING``, and sync the ORM row.

    The log can be ahead of the row: writes before the change log bumped an
    in-memory value and dropped failed audit inserts, and a row re-created
    with a removed row's id starts again at 1.
    """
    model = type(row)
    moved = int((await db.execute(
        update(model)
        .where(model.id == row.id)
        .values(revision=_next_revision(model, target_kind, row, step))
        .returning(model.revision)
        .execution_options(synchronize_session=False)
    )).scalar_one())
    set_committed_value(row, "revision", moved)
    return moved


async def bump_revision(
    db: AsyncSession,
    row: Any,
    *,
    patch: dict,
    before: Optional[dict],
    operation: str = "update",
    changed_by_kind: Optional[str] = None,
    changed_by_id: Optional[str] = None,
    causation_id: Optional[str] = None,
    summary: Optional[str] = None,
) -> int:
    """Increment ``row.revision`` in the database and append the change row.

    The increment is one ``UPDATE … RETURNING`` (two writers never get the
    same number) that also lands above every revision already logged for the
    row, and the ORM row is synced to it, so ``assert_revision`` and
    responses read the stored value. Both commit or roll back with the
    caller's transaction. ``before`` holds the old values of ``patch``'s
    fields and must have exactly ``patch``'s keys: the change row keeps the
    keys whose values differ, so a key on one side only is logged as a
    change to or from ``None``. ``None`` means unknown and the row cannot be
    reverted. An update that leaves every field as it was (machine
    translations aside) moves and logs nothing.
    Returns the row's revision.
    """
    target_kind = target_kind_for(row)
    await db.flush()
    if operation == "update" and before is not None and not any(
            change_log.update_sides(target_kind, before, patch)):
        return int(row.revision or 1)
    new_revision = await _move_revision(db, row, target_kind, step=1)
    # Callers pass "system" as a default (e.g. update_scheduled_job); that
    # must not hide the person or agent the change origin names.
    changed_by_kind = TASK_ACTOR_CHANGE_KINDS.get(changed_by_kind or "", changed_by_kind)
    actor = None
    if changed_by_id is not None or changed_by_kind not in (None, "system"):
        origin = current_change_origin()
        if changed_by_id is None and changed_by_kind == origin.actor_kind:
            # Only the kind was named, and it is the origin's: keep its actor.
            changed_by_id = origin.actor_id
        if changed_by_id is not None or changed_by_kind != "user":
            actor = (changed_by_kind or "system", changed_by_id)
        # A person nobody can name is not an actor: the origin's stands.
    await change_log.record_change(
        db, target_kind=target_kind, target_id=str(row.id),
        workspace_id=getattr(row, "workspace_id", None), entity_id=getattr(row, "entity_id", None),
        revision=new_revision, operation=operation, before=before, after=patch, patch=patch,
        summary=summary, causation_id=causation_id, actor=actor,
    )
    return new_revision


async def record_created(
    db: AsyncSession, row: Any, *, fields: frozenset[str] | None = None,
    summary: Optional[str] = None, causation_id: Optional[str] = None,
):
    """A new revisioned row: before NULL, after its content fields. A row
    re-created with a logged id starts above that history."""
    target_kind = target_kind_for(row)
    await db.flush()
    revision = await _move_revision(db, row, target_kind, step=0)
    return await change_log.record_change(
        db, target_kind=target_kind, target_id=str(row.id),
        workspace_id=getattr(row, "workspace_id", None), entity_id=getattr(row, "entity_id", None),
        revision=revision, operation="create",
        before=None, after=content_snapshot(row, fields), summary=summary, causation_id=causation_id,
    )


async def record_deleted(
    db: AsyncSession, row: Any, *, fields: frozenset[str] | None = None,
    summary: Optional[str] = None, causation_id: Optional[str] = None,
):
    """A revisioned row about to be deleted: call before ``db.delete(row)``."""
    target_kind = target_kind_for(row)
    model = type(row)
    await db.flush()
    revision = int((await db.execute(
        select(_next_revision(model, target_kind, row, 1)).where(model.id == row.id)
    )).scalar_one())
    return await change_log.record_change(
        db, target_kind=target_kind, target_id=str(row.id),
        workspace_id=getattr(row, "workspace_id", None), entity_id=getattr(row, "entity_id", None),
        revision=revision, operation="delete",
        before=content_snapshot(row, fields), after=None, summary=summary, causation_id=causation_id,
    )
