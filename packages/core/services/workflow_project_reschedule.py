"""Move one scheduled Workflow project occurrence to a new due time.

A reschedule changes only the item's own times and the trigger of the
ScheduledJob it owns. No notification is sent: the person chose the new time
on the calendar, and the item's own run or publication reads it from state.

The rules come from the item's state, not from any one scenario. An item is
an occurrence when its state carries ``due_at``; its preparation lead and
publication window come from its own state (``prepare_at``,
``publication_deadline_at``, ``channel.publication_window_seconds``) or, when
it carries none, from its parent campaign's schedule. The only lead rule is
that the new time must leave its preparation lead after now. A time is not
limited to the campaign's dates. Overlap is refused for the same channel and
account at the same time, and series order is kept per
``dependent_series_key``.
"""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.task_actors import TaskActor
from packages.core.models.scheduler import ScheduledJob
from packages.core.models.workflow import WorkflowProject
from packages.core.models.workspace import Workspace
from packages.core.services.audit_service import log_action
from packages.core.services.workflow_project_service import (
    PROJECT_END_STAGES,
    WorkflowProjectConflict,
    WorkflowProjectNotFound,
    get_workflow_project,
    patch_workflow_project,
)

# Where an item is in its life. Only these three accept a new time; any other
# stage (publishing, published, held for review, completed, ended, ...) is closed.
BEFORE_PREPARATION_STAGES = frozenset({"pending", "scheduled"})
PREPARING_STAGES = frozenset({"leased"})
PREPARED_STAGES = frozenset({"ready"})

REJECTION_CODES = frozenset({
    "preparation_too_short", "not_reschedulable_at_stage",
    "overlaps_other_occurrence", "series_order_conflict",
})


class RescheduleRejected(ValueError):
    """A rule refuses the new time. ``code`` is one of REJECTION_CODES; ``message`` is for the customer."""

    def __init__(self, code: str, message: str, vars: dict | None = None):
        self.code = code
        self.message = message
        # Machine-readable details for the caller (times to show, a suggested time); sent under detail.vars.
        self.vars = dict(vars or {})
        super().__init__(message)


class WorkflowProjectRescheduleDisabled(PermissionError):
    """The Workspace's calendar does not offer rescheduling for this project type."""


def reschedule_enabled_for(workspace: Workspace | None, project_type: str) -> bool:
    """Whether the Workspace's app view calendar over this project type enables rescheduling.

    The gate is ``display.calendar.reschedule.enabled``. The calendar must read
    a project source of this type, so a calendar over other items cannot open it.
    """
    from packages.core.services.workspace_app_view import normalize_app_view_config

    model = workspace.operating_model if workspace is not None and isinstance(workspace.operating_model, dict) else {}
    try:
        config = normalize_app_view_config(model.get("app_view"))
    except ValueError:
        return False
    sources = config["data_sources"]
    for component in config["components"]:
        calendar = (component.get("display") or {}).get("calendar") or {}
        if (calendar.get("reschedule") or {}).get("enabled") is not True:
            continue
        block = next((item for item in component["blocks"] if item["key"] == calendar.get("block")), None)
        source = sources.get(block["source"]) if block else None
        if (source and source["type"] in {"workflow_projects", "related_projects"}
                and source.get("project_type") == project_type):
            return True
    return False


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _channel_key(state: dict) -> tuple[str, str | None] | None:
    channel = state.get("channel")
    if not isinstance(channel, dict) or not isinstance(channel.get("channel_id"), str):
        return None
    account = channel.get("account_id")
    return channel["channel_id"], account if isinstance(account, str) else None


def _publication_window(state: dict) -> timedelta | None:
    channel = state.get("channel")
    seconds = channel.get("publication_window_seconds") if isinstance(channel, dict) else None
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
        return timedelta(seconds=seconds)
    return None


async def _parent_project(db: AsyncSession, project: WorkflowProject) -> WorkflowProject | None:
    parent_id = (project.state or {}).get("parent_project_id") if isinstance(project.state, dict) else None
    if not isinstance(parent_id, str):
        return None
    return await db.scalar(select(WorkflowProject).where(
        WorkflowProject.id == parent_id,
        WorkflowProject.entity_id == project.entity_id,
        WorkflowProject.workspace_id == project.workspace_id,
    ))


