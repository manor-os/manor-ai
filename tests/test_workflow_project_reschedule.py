"""Rescheduling a scheduled Workflow project item: its rules, its job and its audit record.

Two unrelated item shapes run the same success path, so the operation is not
tied to one scenario's names or stages.
"""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from packages.core.models.audit import AuditLog
from packages.core.models.base import generate_ulid
from packages.core.models.scheduler import ScheduledJob
from packages.core.models.workflow import WorkflowProject
from packages.core.models.workspace import Workspace
from packages.core.services.workflow_project_service import create_workflow_project
from packages.core.services.workspace_app_view import normalize_app_view_config

NOW = datetime.now(UTC).replace(microsecond=0)
CAMPAIGN_START, CAMPAIGN_END = NOW - timedelta(days=1), NOW + timedelta(days=30)
DUE = NOW + timedelta(days=5)
LEAD = timedelta(hours=2)
PREPARE = DUE - LEAD

SCENARIOS = {
    # A campaign's post: bounds come from the parent campaign, the channel carries its window.
    "campaign_post": {
        "project_type": "campaign_post", "parent_type": "campaign",
        "channel": {"channel_id": "video-main", "account_id": "acct-a", "publication_window_seconds": 900},
    },
    # A generic newsletter issue: no parent, bounds are on the item itself.
    "newsletter_issue": {
        "project_type": "newsletter_issue", "parent_type": None,
        "channel": {"channel_id": "weekly-list", "account_id": "list-1", "publication_window_seconds": 3600},
    },
}


def _calendar_view(project_type: str, *, enabled: bool | None) -> dict:
    calendar = {"block": "calendar", "date_field": ["due_at"], "attention_stages": [], "collection_title": "Items"}
    if enabled is not None:
        calendar["reschedule"] = {"enabled": enabled}
    return {
        "data_sources": {"items": {
            "type": "workflow_projects", "project_type": project_type, "fields": [["due_at"]],
            "order": {"field": ["due_at"], "type": "datetime", "direction": "asc"},
            "producer_workflows": ["workflow_definition:item"],
        }},
        "components": [{
            "type": "data_view", "key": "schedule", "context": {"kind": "workspace"},
            "blocks": [
                {"key": "calendar", "type": "progress", "source": "items"},
                {"key": "rollup", "type": "project_rollup", "source": "items", "count_by_stage": True},
            ],
            "display": {"calendar": calendar},
        }],
    }


async def _owner(client, db_session, *, scenario: str = "campaign_post", enabled: bool | None = True,
                 gate_project_type: str | None = None):
    from tests.test_workflows import _auth, _create_workspace

    headers = await _auth(client, "reschedule_owner")
    workspace_id = await _create_workspace(client, headers, "Reschedule calendar")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    workspace = await db_session.get(Workspace, workspace_id)
    view = _calendar_view(gate_project_type or SCENARIOS[scenario]["project_type"], enabled=enabled)
    normalize_app_view_config(view)  # a view the gate would silently treat as disabled must fail here instead
    workspace.operating_model = {"app_view": view}
    await db_session.commit()
    return headers, me, workspace_id


async def _item(db_session, me, workspace_id, scenario: str, *, stage: str = "scheduled",
                channel: dict | None = None, due=DUE, prepare=PREPARE, extra: dict | None = None,
                parent_id: str | None = None) -> WorkflowProject:
    spec = SCENARIOS[scenario]
    state = {
        "channel": channel or spec["channel"], "due_at": due.isoformat(), "prepare_at": prepare.isoformat(),
        "publication_deadline_at": (due + timedelta(seconds=900)).isoformat(),
        **({"parent_project_id": parent_id} if parent_id else {}),
        **(extra or {}),
    }
    project = await create_workflow_project(
        db_session, entity_id=me["entity_id"], workspace_id=workspace_id, project_type=spec["project_type"],
        state=state, current_stage=stage, created_by=me["id"],
    )
    await db_session.flush()
    return project


async def _parent(db_session, me, workspace_id, scenario: str) -> str | None:
    if not SCENARIOS[scenario]["parent_type"]:
        return None
    parent = await create_workflow_project(
        db_session, entity_id=me["entity_id"], workspace_id=workspace_id,
        project_type=SCENARIOS[scenario]["parent_type"], state={"choices": {
            "start_at": CAMPAIGN_START.isoformat(), "end_at": CAMPAIGN_END.isoformat(),
        }}, current_stage="running", created_by=me["id"],
    )
    await db_session.flush()
    return parent.id


