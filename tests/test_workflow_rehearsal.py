"""A rehearsal runs a Workspace's Workflows for real, keeps nothing, and judges only what ran for real."""
from __future__ import annotations

import asyncio
import inspect
import re

import pytest
from sqlalchemy import func, select

from packages.core.blueprints.workflow_patterns import RecordField, record_collection_flows
from packages.core.models.base import generate_ulid
from packages.core.models.workflow import WorkflowProject, WorkflowRun
from packages.core.models.workspace import Workspace
from packages.core.services import workflow_rehearsal
from packages.core.services.workflow_rehearsal import (
    FAILED, NOT_JUDGED, NOT_RUN, PASSED, RUN_FOR_REAL, STOOD_IN, RehearsalAbandoned, made_up_names,
    rehearse_workspace_workflows, sample_run_inputs, stand_in_result,
)
from packages.core.services.workflow_service import create_workflow, create_workflow_binding

DAY = {"type": "object", "properties": {"store": {"type": "string"}, "sales": {"type": "number"},
                                        "display": {"type": "object"}}}
ARTICLE = {"type": "object", "properties": {"title": {"type": "string"},
                                            "tone": {"type": "string", "enum": ["calm", "bold"]}}}


def _trigger(first: str, run_inputs: list[dict] | None = None) -> dict:
    return {"id": "start", "type": "trigger", "name": "Start", "next": [first],
            "config": {"run_inputs": run_inputs or []}}


def _end() -> dict:
    return {"id": "done", "type": "end", "name": "Done", "next": [], "config": {}}


def _read(project_type: str, schema: dict, nxt: str, **config) -> dict:
    return {"id": "read", "type": "workflow_project", "name": "Read the records", "next": [nxt],
            "config": {"operation": "list", "project_type": project_type, "state_schema": schema,
                       "schema_version": 1, "limit": 20, "output_var": "read", **config}}


async def _workspace(db) -> tuple[str, str, str]:
    entity_id, workspace_id, user_id = generate_ulid(), generate_ulid(), generate_ulid()
    db.add(Workspace(id=workspace_id, entity_id=entity_id, name="Rehearsed", status="active"))
    await db.flush()
    return entity_id, workspace_id, user_id


async def _flow(db, ids: tuple[str, str, str], name: str, steps: list[dict], *, bound: bool = True) -> str:
    entity_id, workspace_id, user_id = ids
    workflow = await create_workflow(db, entity_id, name, steps, created_by=user_id, workspace_id=workspace_id)
    if bound:
        await create_workflow_binding(db, entity_id, workflow.id, workspace_id=workspace_id, name=name)
    await db.flush()
    return workflow.id


async def _rehearse(db, ids: tuple[str, str, str], **kwargs) -> dict[str, workflow_rehearsal.FlowRehearsal]:
    entity_id, workspace_id, user_id = ids
    results = await rehearse_workspace_workflows(
        db, workspace_id=workspace_id, entity_id=entity_id, user_id=user_id, **kwargs)
    return {result.name: result for result in results}


async def _kept(db, workspace_id: str) -> tuple[int, int]:
    projects = await db.scalar(select(func.count()).select_from(WorkflowProject).where(
        WorkflowProject.workspace_id == workspace_id))
    runs = await db.scalar(select(func.count()).select_from(WorkflowRun).where(
        WorkflowRun.workspace_id == workspace_id))
    return int(projects or 0), int(runs or 0)