async def _parent_occurrence_schedule(
    db: AsyncSession, project: WorkflowProject, due: datetime,
) -> tuple[timedelta | None, timedelta | None]:
    """The preparation lead and publication window the campaign's own schedule gives this occurrence.

    The campaign's ``confirmed_schedule`` lists each channel's occurrences with
    ``due_at`` and ``prepare_at``; the occurrence due at ``due`` gives the lead.
    The window is that channel's ``publication_window_seconds`` from the
    campaign's ``choices.channels``; the shortest one wins when several channels
    share the time. Either is None when the campaign does not give it.
    """
    parent = await _parent_project(db, project)
    if parent is None or not isinstance(parent.state, dict):
        return None, None
    leads, _channels, window = _campaign_occurrence(parent.state, due)
    return (min(leads) if leads else None), window


def _campaign_occurrence(parent_state: dict, due: datetime) -> tuple[list[timedelta], set[str], timedelta | None]:
    """The leads, channel ids and shortest publication window the campaign's own schedule gives the occurrence at ``due``.

    Several channels can share one occurrence; its window is the shortest of
    theirs, so no channel is promised more time than it has.
    """
    windows: dict[str, float] = {}
    choices = parent_state.get("choices")
    for channel in (choices.get("channels") if isinstance(choices, dict) else None) or []:
        if isinstance(channel, dict) and isinstance(channel.get("channel_id"), str):
            seconds = channel.get("publication_window_seconds")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
                windows[channel["channel_id"]] = seconds
    leads: list[timedelta] = []
    channels: set[str] = set()
    matched: list[float] = []
    for entry in parent_state.get("confirmed_schedule") or []:
        if not isinstance(entry, dict):
            continue
        for occurrence in entry.get("occurrences") or []:
            if not isinstance(occurrence, dict):
                continue
            occurrence_due = _parse_time(occurrence.get("due_at"))
            occurrence_prepare = _parse_time(occurrence.get("prepare_at"))
            if occurrence_due != due or occurrence_prepare is None:
                continue
            leads.append(occurrence_due - occurrence_prepare)
            channel_id = entry.get("channel_id")
            if isinstance(channel_id, str):
                channels.add(channel_id)
                if channel_id in windows:
                    matched.append(windows[channel_id])
    return leads, channels, (timedelta(seconds=min(matched)) if matched else None)


async def _sibling_occurrences(db: AsyncSession, project: WorkflowProject) -> list[WorkflowProject]:
    """Open items of the same type in the same campaign (or Workspace), excluding this one."""
    filters = [
        WorkflowProject.entity_id == project.entity_id,
        WorkflowProject.workspace_id == project.workspace_id,
        WorkflowProject.project_type == project.project_type,
        WorkflowProject.id != project.id,
        WorkflowProject.current_stage.notin_(PROJECT_END_STAGES),
    ]
    parent_id = (project.state or {}).get("parent_project_id")
    if isinstance(parent_id, str):
        filters.append(WorkflowProject.state["parent_project_id"].astext == parent_id)
    return list((await db.execute(select(WorkflowProject).where(*filters).order_by(WorkflowProject.id))).scalars())


def _claims(state: dict, parent_state: dict, due: datetime) -> set[tuple[str, str | None]]:
    """The channels (and accounts, when known) an occurrence publishes to.

    An item's own ``channel`` says so. A campaign child that has none keeps the
    channels it was given on its first move (``schedule_channels``). Before that,
    the campaign's schedule identifies it: at its original time, which a move
    does not change, and then at its current time.
    """
    key = _channel_key(state)
    if key is not None:
        return {key}
    stored = state.get(SCHEDULE_CHANNELS_STATE)
    if isinstance(stored, list) and stored:
        return {(channel_id, None) for channel_id in stored if isinstance(channel_id, str)}
    for when in (_parse_time(state.get(OCCURRENCE_KEY_STATE)), due):
        if when is not None:
            channels = _campaign_occurrence(parent_state, when)[1]
            if channels:
                return {(channel_id, None) for channel_id in channels}
    return set()


def _same_channel(mine: set[tuple[str, str | None]], theirs: set[tuple[str, str | None]]) -> bool:
    """Shared channel; an unknown account matches any account on that channel."""
    return any(
        channel == other_channel and (account is None or other_account is None or account == other_account)
        for channel, account in mine for other_channel, other_account in theirs
    )


def _slot_end(state: dict, parent_state: dict, due: datetime) -> datetime:
    """When an occurrence's publication window closes: its stored deadline, else its due time plus the
    window (its own or its campaign's). With no window known it blocks only its own instant."""
    stored = _parse_time(state.get("publication_deadline_at"))
    if stored is not None:
        return stored
    window = _publication_window(state) or _campaign_occurrence(parent_state, due)[2]
    return due if window is None else due + window