async def _bound_job(db_session, me, workspace_id, project: WorkflowProject) -> ScheduledJob:
    job = ScheduledJob(
        id=generate_ulid(), job_id=f"occ-{project.id}", entity_id=me["entity_id"], workspace_id=workspace_id,
        owner_project_id=project.id, name="Prepare item", schedule_kind="at", run_at=PREPARE.isoformat(),
        timezone="UTC", execution_type="workflow", execution_target={"workflow_id": generate_ulid()},
        enabled=True, next_run_at=PREPARE, user_id=me["id"],
    )
    db_session.add(job)
    await db_session.flush()
    return job


def _reschedule(client, headers, project_id: str, *, expected_revision: int, due_at: datetime):
    return client.post(
        f"/api/v1/workflow-projects/{project_id}/reschedule", headers=headers,
        json={"expected_revision": expected_revision, "due_at": due_at.isoformat()},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_reschedule_moves_the_item_its_deadline_and_its_job_and_audits_it(client, db_session, scenario):
    headers, me, workspace_id = await _owner(client, db_session, scenario=scenario)
    parent_id = await _parent(db_session, me, workspace_id, scenario)
    project = await _item(db_session, me, workspace_id, scenario, parent_id=parent_id)
    job = await _bound_job(db_session, me, workspace_id, project)
    await db_session.commit()
    new_due = DUE + timedelta(days=2)

    response = await _reschedule(client, headers, project.id, expected_revision=0, due_at=new_due)

    assert response.status_code == 200, response.text
    body = response.json()
    window = timedelta(seconds=SCENARIOS[scenario]["channel"]["publication_window_seconds"])
    assert body["project_id"] == project.id
    assert body["revision"] == 1
    assert datetime.fromisoformat(body["due_at"]) == new_due
    assert datetime.fromisoformat(body["prepare_at"]) == new_due - LEAD
    assert datetime.fromisoformat(body["publication_deadline_at"]) == new_due + window
    await db_session.refresh(job)
    assert datetime.fromisoformat(job.run_at) == new_due - LEAD
    assert job.next_run_at == new_due - LEAD
    await db_session.refresh(project)
    assert project.revision == 1
    audit = (await db_session.execute(select(AuditLog).where(
        AuditLog.action == "workflow_project.rescheduled", AuditLog.resource_id == project.id,
    ))).scalars().all()
    assert len(audit) == 1
    assert audit[0].user_id == me["id"]
    assert datetime.fromisoformat(audit[0].details["old_due_at"]) == DUE
    assert datetime.fromisoformat(audit[0].details["new_due_at"]) == new_due


@pytest.mark.asyncio
async def test_a_stale_revision_is_refused_and_nothing_moves(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session)
    project = await _item(db_session, me, workspace_id, "campaign_post")
    job = await _bound_job(db_session, me, workspace_id, project)
    await db_session.commit()

    response = await _reschedule(client, headers, project.id, expected_revision=3, due_at=DUE + timedelta(days=1))

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "stale_revision"
    await db_session.refresh(project)
    await db_session.refresh(job)
    assert project.revision == 0
    assert datetime.fromisoformat(project.state["due_at"]) == DUE
    assert datetime.fromisoformat(job.run_at) == PREPARE


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled, gate_type", [(False, None), (None, None), (True, "some_other_type")])
async def test_reschedule_is_refused_unless_this_calendar_enables_it_for_the_item_type(client, db_session, enabled, gate_type):
    headers, me, workspace_id = await _owner(client, db_session, enabled=enabled, gate_project_type=gate_type)
    project = await _item(db_session, me, workspace_id, "campaign_post")
    await db_session.commit()

    response = await _reschedule(client, headers, project.id, expected_revision=0, due_at=DUE + timedelta(days=1))

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "reschedule_disabled"
    await db_session.refresh(project)
    assert project.revision == 0


@pytest.mark.asyncio
async def test_a_time_before_the_campaign_start_is_allowed_when_its_lead_fits(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                              key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    # The campaign starts on the item's own day, so moving a day earlier leaves the campaign.
    parent = await db_session.get(WorkflowProject, child.state["parent_project_id"])
    parent.state = {**parent.state, "choices": {**parent.state["choices"], "start_at": CHILD_DUE.isoformat()}}
    await db_session.commit()
    new_due = CHILD_DUE - timedelta(days=1)

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=new_due)

    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["due_at"]) == new_due