@pytest.mark.asyncio
async def test_a_shops_records_and_report_run_end_to_end_and_nothing_is_kept(db_session):
    """A form keeps the day's figures, the report reads them, the change and take-off forms open that record."""
    ids = await _workspace(db_session)
    collection = record_collection_flows(
        slug="store_day", item_type="store_day", item_word="day record", title_field="store",
        fields=[RecordField(key="store", label="Store", required=True),
                RecordField(key="sales", label="Sales", kind="number", required=True)])
    for flow in collection["workflows"]:
        await _flow(db_session, ids, flow["name"], flow["steps"])
    await _flow(db_session, ids, "Daily report", [
        _trigger("read"), _read("store_day", {"type": "object"}, "write", newest=True),
        {"id": "write", "type": "agent", "name": "Write the report", "next": ["done"],
         "config": {"prompt": "Report on {{read.projects}}"}},
        _end(),
    ])

    results = await _rehearse(db_session, ids)

    assert {name: result.outcome for name, result in results.items()} == {
        "Add a day record": PASSED, "Change a day record": PASSED, "Take a day record off": PASSED,
        "Daily report": PASSED,
    }, results
    assert results["Daily report"].stood_in == ("Write the report",)
    assert results["Change a day record"].stood_in == ("Change the day record",)
    assert await _kept(db_session, ids[1]) == (0, 0)


@pytest.mark.asyncio
async def test_a_step_set_up_wrong_fails_the_rehearsal_and_names_the_step(db_session):
    """Saving accepts a record whose form gives words where its schema keeps a number; only a run refuses it."""
    ids = await _workspace(db_session)
    await _flow(db_session, ids, "Add a day", [
        _trigger("save", [{"key": "store", "label": "Store", "type": "string", "required": True},
                          {"key": "sales", "label": "Sales", "type": "string", "required": True}]),
        {"id": "save", "type": "workflow_project", "name": "Save the day", "next": ["done"],
         "config": {"operation": "create", "project_type": "store_day", "schema_version": 1, "state_schema": DAY,
                    "current_stage": "active", "state": {"store": "{{store}}", "sales": "{{sales}}"}}},
        _end(),
    ])

    result = (await _rehearse(db_session, ids))["Add a day"]

    assert (result.outcome, result.step) == (FAILED, "Save the day"), result
    assert "sales" in result.reason
    assert "'Add a day' fails at its step 'Save the day' every time it runs" in result.finding()
    assert await _kept(db_session, ids[1]) == (0, 0)


@pytest.mark.asyncio
async def test_a_step_that_fails_on_a_made_up_value_is_not_a_failure(db_session):
    """An article's review: the draft and the approval are stood in for, so what they feed is not judged."""
    ids = await _workspace(db_session)
    await _flow(db_session, ids, "Write an article", [
        _trigger("draft", [{"key": "topic", "label": "Topic", "type": "string", "required": True}]),
        {"id": "draft", "type": "agent", "name": "Draft it", "next": ["review"],
         "config": {"prompt": "Write about {{topic}}"}},
        {"id": "review", "type": "wait", "name": "Review the draft", "next": ["keep"],
         "config": {"wait_type": "approval", "message": "Read {{draft.title}}"}},
        {"id": "keep", "type": "workflow_project", "name": "Keep the article", "next": ["done"],
         "config": {"operation": "create", "project_type": "article", "schema_version": 1, "state_schema": ARTICLE,
                    "current_stage": "approved", "state": {"title": "{{draft.title}}", "tone": "{{draft.tone}}"}}},
        _end(),
    ])

    result = (await _rehearse(db_session, ids))["Write an article"]

    # "Sample tone" is not one of the tones the article keeps; a model would have been asked for one.
    assert (result.outcome, result.step) == (NOT_JUDGED, "Keep the article"), result
    assert result.stood_in == ("Draft it", "Review the draft")
    assert await _kept(db_session, ids[1]) == (0, 0)


@pytest.mark.asyncio
async def test_a_form_that_needs_a_record_nothing_makes_is_not_run(db_session):
    ids = await _workspace(db_session)
    collection = record_collection_flows(
        slug="dish", item_type="dish", item_word="dish", title_field="name",
        fields=[RecordField(key="name", label="Name", required=True)])
    change = next(flow for flow in collection["workflows"] if flow["slug"] == "dish_edit")
    await _flow(db_session, ids, change["name"], change["steps"])

    result = (await _rehearse(db_session, ids))["Change a dish"]

    assert (result.outcome, result.reason) == (NOT_RUN, "it needs a dish record and none was made")