@dataclass(frozen=True)
class BusySlot:
    """Another occurrence that publishes to the same channel and account, and the window it holds."""

    project: WorkflowProject
    due: datetime
    end: datetime


def _busy_slots(siblings: list[WorkflowProject], parent_state: dict, mine: set[tuple[str, str | None]]) -> list[BusySlot]:
    slots = []
    for other in siblings:
        other_state = other.state if isinstance(other.state, dict) else {}
        other_due = _parse_time(other_state.get("due_at"))
        if other_due is None or not _same_channel(mine, _claims(other_state, parent_state, other_due)):
            continue
        slots.append(BusySlot(other, other_due, _slot_end(other_state, parent_state, other_due)))
    return sorted(slots, key=lambda slot: slot.due)


# How far ahead a suggested time is searched, and the step it moves by.
SUGGESTION_STEP = timedelta(minutes=5)
SUGGESTION_HORIZON = timedelta(days=7)


def _nearest_free_due(
    requested: datetime, window: timedelta, busy: list[BusySlot], fits_lead: Callable[[datetime], bool],
) -> datetime | None:
    """The nearest later time, in steps, that leaves the lead and overlaps no busy window within a week."""
    candidate = requested + SUGGESTION_STEP
    last = requested + SUGGESTION_HORIZON
    while candidate <= last:
        end = candidate + window
        if fits_lead(candidate) and not any(candidate < slot.end and slot.due < end for slot in busy):
            return candidate
        candidate += SUGGESTION_STEP
    return None


def _earliest_valid_due(now: datetime, *, before_preparation: bool, lead: timedelta, prepare: datetime) -> datetime:
    """The earliest time the lead rule accepts, to the minute: after now plus the lead, or after the preparation start."""
    next_minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    if before_preparation:
        return max(next_minute, (now + lead).replace(second=0, microsecond=0) + timedelta(minutes=1))
    return max(next_minute, prepare)


def _check_series_order(
    *, state: dict, old_due: datetime, due: datetime, siblings: list[WorkflowProject],
) -> None:
    series = state.get("dependent_series_key")
    if not isinstance(series, str) or not series:
        return
    dues = []
    for other in siblings:
        other_state = other.state if isinstance(other.state, dict) else {}
        if other_state.get("dependent_series_key") == series:
            other_due = _parse_time(other_state.get("due_at"))
            if other_due is not None:
                dues.append(other_due)
    before = [item for item in dues if item < old_due]
    after = [item for item in dues if item > old_due]
    if (before and due <= max(before)) or (after and due >= min(after)):
        raise RescheduleRejected(
            "series_order_conflict",
            "This would publish out of order with the rest of its series. Choose a time between its neighbours.",
        )


OCCURRENCE_KEY_STATE = "occurrence_key"
# The channel ids a campaign child publishes to, kept from its first move so later moves still find its channel.
SCHEDULE_CHANNELS_STATE = "schedule_channels"


async def _preparation_jobs(
    db: AsyncSession, *, project: WorkflowProject, entity_id: str, workspace_id: str,
) -> list[ScheduledJob]:
    """The unrun one-time jobs that start this item's preparation.

    An item's own jobs come first. A campaign child has none: its campaign owns
    the job that starts it, and that job's idempotency key names the occurrence.
    The key is the occurrence's original time, kept in ``occurrence_key`` (or the
    period key) so it still matches after the item has been moved. Run time is
    not used: it changes with each move.
    """
    state = project.state if isinstance(project.state, dict) else {}
    parent_id = state.get("parent_project_id") if isinstance(state.get("parent_project_id"), str) else None
    rows = list((await db.execute(select(ScheduledJob).where(
        ScheduledJob.entity_id == entity_id,
        ScheduledJob.workspace_id == workspace_id,
        ScheduledJob.owner_project_id.in_({project.id, parent_id} - {None}),
        ScheduledJob.schedule_kind == "at",
        ScheduledJob.last_run_at.is_(None),
    ).with_for_update())).scalars().all())
    own = [job for job in rows if job.owner_project_id == project.id]
    if own:
        return own
    # The current due time is not an identity: after a move it can name another occurrence's job.
    names = {str(value) for value in (state.get(OCCURRENCE_KEY_STATE), state.get("period_key")) if value}
    return [
        job for job in rows
        if job.owner_project_id == parent_id and any(name in (job.idempotency_key or "") for name in names)
    ]