@pytest.mark.asyncio
async def test_a_time_after_the_campaign_end_is_allowed_and_its_window_is_not_capped(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                              key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await db_session.commit()
    new_due = NOW + timedelta(days=35)  # the campaign ends 30 days from now

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=new_due)

    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["publication_deadline_at"]) == new_due + timedelta(seconds=1800)


@pytest.mark.asyncio
async def test_a_time_exactly_one_lead_from_now_is_refused_as_too_short(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session)
    project = await _item(db_session, me, workspace_id, "campaign_post")
    await db_session.commit()

    # The lead is LEAD: preparation would have to start now, which leaves no time to prepare.
    response = await _reschedule(client, headers, project.id, expected_revision=0, due_at=NOW + LEAD)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "preparation_too_short"


@pytest.mark.asyncio
async def test_a_scheduled_item_cannot_move_to_a_time_it_cannot_be_prepared_for(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session)
    project = await _item(db_session, me, workspace_id, "campaign_post")
    await db_session.commit()

    # Preparation needs LEAD before the new time, which is less than LEAD from now.
    response = await _reschedule(client, headers, project.id, expected_revision=0, due_at=NOW + LEAD / 2)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "preparation_too_short"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["publishing", "published", "held", "completed"])
async def test_an_item_that_is_already_publishing_or_done_cannot_move(client, db_session, stage):
    headers, me, workspace_id = await _owner(client, db_session)
    project = await _item(db_session, me, workspace_id, "campaign_post", stage=stage)
    await db_session.commit()

    response = await _reschedule(client, headers, project.id, expected_revision=0, due_at=DUE + timedelta(days=1))

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "not_reschedulable_at_stage"


@pytest.mark.asyncio
async def test_a_move_onto_the_same_channel_and_account_at_the_same_time_is_refused(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session)
    project = await _item(db_session, me, workspace_id, "campaign_post")
    await _item(db_session, me, workspace_id, "campaign_post", due=DUE + timedelta(days=3), prepare=PREPARE + timedelta(days=3))
    await db_session.commit()

    response = await _reschedule(client, headers, project.id, expected_revision=0, due_at=DUE + timedelta(days=3, minutes=5))

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "overlaps_other_occurrence"


@pytest.mark.asyncio
async def test_a_move_past_its_series_neighbour_is_refused(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session)
    other_channel = {"channel_id": "other", "account_id": "acct-b", "publication_window_seconds": 900}
    series = {"dependent_series_key": "launch-series"}
    await _item(db_session, me, workspace_id, "campaign_post", due=DUE, prepare=PREPARE, extra=series,
                channel=other_channel)
    middle = await _item(db_session, me, workspace_id, "campaign_post", due=DUE + timedelta(days=1),
                         prepare=PREPARE + timedelta(days=1), extra=series)
    await _item(db_session, me, workspace_id, "campaign_post", due=DUE + timedelta(days=2),
                prepare=PREPARE + timedelta(days=2), extra=series, channel=other_channel)
    await db_session.commit()

    # Still after the first installment, but after the third one: the order breaks.
    response = await _reschedule(client, headers, middle.id, expected_revision=0, due_at=DUE + timedelta(days=2, hours=1))

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "series_order_conflict"


@pytest.mark.asyncio
async def test_a_preparing_item_keeps_its_preparation_time_and_its_job(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session)
    project = await _item(db_session, me, workspace_id, "campaign_post", stage="leased")
    job = await _bound_job(db_session, me, workspace_id, project)
    await db_session.commit()

    # Its preparation started at PREPARE and keeps it: a due time before that start is refused.
    earlier = await _reschedule(client, headers, project.id, expected_revision=0, due_at=DUE - timedelta(days=1))
    assert earlier.status_code == 422, earlier.text
    assert earlier.json()["detail"]["code"] == "preparation_too_short"
    await db_session.refresh(job)
    assert datetime.fromisoformat(job.run_at) == PREPARE

    later = await _reschedule(client, headers, project.id, expected_revision=0, due_at=DUE + timedelta(days=1))
    assert later.status_code == 200, later.text
    assert datetime.fromisoformat(later.json()["prepare_at"]) == PREPARE
    await db_session.refresh(job)
    assert datetime.fromisoformat(job.run_at) == PREPARE