@pytest.mark.asyncio
async def test_a_rehearsal_out_of_time_is_abandoned(db_session, monkeypatch):
    ids = await _workspace(db_session)
    await _flow(db_session, ids, "Slow", [_trigger("done"), _end()])

    async def never(self, run_id):
        await asyncio.sleep(30)

    monkeypatch.setattr(workflow_rehearsal._RehearsalRunner, "_run_claimed", never)
    with pytest.raises(RehearsalAbandoned, match="Slow"):
        await _rehearse(db_session, ids, budget_seconds=0.2)


def test_a_file_input_is_made_up_and_what_reads_it_is_not_judged():
    class Flow:
        variables: dict = {}
        steps = [_trigger("save", [
            {"key": "name", "label": "Name", "type": "string", "required": True},
            {"key": "photo", "label": "Photo", "type": "json", "required": True,
             "schema": {"type": "array", "items": {"type": "string"}, "x-ui": {"control": "documents"}}},
            {"key": "note", "label": "Note", "type": "string", "required": False,
             "schema": {"type": "string", "x-ui": {"control": "documents"}}},
        ]), {"id": "save", "type": "transform", "config": {"value": "{{photo}}"}, "next": []},
            {"id": "label", "type": "transform", "config": {"value": "{{name}}"}, "next": []},
            {"id": "card", "type": "transform", "config": {"value": "{{save}} {{label}}"}, "next": []}]

    inputs = sample_run_inputs(Flow, {})
    assert inputs.values["name"] == "Sample name" and "note" not in inputs.values
    assert inputs.made_up == {"photo"}
    names = made_up_names(Flow.steps, inputs.made_up)
    assert {"photo", "save", "card"} <= names and "label" not in names and "name" not in names


@pytest.mark.asyncio
async def test_a_sample_record_is_dated_by_the_day_of_the_person_it_runs_as(db_session, monkeypatch):
    """A sample date follows each person's calendar, including opposite sides of UTC midnight."""
    from datetime import date, datetime, timezone

    from packages.core.models.user import User
    from packages.core.services import timezone_utils

    # At this instant Kiritimati is already on the 30th while Pago Pago is still on the 28th.
    now = datetime(2026, 11, 29, 10, 14, tzinfo=timezone.utc)
    monkeypatch.setattr(timezone_utils, "utc_now", lambda: now)

    east, west = generate_ulid(), generate_ulid()
    db_session.add_all([
        User(id=east, entity_id=generate_ulid(), email=f"{east}@example.test", password_hash="x",
             timezone="Pacific/Kiritimati"),
        User(id=west, entity_id=generate_ulid(), email=f"{west}@example.test", password_hash="x",
             timezone="Pacific/Pago_Pago"),
    ])
    await db_session.flush()
    ahead, behind = [await workflow_rehearsal._persons_today(db_session, user) for user in (east, west)]
    assert ahead == date(2026, 11, 30)
    assert behind == date(2026, 11, 28)
    dated = workflow_rehearsal._today.set(behind)
    try:
        assert workflow_rehearsal.made_up_value({"type": "string", "format": "date"}) == behind.isoformat()
    finally:
        workflow_rehearsal._today.reset(dated)


def test_a_stood_in_step_gives_later_steps_the_fields_they_read():
    step = {"id": "draft", "type": "agent", "name": "Draft", "config": {"prompt": "Write."}}
    result = stand_in_result(step, {"title": ["keep"], "words": ["keep"]}, {"words": ["integer"]})
    assert result["status"] == "completed"
    assert result["output"]["title"] == "Sample title" and result["output"]["words"] == 1
    assert stand_in_result(step)["output"] == "Sample result of Draft"
    approval = stand_in_result({"id": "ok", "type": "wait", "config": {"wait_type": "approval"}})
    assert (approval["output"], approval["output_var"], approval["approved"]) == ({"choice": "approve"}, "ok_response", True)