async def reschedule_availability(
    db: AsyncSession,
    *,
    project_id: str,
    entity_id: str,
    workspace_id: str,
    start: datetime,
    end: datetime,
) -> list[dict[str, str]]:
    """The other occurrences on this item's channel and account that hold a window overlapping [start, end).

    Each is ``{project_id, due_at, publication_deadline_at, label}``. The item itself is never listed.
    Raises ``WorkflowProjectRescheduleDisabled`` when the calendar does not offer rescheduling.
    """
    project = await get_workflow_project(db, project_id=project_id, entity_id=entity_id, workspace_id=workspace_id)
    if not reschedule_enabled_for(await db.get(Workspace, workspace_id), project.project_type):
        raise WorkflowProjectRescheduleDisabled("rescheduling is not enabled for this calendar")
    state = project.state if isinstance(project.state, dict) else {}
    due = _parse_time(state.get("due_at"))
    if due is None:
        return []
    parent = await _parent_project(db, project)
    parent_state = parent.state if parent is not None and isinstance(parent.state, dict) else {}
    siblings = await _sibling_occurrences(db, project)
    busy = _busy_slots(siblings, parent_state, _claims(state, parent_state, due))
    return [
        {
            "project_id": slot.project.id,
            "due_at": _iso(slot.due),
            "publication_deadline_at": _iso(slot.end),
            "label": _occurrence_label(slot.project),
        }
        for slot in busy if slot.due < end and slot.end > start
    ]


def _occurrence_label(project: WorkflowProject) -> str:
    state = project.state if isinstance(project.state, dict) else {}
    title = state.get("title")
    return title.strip() if isinstance(title, str) and title.strip() else project.project_type.replace("_", " ").title()