@pytest.mark.asyncio
async def test_a_prepared_item_moves_only_its_due_time_and_deadline(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session)
    project = await _item(db_session, me, workspace_id, "campaign_post", stage="ready")
    job = await _bound_job(db_session, me, workspace_id, project)
    await db_session.commit()
    new_due = DUE + timedelta(days=1)

    response = await _reschedule(client, headers, project.id, expected_revision=0, due_at=new_due)

    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["prepare_at"]) == PREPARE
    assert datetime.fromisoformat(response.json()["due_at"]) == new_due
    await db_session.refresh(job)
    assert datetime.fromisoformat(job.run_at) == PREPARE


CHILD_TYPE = "content_campaign_period"
CHILD_DUE = NOW + timedelta(days=10)
CHILD_LEAD = timedelta(minutes=95)
CAMPAIGN_DUES = [
    CHILD_DUE, CHILD_DUE + timedelta(days=2), CHILD_DUE + timedelta(days=5),
    CHILD_DUE + timedelta(days=2, minutes=30),  # right after the second, so a suggestion must step past both
]


async def _campaign_child(db_session, me, workspace_id, *, child_state: dict | None = None):
    """A campaign's child occurrence as a campaign writes it: due time and parent only, no schedule of its own.

    The campaign's own schedule gives each channel's occurrence its preparation time and the channel's window.
    """
    parent = await create_workflow_project(
        db_session, entity_id=me["entity_id"], workspace_id=workspace_id, project_type="content_campaign",
        state={
            "choices": {"end_at": (NOW + timedelta(days=30)).isoformat(), "channels": [
                {"channel_id": "youtube", "platform": "youtube", "publication_window_seconds": 1800},
                {"channel_id": "tiktok", "platform": "tiktok", "publication_window_seconds": 1800},
            ]},
            "confirmed_schedule": [
                {"channel_id": channel, "occurrences": [{
                    "key": due.isoformat(), "due_at": due.isoformat(),
                    "prepare_at": (due - CHILD_LEAD).isoformat(), "sequence_index": index,
                } for index, due in enumerate(CAMPAIGN_DUES)]}
                for channel in ("youtube", "tiktok")
            ],
        },
        current_stage="deployed", created_by=me["id"],
    )
    state = {
        "due_at": CHILD_DUE.isoformat(), "held_reason": None, "lease_parent": None,
        "parent_project_id": parent.id, "period_key": CHILD_DUE.isoformat(),
        "production_start_at": (CHILD_DUE - CHILD_LEAD).isoformat(), "title": "Spark",
        **(child_state or {}),
    }
    child = await create_workflow_project(
        db_session, entity_id=me["entity_id"], workspace_id=workspace_id, project_type=CHILD_TYPE,
        state=state, current_stage="scheduled", created_by=me["id"],
    )
    await db_session.flush()
    return child


async def _campaign_owned_job(db_session, me, workspace_id, child, *, run_at: datetime, key: str) -> ScheduledJob:
    """The one-time job a campaign deploys to start an occurrence: owned by the campaign, not the child."""
    job = ScheduledJob(
        id=generate_ulid(), job_id=f"campaign-{generate_ulid()}", entity_id=me["entity_id"], workspace_id=workspace_id,
        owner_project_id=child.state["parent_project_id"], idempotency_key=key, name="Produce occurrence",
        schedule_kind="at", run_at=run_at.isoformat(), timezone="UTC", execution_type="workflow",
        execution_target={"workflow_id": generate_ulid()}, enabled=True, next_run_at=run_at, user_id=me["id"],
    )
    db_session.add(job)
    await db_session.flush()
    return job