def test_every_step_type_the_runner_runs_is_either_run_for_real_or_stood_in():
    """A new step type must be placed: one left out would run for real in a rehearsal, outside effects included."""
    from packages.core.ai.workflow_runner import WorkflowRunner

    source = inspect.getsource(WorkflowRunner._execute_step)
    named = set(re.findall(r'step_type == "([a-z_]+)"', source))
    for group in re.findall(r"step_type in \(([^)]*)\)", source):
        named.update(re.findall(r'"([a-z_]+)"', group))
    from packages.core.ai.workflow_runner import _RECORD_STEP_TYPES

    named |= set(_RECORD_STEP_TYPES)
    assert len(named) > 30, "the dispatcher's step types were not found; update this reading of it"
    assert not RUN_FOR_REAL & STOOD_IN
    assert named - (RUN_FOR_REAL | STOOD_IN) == set()


# ── A trial: the model steps run for real ───────────────────────────────────

class _Run:
    def __init__(self, step_id: str, result: dict):
        self.status, self.current_step_id, self.error = "failed", step_id, result.get("error")
        self.step_results = {step_id: result}


def test_a_trial_blames_a_model_step_only_for_what_it_owes_later_steps():
    steps = [_trigger("draft"), {"id": "draft", "type": "agent", "name": "Draft it", "config": {"prompt": "Write."}},
             {"id": "keep", "type": "workflow_project", "name": "Keep it", "config": {
                 "operation": "create", "project_type": "article", "state": {"title": "{{draft.title}}"}}}]
    owed = {"status": "failed", "code": "workflow_agent_output_missing", "error": "No title for Keep it."}
    refused = {"status": "failed", "code": "blocked_by_policy", "error": "Sending is not allowed here."}
    kept = {"status": "failed", "code": "workflow_project_failed", "error_details": "$.title: 3 is not of type 'string'"}
    judged = lambda step_id, result: workflow_rehearsal.judge(  # noqa: E731
        steps, _Run(step_id, result), frozenset(), workflow_rehearsal.TRIAL_STOOD_IN)[0]
    assert judged("draft", owed) == FAILED
    assert judged("draft", refused) == NOT_JUDGED
    # What a real Agent returned is real: the record refusing it is the Workflow's fault.
    assert judged("keep", kept) == FAILED
    # In a dry rehearsal the Agent was stood in for, so the same failure is not judged.
    assert workflow_rehearsal.judge(steps, _Run("keep", kept))[0] == NOT_JUDGED