async def reschedule_workflow_project(
    db: AsyncSession,
    *,
    project_id: str,
    entity_id: str,
    workspace_id: str,
    user_id: str,
    expected_revision: int,
    due_at: datetime,
    now: datetime | None = None,
) -> WorkflowProject:
    """Move one occurrence to ``due_at``, its job with it, in the caller's transaction.

    Raises ``WorkflowProjectNotFound``, ``WorkflowProjectRescheduleDisabled``,
    ``WorkflowProjectConflict`` (a stale ``expected_revision``) or
    ``RescheduleRejected`` (a rule refuses the time). Nothing is written before
    every rule passes. The caller commits.
    """
    if due_at.tzinfo is None:
        raise ValueError("due_at must include a timezone")
    now = (now or datetime.now(UTC)).astimezone(UTC)
    new_due = due_at.astimezone(UTC)

    # Lock the campaign before the item, so reschedules of its items run one at a time.
    preview = await get_workflow_project(db, project_id=project_id, entity_id=entity_id, workspace_id=workspace_id)
    parent_id = (preview.state or {}).get("parent_project_id")
    if isinstance(parent_id, str):
        await db.execute(select(WorkflowProject.id).where(
            WorkflowProject.id == parent_id, WorkflowProject.entity_id == entity_id,
            WorkflowProject.workspace_id == workspace_id,
        ).with_for_update())
    project = (await db.execute(select(WorkflowProject).where(
        WorkflowProject.id == project_id, WorkflowProject.entity_id == entity_id,
        WorkflowProject.workspace_id == workspace_id,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if project is None:
        raise WorkflowProjectNotFound(project_id)

    if not reschedule_enabled_for(await db.get(Workspace, workspace_id), project.project_type):
        raise WorkflowProjectRescheduleDisabled("rescheduling is not enabled for this calendar")
    if project.revision != expected_revision:
        raise WorkflowProjectConflict(
            f"Workflow project {project_id} revision is {project.revision}, expected {expected_revision}"
        )

    state = deepcopy(project.state or {})
    stage = project.current_stage
    if stage not in BEFORE_PREPARATION_STAGES | PREPARING_STAGES | PREPARED_STAGES:
        raise RescheduleRejected("not_reschedulable_at_stage", "This item has already been prepared or published and cannot be moved.")
    old_due = _parse_time(state.get("due_at"))
    old_prepare = _parse_time(state.get("prepare_at"))
    old_deadline = _parse_time(state.get("publication_deadline_at"))
    if old_due is None:
        raise RescheduleRejected("not_reschedulable_at_stage", "This item has no time that can be moved.")
    # A child occurrence may carry no schedule of its own: its campaign's schedule gives the lead and window.
    parent_lead, parent_window = None, None
    if old_prepare is None or _publication_window(state) is None:
        parent_lead, parent_window = await _parent_occurrence_schedule(db, project, old_due)
    if old_prepare is None:
        if parent_lead is None:
            raise RescheduleRejected(
                "not_reschedulable_at_stage",
                "This item's preparation time is not recorded, and its campaign has no schedule for it.",
            )
        old_prepare = old_due - parent_lead

    before = stage in BEFORE_PREPARATION_STAGES
    lead = old_due - old_prepare

    def too_short(message: str) -> RescheduleRejected:
        earliest = _earliest_valid_due(now, before_preparation=before, lead=lead, prepare=old_prepare)
        return RescheduleRejected("preparation_too_short", message, {"suggested_due_at": _iso(earliest)})

    def fits_lead(candidate: datetime) -> bool:
        return candidate - lead > now if before else candidate >= old_prepare and candidate > now

    # The lead rule: the new time must leave its preparation lead after now. Campaign dates do not limit it.
    if new_due <= now:
        raise too_short("That time has already passed. Choose a later time.")
    if before:
        new_prepare = new_due - lead
        if new_prepare <= now:
            raise too_short("There is not enough time left to prepare before that time. Choose a later time.")
    else:
        # Preparing or prepared items keep the preparation start they have. Their due time may not fall before
        # it, or the lead between them would turn negative and later moves would no longer be checked.
        if new_due < old_prepare:
            raise too_short("That time is before this item's preparation started. Choose a later time.")
        new_prepare = old_prepare

    window = _publication_window(state) or parent_window
    if window is None:
        if old_deadline is None:
            raise RescheduleRejected(
                "not_reschedulable_at_stage",
                "This item's publication window is not recorded, and its campaign does not give one.",
            )
        window = old_deadline - old_due
    new_deadline = new_due + window

    parent = await _parent_project(db, project)
    parent_state = parent.state if parent is not None and isinstance(parent.state, dict) else {}
    siblings = await _sibling_occurrences(db, project)
    mine = _claims(state, parent_state, old_due)
    busy = _busy_slots(siblings, parent_state, mine)
    conflict = next((slot for slot in busy if new_due < slot.end and slot.due < new_deadline), None)
    if conflict is not None:
        suggestion = _nearest_free_due(new_due, window, busy, fits_lead)
        raise RescheduleRejected(
            "overlaps_other_occurrence",
            "Another post on this account is already scheduled in that window. Choose a different time.",
            {
                "conflict_due_at": _iso(conflict.due),
                "conflict_publication_deadline_at": _iso(conflict.end),
                "suggested_due_at": _iso(suggestion) if suggestion else None,
            },
        )
    _check_series_order(state=state, old_due=old_due, due=new_due, siblings=siblings)

    if stage in BEFORE_PREPARATION_STAGES:
        jobs = await _preparation_jobs(db, project=project, entity_id=entity_id, workspace_id=workspace_id)
        if not jobs:
            # Moving the item without its trigger would leave preparation at the old time.
            raise RescheduleRejected(
                "not_reschedulable_at_stage",
                "Its preparation job could not be found, so the time was not changed. Contact support.",
            )
        from packages.core.services.scheduler_service import ScheduledJobMutationFactory

        for job in jobs:
            await ScheduledJobMutationFactory.apply(
                db, job, {"run_at": _iso(new_prepare)},
                changed_by_kind=TaskActor.USER.value, changed_by_id=user_id,
            )
    # Its channels are fixed at its first move: the campaign schedule no longer lists the item once it has moved.
    if mine and _channel_key(state) is None and SCHEDULE_CHANNELS_STATE not in state:
        state[SCHEDULE_CHANNELS_STATE] = sorted(channel_id for channel_id, _account in mine)
    # The first time the item is moved, its original time becomes its identity for finding its job later.
    state.setdefault(OCCURRENCE_KEY_STATE, _iso(old_due))
    # Recorded even when it came from the campaign, so the item carries its own schedule from now on.
    state["prepare_at"] = _iso(new_prepare)
    state["due_at"] = _iso(new_due)
    state["publication_deadline_at"] = _iso(new_deadline)

    updated = await patch_workflow_project(
        db, project_id=project.id, entity_id=entity_id, workspace_id=workspace_id,
        expected_revision=expected_revision, state=state,
    )
    await log_action(
        db, entity_id, "workflow_project.rescheduled", "workflow_project", project.id, user_id=user_id,
        details={
            "project_type": project.project_type,
            "stage": stage,
            "old_due_at": _iso(old_due),
            "new_due_at": _iso(new_due),
            "prepare_at": _iso(new_prepare),
            "publication_deadline_at": _iso(new_deadline),
            "revision": updated.revision,
        },
    )
    return updated