async def test_a_campaign_child_moves_later_using_its_campaigns_lead_and_window(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    job = await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                                    key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await db_session.commit()
    new_due = CHILD_DUE + timedelta(days=2)

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=new_due)

    assert response.status_code == 200, response.text
    body = response.json()
    assert datetime.fromisoformat(body["prepare_at"]) == new_due - CHILD_LEAD
    assert datetime.fromisoformat(body["publication_deadline_at"]) == new_due + timedelta(seconds=1800)
    await db_session.refresh(child)
    assert datetime.fromisoformat(child.state["prepare_at"]) == new_due - CHILD_LEAD
    await db_session.refresh(job)
    assert datetime.fromisoformat(job.run_at) == new_due - CHILD_LEAD


async def test_a_campaign_child_moves_earlier_when_its_preparation_still_fits(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    job = await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                                    key=f"campaign:tiktok:{CHILD_DUE.isoformat()}:produce")
    await db_session.commit()
    new_due = CHILD_DUE - timedelta(days=3)

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=new_due)

    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["prepare_at"]) == new_due - CHILD_LEAD
    assert datetime.fromisoformat(response.json()["due_at"]) == new_due
    await db_session.refresh(job)
    assert datetime.fromisoformat(job.run_at) == new_due - CHILD_LEAD


async def test_the_campaigns_job_for_another_occurrence_is_left_alone(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    other_key = CHILD_DUE + timedelta(days=1)
    decoy = await _campaign_owned_job(db_session, me, workspace_id, child, run_at=other_key - CHILD_LEAD,
                                      key=f"campaign:youtube:{other_key.isoformat()}:produce")
    job = await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                                    key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=CHILD_DUE + timedelta(days=2))

    assert response.status_code == 200, response.text
    await db_session.refresh(job)
    await db_session.refresh(decoy)
    assert datetime.fromisoformat(job.run_at) == CHILD_DUE + timedelta(days=2) - CHILD_LEAD
    assert datetime.fromisoformat(decoy.run_at) == other_key - CHILD_LEAD


async def test_a_campaign_child_moved_once_still_finds_its_job_when_the_job_stayed_at_the_old_time(client, db_session):
    """Items moved before the job was found have a job still at the time they started with; a second move must find it."""
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    job = await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                                    key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await db_session.commit()
    first_due = CHILD_DUE + timedelta(days=2)
    first = await _reschedule(client, headers, child.id, expected_revision=0, due_at=first_due)
    assert first.status_code == 200, first.text
    # The job is left at the time it started with, as a pre-fix move leaves it.
    job.run_at = (CHILD_DUE - CHILD_LEAD).isoformat()
    await db_session.commit()

    second_due = first_due + timedelta(minutes=5)
    second = await _reschedule(client, headers, child.id, expected_revision=1, due_at=second_due)

    assert second.status_code == 200, second.text
    assert second.json()["revision"] == 2
    await db_session.refresh(job)
    assert datetime.fromisoformat(job.run_at) == second_due - CHILD_LEAD


async def _untouched_sibling(db_session, me, workspace_id, parent_id: str, due: datetime) -> WorkflowProject:
    """Another occurrence of the campaign that nobody has moved: due time and parent only, as a campaign writes it."""
    return await create_workflow_project(
        db_session, entity_id=me["entity_id"], workspace_id=workspace_id, project_type=CHILD_TYPE,
        state={
            "due_at": due.isoformat(), "held_reason": None, "lease_parent": None, "parent_project_id": parent_id,
            "period_key": due.isoformat(), "production_start_at": (due - CHILD_LEAD).isoformat(), "title": "Sibling",
        },
        current_stage="scheduled", created_by=me["id"],
    )


async def test_a_move_onto_an_untouched_campaign_occurrence_is_refused_as_overlapping(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                              key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await _untouched_sibling(db_session, me, workspace_id, child.state["parent_project_id"], CAMPAIGN_DUES[1])
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=CAMPAIGN_DUES[1])

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "overlaps_other_occurrence"
    # The conflicting post's window, and the nearest later time that clears it (the window ends at 30 minutes).
    assert datetime.fromisoformat(detail["vars"]["conflict_due_at"]) == CAMPAIGN_DUES[1]
    assert datetime.fromisoformat(detail["vars"]["conflict_publication_deadline_at"]) == CAMPAIGN_DUES[1] + timedelta(seconds=1800)
    assert datetime.fromisoformat(detail["vars"]["suggested_due_at"]) == CAMPAIGN_DUES[1] + timedelta(seconds=1800)
    await db_session.refresh(child)
    assert child.revision == 0