@pytest.mark.asyncio
async def test_realistic_form_values_keep_only_what_fits_each_field(monkeypatch):
    class Flow:
        id, name, variables = "flow-1", "Add a day", {}
        steps = [_trigger("done", [
            {"key": "store", "label": "Store", "type": "string", "required": True},
            {"key": "sales", "label": "Sales", "type": "number", "required": True},
            {"key": "mood", "label": "Mood", "type": "string", "required": True,
             "schema": {"type": "string", "enum": ["busy", "quiet"]}},
            {"key": "day", "label": "Day", "type": "string", "required": True,
             "schema": {"type": "string", "format": "date"}},
        ])]

    asked = []

    async def complete(messages, **kwargs):
        asked.append(messages[-1]["content"])

        class Reply:
            content = '{"flow-1": {"store": "Nanshan store", "sales": "a lot", "mood": "sleepy", "day": "1999-01-01"}}'
        return Reply()

    monkeypatch.setattr("packages.core.ai.runtime.completions.runtime_execute_text_completion", complete)
    values = await workflow_rehearsal.realistic_form_values(
        [(Flow, None)], about="A bakery with three stores.", entity_id="e", workspace_id="w", user_id="u")
    # Words for a number and a mood the form does not offer are dropped; the date stays today's.
    assert values == {"flow-1": {"store": "Nanshan store"}}
    assert "bakery" in asked[0] and '"day"' not in asked[0]

    async def down(messages, **kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr("packages.core.ai.runtime.completions.runtime_execute_text_completion", down)
    assert await workflow_rehearsal.realistic_form_values(
        [(Flow, None)], about="", entity_id="e", workspace_id="w", user_id="u") == {}


@pytest.mark.asyncio
async def test_a_trial_runs_the_agents_on_what_a_form_kept_and_fails_a_stat_left_without_a_number(
    client, db_session, monkeypatch,
):
    from packages.core.ai.workflow_runner import WorkflowRunner
    from packages.core.models.workspace_stat import WorkspaceStat
    from tests.test_workflows import _auth, _create_workspace

    headers = await _auth(client, "trial_bakery")
    workspace_id = await _create_workspace(client, headers, "Trial bakery")
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    ids = (me["entity_id"], workspace_id, me["id"])
    collection = record_collection_flows(
        slug="store_day", item_type="store_day", item_word="day record", title_field="store",
        fields=[RecordField(key="store", label="Store", required=True),
                RecordField(key="sales", label="Sales", kind="number", required=True)])
    add = next(flow for flow in collection["workflows"] if flow["slug"] == "store_day_add")
    add_id = await _flow(db_session, ids, add["name"], add["steps"])
    for flow in collection["workflows"]:
        if flow is not add:
            await _flow(db_session, ids, flow["name"], flow["steps"])
    await _flow(db_session, ids, "Daily report", [
        _trigger("read"), _read("store_day", {"type": "object"}, "assess", newest=True),
        {"id": "assess", "type": "agent", "name": "Record the numbers", "next": ["done"],
         "config": {"prompt": "Assess {{read.projects}}", "stat_assessment_keys": ["daily_sales"]}},
        _end(),
    ])
    db_session.add(WorkspaceStat(entity_id=ids[0], workspace_id=workspace_id, key="daily_sales", name="Daily sales",
                                 collector_type="agent_review", collector_config={}))
    await db_session.commit()

    async def values(flows, **_kwargs):
        return {add_id: {"store": "Nanshan store", "sales": 8420}}

    monkeypatch.setattr(workflow_rehearsal, "realistic_form_values", values)
    reply: dict = {"status": "completed", "output": "Sales were 8,420."}
    read: list[str] = []

    async def agent(self, step, variables, *args, **kwargs):
        # The model boundary: a real Agent would run here, reading what the form kept.
        read.append(str(variables.get("read")))
        return dict(reply)

    monkeypatch.setattr(WorkflowRunner, "_execute_agent_step", agent)

    async def trial() -> dict:
        results = await workflow_rehearsal.trial_workspace_workflows(
            workspace_id=workspace_id, entity_id=ids[0], user_id=ids[2])
        return {result.name: result for result in results}

    results = await trial()
    assert {results[name].outcome for name in ("Add a day record", "Change a day record", "Take a day record off")
            } == {PASSED}
    # The Agent reads the record as the form kept it: the forms that change it and take it off run after.
    assert "Nanshan store" in read[0] and "8420" in read[0]
    assert "Sample" not in read[0] and "Taken off" not in read[0]
    # Every run of a trial says it is one, where the execution gate reads it: nothing it does leaves Manor.
    contexts = (await db_session.execute(select(WorkflowRun.trigger_data).where(
        WorkflowRun.workspace_id == workspace_id))).scalars().all()
    assert len(contexts) == 4 and all(
        ((context or {}).get("_workflow_runtime_context") or {}).get("rehearsal") is True for context in contexts)
    report = results["Daily report"]
    assert (report.outcome, report.step, report.trial) == (FAILED, "Record the numbers", True), report
    assert "'Daily sales' got no number" in report.reason and "tried with its real Agents" in report.finding()

    # The Agent could not give a later step what it reads: the Workflow's fault. A refused action is not.
    reply.update(status="failed", code="workflow_agent_output_missing", error="No total for the report.")
    assert (await trial())["Daily report"].outcome == FAILED
    reply.update(code="blocked_by_policy", error="Sending is not allowed here.")
    assert (await trial())["Daily report"].outcome == NOT_JUDGED

    # With the number recorded, the same Workflow passes.
    stat = (await db_session.execute(select(WorkspaceStat).where(WorkspaceStat.workspace_id == workspace_id))).scalar_one()
    stat.current_value = 8420
    await db_session.commit()
    reply.clear()
    reply.update(status="completed", output="Sales were 8,420.")
    assert (await trial())["Daily report"].outcome == PASSED
