"""The judgement layer's numbers per Flow, and limits on Stats that a Blueprint carries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from packages.core.models.base import generate_ulid
from packages.core.models.hitl_request import HitlRequest
from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition, WorkflowRun
from packages.core.models.workspace import Workspace
from packages.core.services import flow_quality
from packages.core.services.workflow_runtime_approvals import CONTEXT_KEY

NOW = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
REVIEW_STEPS = [
    {"id": "draft", "type": "agent"},
    {"id": "review", "type": "wait", "config": {"wait_type": "approval"}},
    {"id": "details", "type": "wait", "config": {"wait_type": "input"}},
    {"id": "later", "type": "wait", "config": {"wait_type": "timer"}},
]


def _run(entity_id, workspace_id, workflow_id, status="completed", credits=None, **fields):
    run_id = fields.pop("id", None) or generate_ulid()
    return WorkflowRun(
        id=run_id, workflow_id=workflow_id, entity_id=entity_id, workspace_id=workspace_id,
        lineage_root_run_id=fields.pop("lineage_root_run_id", run_id), attempt_number=fields.pop("attempt_number", 1),
        status=status, variables=fields.pop("variables", {}), step_results={},
        trigger_data=fields.pop("trigger_data", {}), created_at=fields.pop("created_at", NOW - timedelta(days=1)),
        execution_snapshot={"steps": REVIEW_STEPS},
        usage_summary={"total": {"credits": credits}} if credits is not None else None, **fields,
    )


def _paused(*step_ids):
    return [{"sequence": index + 1, "node_id": step, "status": "paused"} for index, step in enumerate(step_ids)]


async def _workspace(db, *, slug_by_flow):
    entity_id = generate_ulid()
    workspace = Workspace(id=generate_ulid(), entity_id=entity_id, name="Bakery", status="active")
    db.add(workspace)
    flows = {}
    for slug in slug_by_flow:
        workflow = WorkflowDefinition(id=generate_ulid(), entity_id=entity_id, name=f"{slug} (renamed)", steps=[])
        db.add_all([workflow, WorkflowBinding(
            id=generate_ulid(), entity_id=entity_id, workflow_id=workflow.id, workspace_id=workspace.id,
            name=slug_by_flow[slug], config={"workspace_blueprint_workflow_slug": slug},
        )])
        flows[slug] = workflow.id
    await db.flush()
    return entity_id, workspace.id, flows


@pytest.mark.asyncio
async def test_each_way_a_person_steps_in_counts_against_unattended_and_turning_down_counts_as_revision(db_session):
    # Catches: a run that waited for a person, held a call, had files reviewed or
    # was sent back still counting as unattended; a timer wait counting as a person;
    # a denied call, rejected review or new version missing from revisions; an
    # approval that let the work through counting as a revision.
    entity_id, ws, flows = await _workspace(db_session, slug_by_flow={"posts": "Weekly posts"})
    wf = flows["posts"]
    untouched = _run(entity_id, ws, wf, credits=10, execution_trace=_paused("later"))
    approved = _run(entity_id, ws, wf, credits=20, execution_trace=_paused("review"))
    asked = _run(entity_id, ws, wf, credits=30, execution_trace=_paused("details"))
    rejected = _run(entity_id, ws, wf, credits=40, variables={"__reviewed_files": {
        "review": {"document_ids": ["d1"], "approved": False}}})
    held = _run(entity_id, ws, wf, credits=50)
    sent_back = _run(entity_id, ws, wf, credits=60)
    revision = _run(entity_id, ws, wf, retry_of_run_id=sent_back.id, lineage_root_run_id=sent_back.id,
                    attempt_number=2, status="running", started_by=generate_ulid())
    failed = _run(entity_id, ws, wf, status="failed", credits=70)
    running = _run(entity_id, ws, wf, status="running")
    db_session.add_all([untouched, approved, asked, rejected, held, sent_back, revision, failed, running,
                        HitlRequest(entity_id=entity_id, workspace_id=ws, origin_kind="tool_call", status="denied",
                                    dedup_key=generate_ulid(),
                                    context={CONTEXT_KEY: {"payload": {"workflow_run_id": held.id}}})])
    await db_session.flush()

    numbers, complete = await flow_quality.flow_numbers(
        db_session, entity_id=entity_id, workspace_id=ws, since=NOW - timedelta(days=30), until=NOW,
    )
    result = numbers[wf].as_dict()
    assert complete is True
    # 9 runs; judged = 6 completed + 1 failed; only the timer-wait run went untouched.
    assert (result["runs"], result["judged"], result["unattended"]) == (9, 7, 1)
    assert result["unattended_rate"] == pytest.approx(100 / 7, abs=0.01)
    # Looked at: approved, rejected, held (denied), sent back. Turned down: the last three.
    assert (result["reviewed"], result["revised"], result["revision_rate"]) == (4, 3, 75.0)
    # Nearest rank over the seven judged runs' credits.
    assert (result["cost_median"], result["cost_p90"], result["costed_runs"]) == (40, 70, 7)
    assert result["cost_complete"] is True


@pytest.mark.asyncio
async def test_only_the_workspaces_live_top_level_runs_in_the_window_count(db_session):
    # Catches: test runs, node tests, sub-workflow children, old runs or another
    # Workspace's runs leaking into a Flow's numbers; nothing to judge read as zero.
    entity_id, ws, flows = await _workspace(db_session, slug_by_flow={"posts": "Weekly posts"})
    wf = flows["posts"]
    parent = _run(entity_id, ws, wf, credits=5)
    db_session.add_all([
        parent,
        _run(entity_id, ws, wf, execution_mode="test"),
        _run(entity_id, ws, wf, test_run_id=generate_ulid()),
        _run(entity_id, ws, wf, trigger_data={"parent_run_id": parent.id, "parent_step_id": "each"}),
        _run(entity_id, ws, wf, created_at=NOW - timedelta(days=45)),
        _run(entity_id, generate_ulid(), wf),
    ])
    await db_session.flush()

    numbers, _ = await flow_quality.flow_numbers(
        db_session, entity_id=entity_id, workspace_id=ws, since=NOW - timedelta(days=30), until=NOW,
    )
    assert numbers[wf].as_dict()["runs"] == 1

    empty = flow_quality.FlowNumbers("none").as_dict()
    assert (empty["unattended_rate"], empty["revision_rate"], empty["cost_p90"]) == (None, None, None)


@pytest.mark.asyncio
async def test_the_report_names_flows_by_their_blueprint_slug_and_says_whether_each_limit_is_kept(db_session):
    # Catches: a Flow-scoped limit shown on the wrong Flow or the whole Workspace,
    # a cost ceiling read as a floor, or a limit with no value yet called broken.
    from packages.core.stats.service import collect_stat, create_stat_from_library

    entity_id, ws, flows = await _workspace(db_session, slug_by_flow={"posts": "Weekly posts", "replies": "Replies"})
    db_session.add_all([
        _run(entity_id, ws, flows["posts"], credits=12, created_at=datetime.now(timezone.utc) - timedelta(hours=2)),
        _run(entity_id, ws, flows["posts"], credits=8, created_at=datetime.now(timezone.utc) - timedelta(hours=1)),
    ])
    await db_session.flush()
    cost = await create_stat_from_library(
        db_session, entity_id=entity_id, workspace_id=ws, library_key="workspace.flows.cost_per_run",
        key="posts_cost", collector_overrides={"workflow_slug": "posts"}, collection_cadence=None,
        value_limit={"at_most": 10},
    )
    unattended = await create_stat_from_library(
        db_session, entity_id=entity_id, workspace_id=ws, library_key="workspace.flows.unattended_rate",
        collection_cadence=None, value_limit={"at_least": 90},
    )
    await create_stat_from_library(
        db_session, entity_id=entity_id, workspace_id=ws, library_key="workspace.flows.revision_rate",
        key="replies_revisions", collector_overrides={"workflow_slug": "replies"}, collection_cadence=None,
        value_limit={"at_most": 20},
    )
    observation = await collect_stat(db_session, cost)
    assert float(observation.value) == 12 and observation.evidence["costed_runs"] == 2
    await collect_stat(db_session, unattended)

    report = await flow_quality.flow_quality_report(db_session, entity_id=entity_id, workspace_id=ws, days=30)

    posts = next(flow for flow in report["flows"] if flow["slug"] == "posts")
    assert posts["name"] == "Weekly posts"
    assert [(limit["key"], limit["value_limit_state"]) for limit in posts["limits"]] == [("posts_cost", "broken")]
    assert [(limit["measures"], limit["value_limit_state"]) for limit in report["workspace"]["limits"]] == [
        ("unattended_rate", "kept")]
    assert all(flow["slug"] != "replies" for flow in report["flows"])  # no runs, so no row
    assert report["hard_rules"]["measured"] is False

    # A slug that names no Flow is a collection error, not a zero.
    from packages.core.stats.service import StatError

    missing = await create_stat_from_library(
        db_session, entity_id=entity_id, workspace_id=ws, library_key="workspace.flows.cost_per_run",
        key="gone_cost", collector_overrides={"workflow_slug": "gone"}, collection_cadence=None,
    )
    with pytest.raises(StatError, match="no Flow named 'gone'"):
        await collect_stat(db_session, missing)


def test_a_limit_is_one_bound_and_a_number():
    from packages.core.stats.service import StatError, parse_value_limit

    assert parse_value_limit({"at_most": "2.5"}) == {"at_most": 2.5}
    assert parse_value_limit(None) is None and parse_value_limit({}) is None
    for bad in ({"at_most": 1, "at_least": 0}, {"below": 3}, {"at_least": True}, {"at_least": "lots"}, [1]):
        with pytest.raises(StatError):
            parse_value_limit(bad)


@pytest.mark.asyncio
async def test_any_stat_can_carry_a_limit_through_the_routes(client, db_session):
    # The second, unrelated scenario: a ceiling on overdue tasks, set, changed and cleared.
    from tests.test_workspace_database import _signed_in

    headers = await _signed_in(client, "limitsetter")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Support desk"})).json()["id"]
    created = await client.post(f"/api/v1/workspaces/{ws}/stats", headers=headers, json={
        "library_key": "workspace.tasks.overdue", "value_limit": {"at_most": 3}})
    assert created.status_code == 201, created.text
    stat = created.json()
    assert (stat["value_limit"], stat["value_limit_state"]) == ({"at_most": 3}, "unknown")

    collected = await client.post(f"/api/v1/workspaces/{ws}/stats/{stat['id']}/collect", headers=headers)
    assert collected.status_code in (200, 201), collected.text
    listed = (await client.get(f"/api/v1/workspaces/{ws}/stats", headers=headers)).json()["items"]
    assert next(item for item in listed if item["id"] == stat["id"])["value_limit_state"] == "kept"

    bad = await client.patch(f"/api/v1/workspaces/{ws}/stats/{stat['id']}", headers=headers,
                             json={"value_limit": {"under": 2}})
    assert bad.status_code == 400
    cleared = await client.patch(f"/api/v1/workspaces/{ws}/stats/{stat['id']}", headers=headers,
                                 json={"value_limit": None})
    assert (cleared.json()["value_limit"], cleared.json()["value_limit_state"]) == (None, None)


@pytest.mark.asyncio
async def test_a_blueprint_carries_a_limit_and_an_upgrade_changes_it_without_disturbing_older_installs(
    db_session, isolated_test_redis,
):
    # Catches: a limit lost on export or install; every Stat installed before limits
    # existed showing as changed; an upgrade that cannot change or remove a limit.
    from sqlalchemy import select

    from packages.core.blueprints.exporter import ExportContext, export_workspace
    from packages.core.models.workspace_stat import WorkspaceStat
    from tests.test_blueprint_reconfiguration import apply_reviewed, installed, preview

    workspace, source = await installed(db_session)
    stat_without = {"library_key": "workspace.tasks.overdue", "key": "overdue"}
    source["recipe"]["stats"] = [stat_without]
    await apply_reviewed(db_session, workspace, source)
    # A Stat without a limit plans as unchanged, so older installs see no difference.
    assert all(item["action"] == "unchanged" for item in (await preview(db_session, workspace, source))["items"])
    exported = await export_workspace(db_session, workspace.id, title="Support",
                                      context=ExportContext(include_embedded_agents=True, include_embedded_skills=True))
    assert all("value_limit" not in stat for stat in exported["recipe"]["stats"])

    source["recipe"]["stats"] = [{**stat_without, "value_limit": {"at_most": 3}}]
    reviewed = await preview(db_session, workspace, source)
    assert next(item for item in reviewed["items"] if item["kind"] == "stat")["action"] == "update"
    await apply_reviewed(db_session, workspace, source, reviewed)
    row = (await db_session.execute(select(WorkspaceStat).where(
        WorkspaceStat.workspace_id == workspace.id, WorkspaceStat.key == "overdue"))).scalar_one()
    assert row.value_limit == {"at_most": 3}
    exported = await export_workspace(db_session, workspace.id, title="Support",
                                      context=ExportContext(include_embedded_agents=True, include_embedded_skills=True))
    assert next(stat for stat in exported["recipe"]["stats"] if stat["key"] == "overdue")["value_limit"] == {"at_most": 3}

    source["recipe"]["stats"] = [stat_without]
    await apply_reviewed(db_session, workspace, source)
    await db_session.refresh(row)
    assert row.value_limit is None

    from packages.core.blueprints.payload import PayloadError, validate_payload

    broken = {**source, "recipe": {**source["recipe"], "stats": [{**stat_without, "value_limit": {"under": 1}}]}}
    with pytest.raises(PayloadError, match="value_limit"):
        validate_payload(broken)