async def test_an_overlap_suggestion_steps_past_every_busy_window_that_follows(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                              key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    parent_id = child.state["parent_project_id"]
    await _untouched_sibling(db_session, me, workspace_id, parent_id, CAMPAIGN_DUES[1])
    await _untouched_sibling(db_session, me, workspace_id, parent_id, CAMPAIGN_DUES[3])
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=CAMPAIGN_DUES[1])

    assert response.status_code == 422, response.text
    vars_ = response.json()["detail"]["vars"]
    # The first busy window is 2 days +0 to +30 min; the second is +30 to +60 min. Both are passed.
    assert datetime.fromisoformat(vars_["suggested_due_at"]) == CAMPAIGN_DUES[1] + timedelta(minutes=60)


async def test_a_too_close_move_suggests_the_earliest_time_its_lead_allows(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                              key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=NOW + timedelta(hours=1))

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "preparation_too_short"
    suggested = datetime.fromisoformat(detail["vars"]["suggested_due_at"])
    # The earliest time with the lead still ahead of now: after now plus the lead, to the minute.
    now = datetime.now(UTC)
    assert now + CHILD_LEAD - timedelta(minutes=2) <= suggested <= now + CHILD_LEAD + timedelta(minutes=2)
    assert suggested.second == 0 and suggested.microsecond == 0


async def test_availability_lists_the_other_busy_posts_of_this_channel_and_not_the_item(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    parent_id = child.state["parent_project_id"]
    second = await _untouched_sibling(db_session, me, workspace_id, parent_id, CAMPAIGN_DUES[1])
    third = await _untouched_sibling(db_session, me, workspace_id, parent_id, CAMPAIGN_DUES[2])
    await db_session.commit()

    response = await client.get(
        f"/api/v1/workflow-projects/{child.id}/reschedule-availability", headers=headers,
        params={"start": (CHILD_DUE + timedelta(hours=1)).isoformat(),
                "end": (CAMPAIGN_DUES[2] + timedelta(days=1)).isoformat()},
    )

    assert response.status_code == 200, response.text
    items = {item["project_id"]: item for item in response.json()}
    assert set(items) == {second.id, third.id}
    assert child.id not in items
    assert datetime.fromisoformat(items[second.id]["due_at"]) == CAMPAIGN_DUES[1]
    assert datetime.fromisoformat(items[second.id]["publication_deadline_at"]) == CAMPAIGN_DUES[1] + timedelta(seconds=1800)
    assert items[second.id]["label"] == "Sibling"


async def test_availability_only_lists_posts_whose_window_overlaps_the_range(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    parent_id = child.state["parent_project_id"]
    await _untouched_sibling(db_session, me, workspace_id, parent_id, CAMPAIGN_DUES[1])
    later = await _untouched_sibling(db_session, me, workspace_id, parent_id, CAMPAIGN_DUES[2])
    await db_session.commit()

    # The first post's window closes at 30 minutes past its time, before this range opens.
    response = await client.get(
        f"/api/v1/workflow-projects/{child.id}/reschedule-availability", headers=headers,
        params={"start": (CAMPAIGN_DUES[1] + timedelta(hours=1)).isoformat(),
                "end": (CAMPAIGN_DUES[2] + timedelta(hours=1)).isoformat()},
    )

    assert response.status_code == 200, response.text
    assert [item["project_id"] for item in response.json()] == [later.id]


async def test_a_child_moved_off_the_schedule_still_conflicts_with_its_channels_untouched_posts(client, db_session):
    """Once moved, a child is no longer in its campaign's schedule; its channel must still be known."""
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                              key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await db_session.commit()
    off_schedule = CHILD_DUE + timedelta(days=10)
    first = await _reschedule(client, headers, child.id, expected_revision=0, due_at=off_schedule)
    assert first.status_code == 200, first.text
    sibling = await _untouched_sibling(db_session, me, workspace_id, child.state["parent_project_id"], CAMPAIGN_DUES[2])
    await db_session.commit()

    availability = await client.get(
        f"/api/v1/workflow-projects/{child.id}/reschedule-availability", headers=headers,
        params={"start": (CAMPAIGN_DUES[2] - timedelta(days=1)).isoformat(),
                "end": (CAMPAIGN_DUES[2] + timedelta(days=1)).isoformat()},
    )
    assert availability.status_code == 200, availability.text
    assert [item["project_id"] for item in availability.json()] == [sibling.id]

    second = await _reschedule(client, headers, child.id, expected_revision=1, due_at=CAMPAIGN_DUES[2])

    assert second.status_code == 422, second.text
    assert second.json()["detail"]["code"] == "overlaps_other_occurrence"
    await db_session.refresh(child)
    assert child.revision == 1


async def test_a_child_with_only_its_original_time_on_record_finds_its_channels_by_that_time(client, db_session):
    """A child moved before its channels were kept has its original time; that still identifies its channels."""
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    off_schedule = CHILD_DUE + timedelta(days=10)
    child = await _campaign_child(db_session, me, workspace_id, child_state={
        "due_at": off_schedule.isoformat(),
        "prepare_at": (off_schedule - CHILD_LEAD).isoformat(),
        "publication_deadline_at": (off_schedule + timedelta(seconds=1800)).isoformat(),
        "occurrence_key": CHILD_DUE.isoformat(),
    })
    await _untouched_sibling(db_session, me, workspace_id, child.state["parent_project_id"], CAMPAIGN_DUES[2])
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=CAMPAIGN_DUES[2])

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "overlaps_other_occurrence"


async def test_availability_is_refused_when_the_calendar_does_not_offer_rescheduling(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, enabled=False, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await db_session.commit()

    response = await client.get(
        f"/api/v1/workflow-projects/{child.id}/reschedule-availability", headers=headers,
        params={"start": CAMPAIGN_DUES[0].isoformat(), "end": CAMPAIGN_DUES[2].isoformat()},
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "reschedule_disabled"


async def test_a_move_clear_of_an_untouched_campaign_occurrence_is_allowed(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await _campaign_owned_job(db_session, me, workspace_id, child, run_at=CHILD_DUE - CHILD_LEAD,
                              key=f"campaign:youtube:{CHILD_DUE.isoformat()}:produce")
    await _untouched_sibling(db_session, me, workspace_id, child.state["parent_project_id"], CAMPAIGN_DUES[2])
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=CAMPAIGN_DUES[1])

    assert response.status_code == 200, response.text


async def test_a_campaign_child_whose_trigger_is_missing_is_refused_before_anything_moves(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=CHILD_DUE + timedelta(days=2))

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "not_reschedulable_at_stage"
    await db_session.refresh(child)
    assert child.revision == 0
    assert datetime.fromisoformat(child.state["due_at"]) == CHILD_DUE


async def test_a_campaign_child_refused_when_its_preparation_cannot_fit_gives_a_coded_message(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id)
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=NOW + timedelta(hours=1))

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["detail"]["code"] == "preparation_too_short"
    assert body["detail"]["message"]
    await db_session.refresh(child)
    assert child.revision == 0


async def test_a_child_with_no_schedule_anywhere_is_refused_with_its_reason(client, db_session):
    headers, me, workspace_id = await _owner(client, db_session, gate_project_type=CHILD_TYPE)
    child = await _campaign_child(db_session, me, workspace_id, child_state={"parent_project_id": None})
    await db_session.commit()

    response = await _reschedule(client, headers, child.id, expected_revision=0, due_at=CHILD_DUE + timedelta(days=1))

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "not_reschedulable_at_stage"
    assert "campaign" in response.json()["detail"]["message"]


@pytest.mark.parametrize("reschedule, echoed", [
    ({"enabled": True}, {"enabled": True}),
    ({"enabled": False}, {"enabled": False}),
    (None, None),
])
def test_the_calendar_allowlist_accepts_reschedule_and_keeps_its_enabled_flag(reschedule, echoed):
    view = _calendar_view("campaign_post", enabled=None)
    if reschedule is not None:
        view["components"][0]["display"]["calendar"]["reschedule"] = reschedule
    calendar = normalize_app_view_config(view)["components"][0]["display"]["calendar"]
    assert calendar.get("reschedule") == echoed


def test_the_calendar_reschedule_setting_must_be_an_enabled_flag():
    view = _calendar_view("campaign_post", enabled=None)
    view["components"][0]["display"]["calendar"]["reschedule"] = {"enabled": "yes"}
    with pytest.raises(ValueError, match="display.calendar.reschedule"):
        normalize_app_view_config(view)
