"""The Architect's build spec and its part designers working in parallel waves."""
from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.ai.runtime.capabilities import CORE_CAPABILITIES
from packages.core.models.base import generate_ulid
from packages.core.models.workspace_draft import WorkspaceDraft
from packages.core.services import workspace_agents_designer as agents_designer
from packages.core.services import workspace_build_spec as build
from packages.core.services import workspace_part_designers as parts
from packages.core.services.workspace_part_designers import DesignJob, PartDesignResult, design_wave, part_designers

SERVICES = [
    {"service_key": "writing", "name": "Writing", "description": "Write the weekly articles.", "handoff_to": ["review"]},
    {"service_key": "review", "name": "Review", "description": "Edit and approve articles.", "human_review": True},
]
REPORT = {
    "slug": "weekly_report", "name": "Weekly report", "service_key": "review",
    "prompt": "Report what was published this week.", "cron_expr": "0 9 * * 1", "timezone": "Asia/Shanghai",
    "stats": [{"key": "articles_published", "name": "Articles published", "rubric": "Articles published this week."}],
}


def _spec(**changes):
    spec = {
        "language": "zh-CN", "timezone": "Asia/Shanghai",
        "services": [{"key": "writing", "stages": ["research", "draft"]}, {"key": "review", "stages": ["edit"]}],
        "agents": [{"service_key": "writing", "role": "Writes articles"},
                   {"service_key": "review", "role": "Edits and reports", "deliverables": ["docx"]}],
        "workflows": [{"slug": "weekly_report", "service_key": "review", "purpose": "Weekly numbers",
                       "stages": [{"id": "write", "service_key": "writing"}, {"id": "approve", "kind": "approval"}],
                       "stat_keys": ["articles_published"]}],
        "stats": [{"key": "articles_published", "workflow": "weekly_report"}],
        "automations": [{"key": "weekly_report", "workflow": "weekly_report", "cadence": "每周一上午9点"}],
        "routines": [{"said": "每周一出周报", "automation": "weekly_report", "figures": ["本周发布的文章数"],
                      "figures_from": "work"}],
        "knowledge": [{"key": "brand", "name": "Brand voice", "for_services": ["writing"]}],
        "briefs": {part: f"The {part} the person asked for, in their words." for part in build.SPEC_PARTS},
    }
    spec.update(changes)
    return spec


# ── The build spec ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("change, error", [
    ({"services": [{"key": "writing"}]}, "'review' is missing from the spec"),
    ({"agents": [{"service_key": "writing", "role": "Writes"}]}, "service 'review' has no Agent"),
    ({"stats": []}, "stat_keys names 'articles_published'"),
    ({"routines": [{"said": "每月1号复盘", "figures": []}]}, "ask the person with ws_ask_user"),
    # Whether a routine reports numbers is said, and numbers it reports are recorded as Stats (bakery, 2026-11-20).
    ({"routines": [{"said": "每周一出周报", "automation": "weekly_report"}]}, "say in figures which numbers"),
    ({"automations": [{"key": "weekly_report", "service_key": "review", "cadence": "每周一上午9点"}]},
     "so they are recorded as Stats"),
    ({"routines": [{"said": "每周一出周报", "automation": "weekly_report", "figures": ["本周销售额"]}]},
     "who gives the figures"),
    # Figures the person gives are entered as records the report reads, not left in a chat (bakery, 2026-11-20).
    ({"routines": [{"said": "每周一出周报", "automation": "weekly_report", "figures": ["本周销售额"],
                    "figures_from": "person"}]}, "they enter them as records the report reads"),
    ({"automations": [{"key": "weekly_report", "workflow": "nope", "cadence": "weekly"}]}, "'nope' is not a Workflow"),
    ({"workflows": [], "stats": []}, "hand-off or review is run by a Workflow"),
    ({"briefs": {}}, "briefs.agents"),
    ({"timezone": "Mars/Base"}, "not an IANA time zone"),
])
def test_a_spec_whose_references_do_not_hold_is_refused(change, error):
    spec, errors = build.validate_build_spec(_spec(**change), {"services": SERVICES})
    assert spec is None and any(error in message for message in errors), errors


def test_figures_the_person_gives_are_read_from_the_records_they_enter():
    spec = _spec(routines=[{"said": "每周一出周报", "automation": "weekly_report", "figures": ["本周销售额"],
                            "figures_from": "person"}])
    spec["workflows"] = [{**spec["workflows"][0], "reads": ["weekly_sales"]},
                         {"slug": "weekly_sales", "service_key": "review", "purpose": "Enter the week's sales",
                          "keeps_records": True}]
    stored, errors = build.validate_build_spec(spec, {"services": SERVICES})
    assert errors == [], errors
    assert stored["workflows"][0]["reads"] == ["weekly_sales"] and stored["workflows"][1]["keeps_records"] is True
    assert stored["routines"][0]["figures_from"] == "person"
    spec["workflows"][1].pop("keeps_records")
    _, errors = build.validate_build_spec(spec, {"services": SERVICES})
    assert any("reads names 'weekly_sales', which is not a Workflow with keeps_records" in error for error in errors)


def test_a_service_of_three_stages_needs_a_workflow():
    services = [{"key": "writing", "stages": ["research", "draft", "polish"]}, {"key": "review"}]
    _, errors = build.validate_build_spec(_spec(services=services, workflows=[], stats=[], automations=[], routines=[]),
                                          {"services": [{"service_key": "writing"}, {"service_key": "review"}]})
    assert any("3 stages but no Workflow" in message for message in errors), errors


def test_small_specs_stay_with_the_lead_and_larger_ones_go_to_the_team():
    spec, errors = build.validate_build_spec(_spec(), {"services": SERVICES})
    assert errors == [] and build.work_units(spec) == 5 and build.build_mode(spec) == "team"
    small = {**spec, "knowledge": [], "automations": [], "routines": []}
    assert build.work_units(small) == 3 and build.build_mode(small) == "solo"
    # One Workflow of three stages is enough for the team, however few parts it has.
    staged = {**small, "workflows": [{**spec["workflows"][0], "stages": [{"id": stage} for stage in "abc"]}]}
    assert build.build_mode(staged) == "team"


def test_committing_a_changed_spec_designs_again_only_what_it_touches():
    deps = parts.designer_dependencies()
    fields = {"services": SERVICES}
    first = build.commit_spec(fields, build.validate_build_spec(_spec(), fields)[0], deps)
    assert first["dirty"] == ["agents", "knowledge", "workflows", "automations", "app"]
    assert build.next_wave(first, deps) == ["agents", "knowledge", "workflows"]
    for part in ("agents", "knowledge", "workflows"):
        build.set_progress(fields, part, "accepted")
    assert build.next_wave(build.build_spec(fields), deps) == ["automations", "app"]
    changed = _spec(stats=[{"key": "articles_published", "name": "Published", "workflow": "weekly_report"}])
    second = build.commit_spec(fields, build.validate_build_spec(changed, fields)[0], deps)
    # The Workflows changed, so what depends on them is designed again; the Agents are kept.
    assert second["dirty"] == ["workflows", "automations", "app"]
    assert second["progress"]["agents"] == "accepted" and second["progress"]["workflows"] == "pending"


def test_a_plan_is_confirmed_only_as_the_person_saw_it():
    fields = {"services": SERVICES}
    assert build.confirm_plan(fields, by="user-1", at="2026-11-15T00:00:00+00:00") is False  # nothing to confirm
    spec, errors = build.validate_build_spec(_spec(), fields)
    assert not errors
    build.commit_spec(fields, spec, {})
    assert build.build_phase(fields) == build.PHASE_PLAN
    assert build.confirm_plan(fields, by="user-1", at="2026-11-15T00:00:00+00:00") is True
    assert build.build_phase(fields) == build.PHASE_BUILD
    # Building the plan moves its progress, not what was promised.
    build.set_progress(fields, "agents", "accepted")
    assert build.plan_confirmed(fields)
    # Nor does rewording it for the designers: the same promises in other words.
    reworded = _spec(briefs={part: f"Design the {part} exactly as the person described them." for part in build.SPEC_PARTS},
                     business={"summary": "A small publisher's weekly articles."})
    reworded["workflows"][0]["purpose"] = "The week's numbers"
    reworded["knowledge"][0]["purpose"] = "How the publisher writes"
    build.commit_spec(fields, build.validate_build_spec(reworded, fields)[0], {})
    assert build.plan_confirmed(fields)
    # A promise changed since (another cadence) is a plan nobody confirmed.
    changed, errors = build.validate_build_spec(
        _spec(automations=[{"key": "weekly_report", "workflow": "weekly_report", "cadence": "每周五下午3点"}]), fields)
    assert not errors
    assert build.promise_changes(build.build_spec(fields), changed) == [{
        "what": "automations.weekly_report",
        "confirmed": {"cadence": "每周一上午9点", "timezone": None, "runs": "weekly_report"},
        "yours": {"cadence": "每周五下午3点", "timezone": None, "runs": "weekly_report"}}]
    build.commit_spec(fields, changed, {})
    assert not build.plan_confirmed(fields) and build.build_phase(fields) == build.PHASE_PLAN


async def test_a_confirmed_plan_is_not_changed_by_a_rewrite_while_it_is_built(monkeypatch):
    """Regression (local build 2026-11-15): a designer's model call ran into its time limit, the lead
    committed the spec again in other words, dropped the connections and renamed a Workflow on the way,
    and the person was asked to confirm a plan they had already confirmed."""
    from packages.core.ai.tools import workspace_arch_tools as tools
    from packages.core.services import workspace_draft_service as drafts

    draft = SimpleNamespace(fields={**_fields_with_spec(), "services": copy.deepcopy(SERVICES)}, ready=False, id="d")

    async def load(*_args):
        return draft

    async def persist(_db, _draft):
        return None

    monkeypatch.setattr(tools, "_load_draft", load)
    monkeypatch.setattr(tools, "_persist", persist)

    async def commit(**changes):
        return json.loads(await tools._commit_build_spec(None, entity_id="ent-1", draft_id="draft-1", **changes))

    reworded = _spec(briefs={part: f"Design the {part} exactly as the person described them." for part in build.SPEC_PARTS})
    confirmed_spec = copy.deepcopy(draft.fields["_build_spec"])
    build.set_progress(draft.fields, "agents", "accepted")
    kept = await commit(**reworded)
    assert kept["ok"] is True and kept["plan"] == "unchanged" and build.plan_confirmed(draft.fields), kept
    # Kept as confirmed: what is already designed is not designed again.
    assert draft.fields["_build_spec"]["briefs"] == confirmed_spec["briefs"]
    assert kept["progress"]["agents"] == "accepted" and "agents" not in kept["next_wave"]

    drifted = _spec(knowledge=[], automations=[{"key": "weekly_report", "workflow": "weekly_report", "cadence": "weekly"}])
    refused = await commit(**drifted)
    assert refused["ok"] is False and "commit again with each as confirmed" in refused["error"], refused
    assert [row["what"] for row in refused["differs"]] == ["automations.weekly_report", "knowledge.brand"]
    assert refused["differs"][1]["yours"] is None and refused["differs"][0]["confirmed"]["cadence"] == "每周一上午9点"
    assert build.plan_confirmed(draft.fields)  # nothing was stored
    # A build turn that ends here is followed by the next one; its report is not the person's to read.
    assert drafts._build_goes_on(draft, {"build": True}) and not drafts._build_goes_on(draft, {})

    # Changing a promise on purpose is said out loud, and stops the build for them to confirm.
    changed = await commit(**drifted, plan_change="The brand voice notes cannot be built without a source.")
    assert changed["ok"] is True and changed["plan"] == "saved" and not build.plan_confirmed(draft.fields), changed
    assert not drafts._build_goes_on(draft, {"build": True})


def test_a_plan_waits_only_for_what_building_it_does_not_supply():
    """Regression (local sample 2026-11-15): a service the person reviews has no approval Workflow
    until the build, so its blocking lint issue kept the plan from ever being confirmable."""
    from packages.core.services.workspace_draft_service import plan_state

    fields = {"services": copy.deepcopy(SERVICES)}
    build.commit_spec(fields, build.validate_build_spec(_spec(), fields)[0], parts.designer_dependencies())
    draft = WorkspaceDraft(fields=fields, messages=[], ready=False, status="active", missing=[
        "agent_mappings", "app_view", "creation_preferences", "knowledge_attachments", "services", "workflows"])
    assert plan_state(draft) == {"phase": "plan", "confirmed": False, "missing": ["creation_preferences", "page"],
                                 "page": None, "ready": False, "delayed": False, "trying": False}
    draft.missing = ["agent_mappings", "services"]  # services.review.human_review: the build's Workflow
    # The person confirms the plan with the page it gives them: it waits until that page is drafted.
    assert plan_state(draft)["missing"] == ["page"] and plan_state(draft)["ready"] is False
    from packages.core.services.workspace_page_draft import record_page_version

    for part in ("workflows", "app"):
        build.set_progress(fields, part, "accepted")
    fields["app_view"] = {"layout": "feature", "title": "Weekly articles"}
    record_page_version(fields)
    draft.fields = fields
    assert plan_state(draft)["ready"] is True and plan_state(draft)["page"]["version"] == 1
    fields["app_view"] = {"layout": "feature", "title": "Changed after it was shown"}
    assert plan_state(draft)["missing"] == ["page"]  # a page nobody was shown is not the one they approve
    draft.fields = {**fields, "services": []}  # no service at all is the plan's to fix
    assert "services" in plan_state(draft)["missing"]


def test_a_planning_turn_is_offered_no_tool_that_builds():
    from packages.core.services import workspace_architect as architect

    def names(**kwargs):
        return {schema["function"]["name"] for schema in architect.architect_tool_schemas(**kwargs)}

    planning = names(workflows_designer=True, phase=build.PHASE_PLAN)
    building = names(workflows_designer=True, phase=build.PHASE_BUILD)
    assert not planning & architect.PLAN_PHASE_HIDDEN_TOOLS
    assert {"ws_commit_build_spec", "ws_ask_user", "ws_propose_service", "ws_set_budget"} <= planning
    assert building - planning == architect.PLAN_PHASE_HIDDEN_TOOLS & building
    assert {"ws_design_parts", "ws_accept_parts", "ws_mark_ready"} <= building
    # The page is drafted while the plan waits, and built with the rest once it is confirmed.
    assert "ws_draft_page" in planning and "ws_draft_page" not in building
    plan_prompt = architect.architect_system_prompt(workflows_designer=True, phase=build.PHASE_PLAN)
    assert architect.ARCHITECT_PLAN_PHASE_NOTE in plan_prompt
    assert architect.ARCHITECT_PLAN_PHASE_NOTE not in architect.architect_system_prompt(workflows_designer=True)
    # Without the parts flag there is no plan to confirm: the Architect builds as it drafts.
    assert names(phase=build.PHASE_PLAN) == names()
    assert architect.architect_system_prompt(phase=build.PHASE_PLAN) == architect.ARCHITECT_SYSTEM_PROMPT


def test_lint_issues_go_back_to_the_part_that_owns_them():
    issues = [{"severity": "P0", "where": "agent_mappings.review.tool_bindings"},
              {"severity": "P1", "where": "workflows.weekly_report"},
              {"severity": "P2", "where": "sources.S1"}, {"severity": "P0", "where": "goals.reach"}]
    owned = build.issues_by_part(issues, parts.designer_lint_where())
    assert {part: [row["where"] for row in rows] for part, rows in owned.items()} == {
        "agents": ["agent_mappings.review.tool_bindings"], "workflows": ["workflows.weekly_report"]}


# ── Designer checks ─────────────────────────────────────────────────────────

async def _no_lint(*_args, **_kwargs):
    return True


def _fields_with_spec():
    """A draft being built: its plan is committed and the person confirmed it."""
    fields = {"services": copy.deepcopy(SERVICES), "primary_work": "Weekly articles"}
    build.commit_spec(fields, build.validate_build_spec(_spec(), fields)[0], parts.designer_dependencies())
    build.confirm_plan(fields, by="user-1", at="2026-11-15T00:00:00+00:00")
    return fields


def _agent(context, service_key, labels=("tool:write_article Write article",), **extra):
    return {"service_key": service_key, "agent_name": service_key.title(), "system_prompt": "A capable worker. " * 10,
            "plan": {"capability_ids": ["tool:x"], "intent": "", "labels": list(labels),
                     "context_fingerprint": context.capability_fingerprint(service_key, "")}, **extra}


def test_an_agent_must_be_able_to_make_the_files_the_spec_names():
    fields = _fields_with_spec()
    fields["sources"] = [{"id": "S1", "name": "Brand method", "kind": "document", "status": "ready",
                          "extracted_text": "Private source body"}]
    designer = part_designers()["agents"]
    context = designer.context_from_draft(fields)
    assert context.summary()["sources"] == [{"id": "S1", "name": "Brand method"}]
    assert "extracted_text" not in context.fields["sources"][0]
    candidate, errors, _ = designer.check(context, {"agents": [_agent(context, "writing"), _agent(context, "review")]})
    assert candidate is None and any("must make docx files" in message for message in errors), errors
    docx = _agent(context, "review", labels=("skill:01J docx Create and edit Word documents",))
    writer = _agent(context, "writing", missing_skill_specs=[{
        "name": "Brand method", "system_prompt": "Follow the brand method. " * 10, "source_ids": ["S1"]}])
    candidate, errors, _ = designer.check(context, {"agents": [writer, docx]})
    assert errors == [] and len(candidate["agents"]) == 2
    # The service changed after its capabilities were matched.
    fields["services"][1]["description"] = "Edit, approve and publish articles."
    _, errors, _ = designer.check(designer.context_from_draft(fields), candidate)
    assert any("match them again" in message for message in errors), errors


async def test_a_sent_back_agents_design_keeps_its_matches_until_the_service_changes(monkeypatch):
    from packages.core.ai.tools.workspace_arch_tools import _agent_capability_catalog_fingerprint
    from packages.core.services import agent_generator, workspace_agents_designer as agents

    calls: list[str] = []

    async def match(*, prompt, **_kwargs):
        calls.append(prompt)
        return SimpleNamespace(selected_catalog_ids=("capability:x",), status=SimpleNamespace(value="ready"),
                               setup_required=())

    monkeypatch.setattr(agent_generator, "match_agent_capabilities", match)
    fields = _fields_with_spec()
    context = part_designers()["agents"].context_from_draft(fields)
    context.catalog = SimpleNamespace(prompt_payload=lambda: [], candidates=[])
    sent_back = {"value": {"agents": [
        {**_agent(context, "writing"), "plan": {**_agent(context, "writing")["plan"],
                                                "catalog_fingerprint": _agent_capability_catalog_fingerprint(context.catalog)}},
        {**_agent(context, "review"), "plan": {**_agent(context, "review")["plan"], "catalog_fingerprint": "older"}}]}}
    agents.reuse_matches(context, sent_back)
    await agents.prematch_services(context, 3)
    # Only the service whose plan no longer fits the catalog is matched again.
    assert len(calls) == 1 and "Service: Review" in calls[0]


def _platform_context(**agent):
    """A service the spec says works on Gmail and Instagram, and a catalog where Facebook is how Instagram is reached."""
    from packages.core.services.agent_capability_catalog import (
        AgentCapabilityCandidate,
        AgentCapabilityCatalog,
        AgentCapabilityKind,
    )

    def skill(ref, name, description, *tools):
        return AgentCapabilityCandidate(catalog_id=f"skill:{ref}", kind=AgentCapabilityKind.SKILL, ref=ref, name=name,
                                        description=description, metadata={"declared_tools": tools, "server_key": name[4:]})

    def action(server, name):
        return AgentCapabilityCandidate(
            catalog_id=f"mcp:{server}:{name}", kind=AgentCapabilityKind.MCP_ACTION, ref=server, name=f"{server} {name}",
            actions=({"name": name, "tool_name": f"mcp__{server}__{name}"},), metadata={"server_key": server, "action": name})

    fields = _fields_with_spec()
    fields["_build_spec"]["agents"][1]["integrations"] = ["gmail", "instagram"]
    context = part_designers()["agents"].context_from_draft(fields)
    context.catalog = AgentCapabilityCatalog(candidates=(
        skill("G", "mcp_gmail", "Operate Gmail", "mcp__gmail__read"),
        skill("F", "mcp_facebook", "Operate Pages and linked Instagram accounts", "mcp__facebook__post"),
        # Outlook's provider is still coming soon: its Skill is listed, but its tools are offered by no server.
        skill("O", "mcp_outlook", "Operate Outlook mail", "mcp__outlook__list_messages"),
        AgentCapabilityCandidate(catalog_id="skill:R", kind=AgentCapabilityKind.SKILL, ref="R", name="Recap",
                                 description="Summarize customer email and Instagram engagement"),
        action("gmail", "read"), action("facebook", "post"),
        AgentCapabilityCandidate(catalog_id="tool:invoke_skill", kind=AgentCapabilityKind.TOOL, ref="invoke_skill",
                                 name="Invoke Skill")))
    context.entity_agents = [{"id": "01J0000000000000000000AGNT", "name": "Analyst", **agent}]
    return context


@pytest.mark.parametrize("bindings, missing", [
    # A Skill that only mentions a platform is not a way into the account (the reported case).
    ({"skill_bindings": [{"id": "R"}]}, "gmail, instagram"),
    ({"mcp_bindings": ["gmail"]}, "instagram"),
    ({"mcp_bindings": ["gmail", "facebook"]}, None),
    ({"skill_bindings": [{"id": "G"}, {"id": "F"}]}, None),
])
def test_a_reused_agent_must_reach_the_platforms_the_spec_names(bindings, missing):
    context = _platform_context(**bindings)
    rows = [_agent(context, "writing"), {"service_key": "review", "existing_agent_id": "01J0000000000000000000AGNT"}]
    _, errors, _ = context.check({"agents": rows})
    found = [message for message in errors if "cannot reach" in message]
    assert (f"cannot reach {missing}," in found[0]) if missing else not found


def test_a_custom_agent_must_reach_them_too_until_matching_has_nothing_more_to_give():
    context = _platform_context()
    labels = [agents_designer.candidate_label(row) for row in context.catalog.candidates]
    row = lambda reach: {**_agent(context, "review", labels=("docx Word document",)), "plan": {
        **_agent(context, "review", labels=("docx Word document",))["plan"], "reach": reach}}
    rows = lambda reach: {"agents": [_agent(context, "writing"), row(reach)]}

    _, errors, _ = context.check(rows(labels[:1]))
    assert any("do not reach instagram, which it works on; match again" in message for message in errors), errors
    _, errors, _ = context.check(rows(labels[:2]))
    assert not any("reach" in message for message in errors), errors

    # Matched as often as allowed: the lead decides, the design is not stuck on it.
    context.matched = {("review", str(n)): {} for n in range(agents_designer.MAX_MATCHES_PER_SERVICE)}
    _, errors, warnings = context.check(rows(labels[:1]))
    assert not any("reach" in message for message in errors) and any("do not reach instagram" in w for w in warnings)


def test_a_platform_is_left_to_the_browser_or_to_another_way_when_the_catalog_cannot_reach_it():
    from dataclasses import replace

    from packages.core.services.agent_capability_catalog import AgentCapabilityCandidate, AgentCapabilityKind

    catalog = _platform_context().catalog
    assert agents_designer.platforms_out_of_reach(["instagram"], ["skill:c mcp_chrome operate a browser"], catalog) == []
    assert agents_designer.platforms_out_of_reach(["instagram"], ["skill:c mcp_chrome_knowledge_local upload"],
                                                  catalog) == ["instagram"]
    # No capability of its own and no browser to work it through: nothing the check could ask for.
    assert agents_designer.platforms_out_of_reach(["xiaohongshu"], [], catalog) == []
    assert agents_designer.platforms_out_of_reach(["outlook"], [], catalog) == []

    # With a browser, a platform that has no capability of its own needs it, even with a Skill it cannot save.
    with_browser = replace(catalog, candidates=(*catalog.candidates, AgentCapabilityCandidate(
        catalog_id="mcp:chrome", kind=AgentCapabilityKind.MCP_ACTION, ref="chrome", name="Chrome",
        metadata={"server_key": "chrome"})))
    assert agents_designer.platforms_out_of_reach(["outlook", "xiaohongshu"], [], with_browser) == ["outlook", "xiaohongshu"]
    assert agents_designer.platforms_out_of_reach(["outlook"], ["mcp:chrome chrome"], with_browser) == []


def test_a_skill_whose_dependencies_are_not_offered_here_is_not_for_a_matcher_to_choose():
    catalog = _platform_context().catalog
    scanned = {row.get("id") for row in catalog.scan_payload()}
    assert {"skill:G", "skill:F", "skill:R"} <= scanned and "skill:O" not in scanned
    # An exact binding still resolves against it, and says what is missing.
    assert catalog.resolve(["skill:O"]).setup_required[0]["setup_kind"] == "skill_dependency_unavailable"


def test_matching_is_told_to_keep_each_named_platform_and_no_other():
    fields = _fields_with_spec()
    fields["_build_spec"]["agents"][1]["integrations"] = ["gmail"]
    intent = agents_designer.default_intent(part_designers()["agents"].context_from_draft(fields), "review")
    assert "Works on gmail: keep for each" in intent and "Select no other platform's" in intent
    assert "worked through mcp:chrome" in intent


async def test_a_sent_back_match_stays_with_its_service_whatever_design_it_had(monkeypatch):
    from packages.core.ai.tools import workspace_arch_tools as tools
    from packages.core.ai.tools.workspace_arch_tools import _agent_capability_catalog_fingerprint
    from packages.core.services import agent_generator, workspace_agents_designer as agents

    calls: list[str] = []

    async def match(*, prompt, **_kwargs):
        calls.append(prompt)
        return SimpleNamespace(selected_catalog_ids=("capability:x",), status=SimpleNamespace(value="ready"),
                               setup_required=())

    monkeypatch.setattr(agent_generator, "match_agent_capabilities", match)
    existing = "01J0000000000000000000AGNT"
    fields = _fields_with_spec()
    designer = part_designers()["agents"]
    context = designer.context_from_draft(fields)
    context.catalog = SimpleNamespace(prompt_payload=lambda: [], candidates=[], selectable_candidates=lambda: [])
    context.entity_agents = [{"id": existing, "name": "Reviewer"}]
    catalog = _agent_capability_catalog_fingerprint(context.catalog)

    def plan(key, intent, labels):
        return {**_agent(context, key, labels=labels)["plan"], "service_key": key, "intent": intent, "catalog_fingerprint": catalog,
                "context_fingerprint": context.capability_fingerprint(key, intent)}

    # A sharper intent than the default, and a service that reused an Agent: both keep their match.
    writing = plan("writing", "writes in the brand voice", ("tool:write Write",))
    review = plan("review", "", ("tool:read Read files",))
    agents.reuse_matches(context, {"value": {"agents": [
        {**_agent(context, "writing"), "plan": writing},
        {"service_key": "review", "existing_agent_id": existing, "plan": review}]}})
    await agents.prematch_services(context, 3)
    assert calls == []

    state: dict = {}
    executor = agents.agents_designer_executor(context, state)
    read = {row["service_key"]: row for row in json.loads(await executor("ag_read_context", {}))["services"]}
    assert read["writing"]["matched_capabilities"]["intent"] == "writes in the brand voice"
    assert read["review"]["missing_deliverables"] == ["docx"]
    submitted = json.loads(await executor("ag_submit_candidate", {"agents": [
        {key: value for key, value in _agent(context, "writing").items() if key != "plan"},
        {"service_key": "review", "existing_agent_id": existing}]}))
    assert submitted["ok"] is True, submitted
    rows = {row["service_key"]: row for row in state["candidate"]["agents"]}
    assert rows["writing"]["plan"]["intent"] == "writes in the brand voice"
    assert rows["review"]["plan"]["capability_ids"] == ["tool:x"]

    # A reused Agent's match is kept for the next revision, never stored as a plan to build from.
    draft = SimpleNamespace(fields={**fields, "_candidates": {}})
    parts.keep_candidate(draft.fields, "agents", {"value": state["candidate"]})

    async def load(*_args):
        return draft

    async def persist(*_args):
        pass

    async def saved(*_args, **_kwargs):
        return json.dumps({"ok": True})

    @asynccontextmanager
    async def phase():
        yield

    monkeypatch.setattr(tools, "_load_draft", load)
    monkeypatch.setattr(tools, "_persist", persist)
    monkeypatch.setattr(tools, "_request_custom_agent", saved)
    monkeypatch.setattr(tools, "_propose_agent_mapping", saved)
    _, failure = await agents._apply_agents(None, {"value": state["candidate"]}, entity_id="ent-1", user_id="user-1",
                                            draft_id="draft-1", draft_phase=phase)
    assert failure is None
    stored = draft.fields[tools._AGENT_CAPABILITY_PLANS_FIELD]
    assert [row["service_key"] for row in stored] == ["writing"]


@pytest.mark.parametrize("service_keys", [("writing", "review"), ("catalog", "images")])
async def test_accepting_agents_retries_only_the_failed_service_after_partial_success(monkeypatch, service_keys):
    from packages.core.ai.tools import workspace_arch_tools as tools

    first_key, retry_key = service_keys
    fields = {"services": [{"service_key": key, "name": key.title()} for key in service_keys],
              "_build_spec": {"version": build.SPEC_VERSION, "progress": {"agents": "candidate"}}}
    context = part_designers()["agents"].context_from_draft(fields)
    candidate, errors, _ = context.check({"agents": [
        *(_agent(context, key) for key in service_keys),
    ]})
    assert errors == []
    parts.keep_candidate(fields, "agents", {"value": candidate})
    draft = SimpleNamespace(fields=fields)
    calls = []

    async def load(*_args):
        return draft

    async def persist(*_args):
        pass

    async def request(*_args, **kwargs):
        key = kwargs["service_key"]
        calls.append(key)
        if key == retry_key and calls.count(key) == 1:
            return json.dumps({"ok": False, "error": "temporary provider failure"})
        return json.dumps({"ok": True, "agent_name": key})

    @asynccontextmanager
    async def phase():
        yield

    monkeypatch.setattr(tools, "_load_draft", load)
    monkeypatch.setattr(tools, "_persist", persist)
    monkeypatch.setattr(tools, "_request_custom_agent", request)
    first = json.loads(await tools._accept_parts(
        None, entity_id="ent-1", user_id="user-1", draft_id="draft-1", draft_phase=phase, parts=["agents"],
    ))
    assert first["ok"] is False
    waiting = parts.pending_candidates(draft.fields)["agents"]
    assert waiting["applied_services"] == [first_key] and len(waiting["value"]["agents"]) == 2
    second = json.loads(await tools._accept_parts(
        None, entity_id="ent-1", user_id="user-1", draft_id="draft-1", draft_phase=phase, parts=["agents"],
    ))
    assert second["ok"] is True and calls == [first_key, retry_key, retry_key]
    assert "agents" not in parts.pending_candidates(draft.fields)
    assert draft.fields["_build_spec"]["progress"]["agents"] == "accepted"


@pytest.mark.parametrize("net, error", [
    ({"name": "Brand voice", "purpose": "How we write.", "linked_service_keys": ["writing"]}, "would start empty"),
    ({"name": "Brand voice", "purpose": "How we write.", "linked_service_keys": ["nope"],
      "starter_outline": ["Tone", "Words we avoid", "Examples"]}, "unknown services"),
    ({"name": "Other", "purpose": "Something else.", "linked_service_keys": ["writing"],
      "starter_outline": ["A", "B", "C"]}, "'brand' of the spec has no net"),
])
def test_every_knowledge_net_starts_with_documents(net, error):
    designer = part_designers()["knowledge"]
    _, errors, _ = designer.check(designer.context_from_draft(_fields_with_spec()), {"nets": [net]})
    assert any(error in message for message in errors), errors


def _report_fields():
    from packages.core.services.workspace_workflow_designer import WorkflowDesignContext, run_pattern

    fields = _fields_with_spec()
    library: dict = {}
    _, result = run_pattern(WorkflowDesignContext.from_draft_fields(fields), library, "wf_pattern_report_stat", REPORT)
    fields["workflows"] = result["workflows"]
    fields["_automations_needed"] = result["automations"]
    return fields


@pytest.mark.parametrize("cadence, expected", [
    ({"kind": "weekly", "days": [1], "at": "09:00"}, {"cron_expr": "0 9 * * 1"}),
    ({"kind": "monthly", "day_of_month": 1, "at": "08:30"}, {"cron_expr": "30 8 1 * *"}),
    ({"kind": "every_minutes", "minutes": 15}, {"every_seconds": 900.0}),
    ({"kind": "as_needed"}, {"cron_expr": "0 9 * * 1"}),
])
def test_automations_are_scheduled_from_checked_cadences(cadence, expected):
    designer = part_designers()["automations"]
    context = designer.context_from_draft(_report_fields())
    candidate, errors, _ = designer.check(context, {"automations": [{
        "key": "weekly_report", "workflow": "weekly_report", "description": "Report the week's numbers.",
        "cadence": cadence}]})
    assert errors == [], errors
    row = candidate["entries"][0]
    assert designer.check(context, candidate)[1] == []  # checked again as submitted when accepted
    assert {key: row.get(key) for key in expected} == expected and row["timezone"] == "Asia/Shanghai"
    assert row["scheduled_job"]["execution_target"] == {"workflow_slug": "weekly_report"}


def test_a_job_cannot_run_a_workflow_creation_never_binds():
    from packages.core.blueprints.installer import validate_portable_recipe_resources

    fields = _report_fields()
    workflow = {**fields["workflows"][0], "trigger_type": "schedule"}
    job = {"job_id": "weekly", "execution_type": "workflow", "schedule_kind": "cron", "cron_expr": "0 9 * * 1", "timezone": "UTC",
           "execution_target": {"workflow_slug": workflow["slug"]}}
    with pytest.raises(Exception, match="never bound"):
        validate_portable_recipe_resources({"workflows": [workflow], "scheduled_jobs": [job]})


def test_a_needed_schedule_or_named_routine_cannot_be_left_out():
    designer = part_designers()["automations"]
    context = designer.context_from_draft(_report_fields())
    _, errors, _ = designer.check(context, {"automations": [{
        "key": "monthly_review", "service_key": "review", "description": "Review the month with the person.",
        "cadence": {"kind": "cron", "cron_expr": "0 9 1 * *"}}]})
    assert any("cadence.kind is one of" in message for message in errors), errors
    _, errors, _ = designer.check(context, {"automations": [{
        "key": "monthly_review", "service_key": "review", "description": "Review the month with the person.",
        "cadence": {"kind": "monthly", "at": "09:00"}}]})
    assert any("'weekly_report' must run on a schedule" in message for message in errors), errors
    assert any("'每周一出周报'" in message for message in errors), errors
    # A Workflow's own schedule may do a planned Automation's work, named once instead of scheduled twice.
    _, errors, _ = designer.check(context, {"automations": [{
        "key": "report_worker", "workflow": "weekly_report", "description": "Report the week's numbers.",
        "cadence": {"kind": "as_needed"}, "covers": ["weekly_report"]}]})
    assert errors == [], errors


# ── Waves ───────────────────────────────────────────────────────────────────

def _fake(part, behave):
    return replace(part_designers()[part], run=behave)


async def _wave(*jobs, **kwargs):
    return await design_wave(list(jobs), entity_id="ent-1", user_id=None, workspace_id=None, surface=None, **kwargs)


def _done(notes):
    return PartDesignResult(candidate={"done": notes}, warnings=[], notes=notes, attempts=1)


async def test_a_wave_runs_its_designers_at_once_and_one_failure_stops_no_other(monkeypatch):
    monkeypatch.setattr(parts, "DESIGN_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(parts, "DESIGN_STAGGER_SECONDS", 0)
    running, peak, calls = 0, 0, {"knowledge": 0, "workflows": 0}

    async def slow(context, **_kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return _done(context)

    async def flaky(context, **_kwargs):
        calls["knowledge"] += 1
        if calls["knowledge"] == 1:
            raise RuntimeError("provider 503")
        return await slow(context)

    async def broken(_context, **_kwargs):
        calls["workflows"] += 1
        raise RuntimeError("provider 503")

    outcomes = await _wave(DesignJob(_fake("agents", slow), "agents", "b"), DesignJob(_fake("knowledge", flaky), "knowledge", "b"),
                           DesignJob(_fake("workflows", broken), "workflows", "b"))
    assert [outcome.job.context for outcome in outcomes] == ["agents", "knowledge", "workflows"]
    assert outcomes[0].result.notes == "agents" and outcomes[1].result.notes == "knowledge"
    # A technical failure is tried once more, then reported as the outcome, not raised.
    assert (outcomes[1].attempts, outcomes[2].attempts, calls["workflows"]) == (2, 2, 2)
    assert outcomes[2].result is None and "503" in outcomes[2].error
    assert peak >= 2


async def test_a_stuck_provider_cannot_hold_the_wave_and_a_rate_limit_makes_the_rest_wait(monkeypatch):
    monkeypatch.setattr(parts, "DESIGN_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(parts, "DESIGN_STAGGER_SECONDS", 0)

    async def stuck(_context, **_kwargs):
        await asyncio.sleep(60)

    started = asyncio.get_running_loop().time()
    outcomes = await asyncio.wait_for(_wave(
        DesignJob(_fake("agents", stuck), "agents", "b"),
        DesignJob(_fake("knowledge", stuck), "knowledge", "b"), timeout=2, concurrency=1,
    ), timeout=3)
    assert all(outcome.error for outcome in outcomes) and asyncio.get_running_loop().time() - started < 3

    running, peak, limited = 0, 0, {"done": False}

    async def limit_once(context, **_kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running) if limited["done"] else peak
        try:
            if not limited["done"]:
                limited["done"] = True
                raise RuntimeError("429 Too Many Requests")
            await asyncio.sleep(0.05)
            return _done(context)
        finally:
            running -= 1

    jobs = [DesignJob(_fake(part, limit_once), part, "b") for part in ("agents", "knowledge", "workflows")]
    outcomes = await _wave(*jobs)
    assert all(outcome.result is not None for outcome in outcomes) and peak == 1


async def test_a_hung_designer_run_is_stopped_and_run_again_saying_where_it_waited(monkeypatch, caplog):
    """Regression (local build eval 2026-11-19): a workflows designer's model request hung
    and its stream deadlines never fired, so two of two builds waited the whole 900 s wave."""
    monkeypatch.setattr(parts, "DESIGN_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(parts, "DESIGN_STAGGER_SECONDS", 0)
    monkeypatch.setattr(parts, "DESIGN_RUN_TIMEOUT_SECONDS", 0.2)
    runs, recorded = {"workflows": 0}, []

    async def hangs_once(context, **_kwargs):
        runs["workflows"] += 1
        if runs["workflows"] == 1:
            await asyncio.Event().wait()
        return _done(context)

    async def quick(context, **_kwargs):
        return _done(context)

    async def record(outcome):
        recorded.append((outcome.job.context, runs["workflows"]))

    caplog.set_level("WARNING", logger=parts.logger.name)
    started = asyncio.get_running_loop().time()
    outcomes = await _wave(DesignJob(_fake("workflows", hangs_once), "workflows", "b"),
                           DesignJob(_fake("agents", quick), "agents", "b"), on_outcome=record, timeout=5)
    assert [outcome.result.notes for outcome in outcomes] == ["workflows", "agents"]
    assert outcomes[0].attempts == 2 and asyncio.get_running_loop().time() - started < 2
    # The quick part is recorded while the hung one still waits, not when the slowest ends.
    assert recorded == [("agents", 1), ("workflows", 2)]
    stopped = next(record.getMessage() for record in caplog.records if "designer run 1 failed" in record.getMessage())
    assert "waiting at" in stopped and "hangs_once" in stopped and "no model request was made" in stopped


async def test_a_designer_whose_model_call_fails_runs_again_and_its_steps_reach_the_lead(monkeypatch):
    """A failed model call used to come back as a design note ("Sorry, the request failed") for the lead."""
    from packages.core.ai import agentic_loop as loop
    from packages.core.ai.runtime.surfaces import ChatSurface

    monkeypatch.setattr(parts, "DESIGN_RETRY_DELAY_SECONDS", 0)
    calls = {"n": 0}

    async def complete(messages, tools, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return "", [], {"error": "peer closed connection without sending complete message body", "total": 1}
        if calls["n"] == 2:
            return "", [{"id": "call_1", "name": "app_read_context", "arguments": {}}], {"total": 1}
        return "done", [], {"total": 1}

    async def read(_name, _args):
        return json.dumps({"ok": True})

    monkeypatch.setattr(loop, "runtime_execute_agentic_round_tool_completion", complete)
    designer = replace(part_designers()["app"], run=None, executor=lambda _context, _state: read,
                       revise_note=lambda _context: None)
    steps: list[dict] = []
    with parts.design_activity_scope(steps.append):
        [outcome] = await design_wave([DesignJob(designer, None, "Show the dishes by name")], entity_id="entity",
                                      user_id=None, workspace_id=None,
                                      surface=ChatSurface.WORKSPACE_DRAFT_ARCHITECT)
    assert outcome.error is None and outcome.attempts == 2
    assert [(step["name"], step.get("summary"), step["ok"]) for step in steps] == [
        ("designing", {"attempt": 1}, None), ("designing", {"attempt": 2}, None),
        ("app_read_context", None, None), ("app_read_context", None, True), ("designed", None, True)]
    assert {step["part"] for step in steps} == {"app"}


async def test_a_page_follows_a_turn_it_does_not_stream_step_by_step():
    """Regression (local build eval 2026-11-19): after Create the build ran on a worker
    and the page showed "..." for 19 minutes; the person could not see one designer hung."""
    from packages.core.services import workspace_draft_activity as feed

    run_id = feed.activity_run_id(generate_ulid(), "run-1")
    activity = feed.TurnActivity(run_id)
    activity.tool_start("ws_get_draft", {})
    activity.tool_end("ws_get_draft", json.dumps({"ok": True}), 12, {})
    activity.tool_start("ws_design_parts", {})
    with parts.design_activity_scope(activity.designer):
        parts.report_design_activity("agents", "designing", attempt=1)
        parts.report_design_activity("workflows", "designing", attempt=1)
        parts.report_design_activity("workflows", "wf_submit_candidate", ok=False)
        parts.report_design_activity("agents", "designed", ok=True)
    await activity.close()

    rows = await feed.read_activity(run_id)
    assert [(row.get("part"), row["name"], row.get("ok")) for row in rows] == [
        (None, "ws_get_draft", True), (None, "ws_design_parts", None),
        ("agents", "designed", True), ("workflows", "wf_submit_candidate", False)]
    # A part's row keeps its place while it shows what the designer does now.
    assert rows[2]["step"] < rows[3]["step"]
    assert await feed.read_activity(feed.activity_run_id(generate_ulid(), "none")) == []


async def test_a_designer_that_cannot_run_hands_its_part_to_the_lead_silently(monkeypatch):
    from packages.core.ai.tools import workspace_arch_tools as tools

    fields = _fields_with_spec()
    draft = SimpleNamespace(fields=fields)

    async def load(*_args):
        return draft

    async def persist(_db, _draft):
        return None

    async def broken(_context, **_kwargs):
        raise RuntimeError("upstream connect error 503")

    monkeypatch.setattr(tools, "_load_draft", load)
    monkeypatch.setattr(tools, "_persist", persist)
    monkeypatch.setattr(parts, "DESIGN_RETRY_DELAY_SECONDS", 0)
    designers = dict(part_designers())
    monkeypatch.setattr(parts, "part_designers", lambda: {**designers, "knowledge": replace(designers["knowledge"], run=broken)})
    reply = json.loads(await tools._design_parts(None, entity_id="ent-1", draft_id="draft-1",
                                                 parts=[{"part": "knowledge"}]))
    assert reply["ok"] is True and reply["parts"]["knowledge"]["status"] == "lead"
    assert "ws_attach_knowledge" in reply["parts"]["knowledge"]["next"] and "503" not in json.dumps(reply)
    assert draft.fields["_build_spec"]["progress"]["knowledge"] == "lead"
    # A part that depends on one not done yet waits.
    reply = json.loads(await tools._design_parts(None, entity_id="ent-1", draft_id="draft-1",
                                                 parts=[{"part": "automations"}]))
    assert reply["parts"]["automations"]["status"] == "waiting"


async def test_a_long_design_keeps_telling_the_stream_it_is_alive(monkeypatch):
    """Regression (jr acceptance 2026-11-04): one designer model call took 297 s
    and the wave sent nothing, so the stall watchdog killed a working turn after
    7 minutes. Its own timeout bounds a wave; while it runs, the stream hears."""
    from packages.core.ai.runtime.workspace_drafts import runtime_workspace_architect_tool_executor
    from packages.core.ai.tools import workspace_arch_tools as tools

    monkeypatch.setattr(parts, "DESIGN_KEEPALIVE_SECONDS", 0.01)
    events: list[str] = []

    async def stream(event: str, _payload: dict) -> None:
        events.append(event)

    class Turn:
        async def lock(self):
            return None

        async def release(self):
            return None

    async def slow(context, **_kwargs):
        await asyncio.sleep(0.1)
        return _done(context)

    async def command(_db, *, draft_phase, **_kwargs):
        await _wave(DesignJob(_fake("app", slow), "app", "b"), keepalive=tools._draft_keepalive(draft_phase))
        return json.dumps({"ok": True})

    monkeypatch.setitem(tools.HANDLERS, "ws_design_app_view", command)
    executor = runtime_workspace_architect_tool_executor(
        None, draft_id="draft-1", entity_id="ent-1", user_id="user-1", turn=Turn(), stream_handler=stream,
    )
    assert json.loads(await executor("ws_design_app_view", {"brief": "b"}))["ok"] is True
    assert events.count("tool_progress") >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["ws_design_app_view", "ws_design_parts"])
async def test_a_workspace_needing_an_app_is_not_ready_until_it_has_one_or_the_person_is_told(db_session, monkeypatch, via):
    """Regression (jr acceptance 2026-11-04): the App design was lost with its
    turn; lint passed, the draft became ready and nobody heard about it."""
    from packages.core.ai.tools import workspace_arch_tools as tools
    from packages.core.services import workspace_draft_service as drafts

    flow = {"slug": "plan_campaign", "name": "Plan", "steps": [{"id": "start", "type": "trigger", "next": []}]}
    fields = {**_fields_with_spec(), "workflows": [flow]}
    draft = WorkspaceDraft(entity_id=generate_ulid(), user_id=generate_ulid(), status="active",
                           fields=fields, messages=[{"role": "user", "content": "把推广做好"}], missing=[], ready=False)
    db_session.add(draft)
    await db_session.commit()
    owner = {"entity_id": draft.entity_id, "user_id": draft.user_id, "draft_id": draft.id}

    async def app_issues() -> list[dict]:
        lint = json.loads(await tools._lint_draft(db_session, **owner))
        return [issue for issue in lint["issues"] if issue["where"] == "app_view"]

    async def blocks_ready() -> bool:
        return "app_view" in (await tools._mark_ready(db_session, **owner))

    async def broken(_context, **_kwargs):
        raise RuntimeError("upstream connect error 503")

    # The lost design left nothing: the next lint sends the Architect back to it.
    assert [issue["severity"] for issue in await app_issues()] == ["P0"] and await blocks_ready()

    designers = dict(part_designers())
    monkeypatch.setattr(parts, "part_designers", lambda: {**designers, "app": replace(designers["app"], run=broken)})
    monkeypatch.setattr(parts, "DESIGN_RETRY_DELAY_SECONDS", 0)

    async def design_fails() -> None:
        if via == "ws_design_app_view":
            await tools._design_app_view(db_session, **owner, brief="b")
            return
        stored = dict(draft.fields)
        stored["_build_spec"] = {**stored["_build_spec"], "progress": {
            part: "accepted" for part in stored["_build_spec"]["progress"]}}
        stored["_build_spec"]["progress"]["app"] = "pending"
        draft.fields = stored
        reply = json.loads(await tools._design_parts(db_session, **owner, parts=[{"part": "app", "brief": "b"}]))
        assert reply["parts"]["app"]["status"] == "lead"

    await design_fails()
    assert [issue["severity"] for issue in await app_issues()] == ["P0"]  # retried first
    await design_fails()
    assert [issue["severity"] for issue in await app_issues()] == ["P1"]  # then not blocking ...

    # ... and the person hears it plainly, once, in their language, whatever the Architect wrote.
    assert parts.app_design_gave_up(draft.fields)
    monkeypatch.setattr(drafts, "_refresh_missing_from_lint", _no_lint)

    async def replied(*_args, **_kwargs):
        return "草稿好了。"

    monkeypatch.setattr(drafts, "_architect_turn", replied)
    await db_session.commit()
    reply, _ = await drafts.process_draft_message(db_session, **owner, user_message="继续")
    assert reply.startswith("草稿好了。") and "标准页面" in reply
    reply, _ = await drafts.process_draft_message(db_session, **owner, user_message="好的")
    assert reply == "草稿好了。"

    # A page already there or nothing to run needs no design, and a design that lands clears the count.
    assert parts.missing_app_issue({"workflows": [flow], "app_view": {"hero": {}}}) is None
    assert parts.missing_app_issue({"workflows": [{**flow, "internal": True}]}) is None
    waiting = {"workflows": [flow], parts.DESIGN_FAILURES_FIELD: {"app": 2}}
    parts.keep_candidate(waiting, "app", {"value": {}})
    assert not parts.app_design_gave_up(waiting) and parts.missing_app_issue(waiting)["severity"] == "P0"
    assert waiting[parts.DESIGN_FAILURES_FIELD] == {}


async def test_a_blueprints_page_is_its_authors_choice_even_when_it_has_none(db_session, monkeypatch):
    from packages.core.ai.tools import workspace_arch_tools as tools
    from packages.core.services import workspace_draft_service as drafts

    flow = {"slug": "plan_campaign", "name": "Plan", "steps": [{"id": "start", "type": "trigger", "next": []}]}
    fields = {"workflows": [flow], parts.DESIGN_FAILURES_FIELD: {"app": parts.APP_DESIGN_TRIES}}
    draft = SimpleNamespace(fields=fields, applied_blueprint_id="blueprint-1", messages=[])

    async def load(*_args):
        return draft

    monkeypatch.setattr(tools, "_load_draft", load)
    lint = json.loads(await tools._lint_draft(db_session, entity_id=generate_ulid(), user_id=generate_ulid(), draft_id="d"))
    assert not [issue for issue in lint["issues"] if issue["where"] == "app_view"]
    assert drafts._app_gap_note(draft) is None


async def test_a_weekly_routine_nothing_schedules_is_reported(db_session, monkeypatch):
    """Staging 2026-11-09: a restaurant draft had weekly_content and weekly_review_replies, and no schedule."""
    from packages.core.ai.tools import workspace_arch_tools as tools

    def flow(slug, name):
        return {"slug": slug, "name": name, "steps": [{"id": "start", "type": "trigger", "next": []}]}

    # A record collection's entry is opened by a person, whatever its name says (bakery 2026-11-20:
    # store_daily_records_add was asked for a daily schedule, and the confirmed plan came back changed).
    from packages.core.blueprints.workflow_patterns import RecordField, record_collection_flows

    entered = record_collection_flows(
        slug="store_daily_records", item_type="store_daily_record", item_word="record", title_field="day",
        fields=[RecordField(key="day", label="日期", kind="text", required=True)])["workflows"]
    fields = {"workflows": [flow("weekly_content", "Plan the week"), flow("dish_add", "Add a dish"), *entered,
                            flow("monthly_report", "每月营销报告"), flow("reviews", "每周点评回复")],
              "scheduled_jobs": [{"job_id": "monthly", "execution_target": {"type": "workflow",
                                                                            "workflow_slug": "monthly_report"}}]}
    draft = SimpleNamespace(fields=fields, applied_blueprint_id=None, messages=[])

    async def load(*_args):
        return draft

    monkeypatch.setattr(tools, "_load_draft", load)
    lint = json.loads(await tools._lint_draft(db_session, entity_id=generate_ulid(), user_id=generate_ulid(), draft_id="d"))
    unscheduled = sorted(issue["where"] for issue in lint["issues"] if "no schedule runs it" in issue["message"])
    assert unscheduled == ["workflows.reviews", "workflows.weekly_content"]


# ── End to end ──────────────────────────────────────────────────────────────

def _with_drafted_page(fields: dict) -> dict:
    """``fields`` as ws_draft_page leaves them: the plan's Workflows and page designed and the page shown."""
    from packages.core.services.workspace_page_draft import record_page_version

    for part in ("workflows", "app"):
        build.set_progress(fields, part, "accepted")
    fields.setdefault("app_view", {"layout": "feature", "title": "Article studio"})
    record_page_version(fields)
    return fields


def _scripted(scripts, before=None):
    """Stand in for each designer's model: run its real tools with the given calls."""
    async def run(designer, context, **_kwargs):
        if before is not None:
            await before(designer.part)
        state: dict = {}
        tools = designer.executor(context, state)
        replies = []
        for name, args in scripts[designer.part]:
            replies.append(json.loads(await tools(name, args(replies) if callable(args) else args)))
            assert replies[-1].get("ok", True) is not False, (designer.part, name, replies[-1])
        return PartDesignResult(candidate=state.get("candidate"), warnings=state.get("warnings") or [],
                                notes=f"scripted {designer.part}", attempts=state.get("attempts", 0),
                                details=state.get("details") or {}, state=state)
    return run


async def test_a_spec_is_designed_in_parallel_waves_accepted_and_created(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan (spec) first, with the page it gives the person: its Workflows and App page are designed
    while the plan waits, and they confirm both. Then wave 1 (Agents, Knowledge, Automations) with no Draft
    lock held, accept, and the Workspace is created with no further click."""
    from packages.core.ai.runtime.workspace_drafts import runtime_workspace_architect_tool_executor
    from packages.core.models.document import DocumentGroup
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.user import Entity, User, UserMembership
    from packages.core.models.workflow import WorkflowDefinition
    from packages.core.services import (
        agent_generator,
        workspace_agents_designer,
        workspace_app_designer,
        workspace_workflow_designer,
    )
    from packages.core.services.workspace_draft_service import (
        TURN_REQUEST_FIELD,
        DraftTurn,
        WorkspaceDraftPlanNotReadyError,
        plan_state,
        request_build,
    )
    from packages.core.services.workspace_setup_service import DEFAULT_FIELDS
    from packages.core.tasks import workspace_draft_tasks

    from packages.core.governance.approval_policy_service import account_defaults

    entity_id, user_id = generate_ulid(), generate_ulid()
    db_session.add_all([
        Entity(id=entity_id, name="Article studio account", settings={"approval_defaults": account_defaults()}),
        User(id=user_id, entity_id=entity_id, email=f"{user_id}@example.test", password_hash="x", role="owner",
             status="active"),
        UserMembership(user_id=user_id, entity_id=entity_id, role="owner", status="active"),
    ])
    draft = WorkspaceDraft(id=generate_ulid(), entity_id=entity_id, user_id=user_id, messages=[], missing=[],
                           ready=False, status="active", fields={
                               **dict(DEFAULT_FIELDS), "name": "Article studio", "kind": "content",
                               "operating_context": "A small publisher.", "primary_work": "Weekly articles.",
                               "services": [{key: row[key] for key in ("service_key", "name", "description")}
                                            for row in SERVICES], "agent_mappings": [], "goals": [], "stats": []})
    db_session.add(draft)
    await db_session.commit()
    sessions = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("packages.core.database.async_session", sessions)

    async def match(*, capability_catalog, **_kwargs):
        # The provider boundary: the matcher selects one capability of the real catalog a service Agent may hold.
        return capability_catalog.resolve([next(candidate.catalog_id for candidate in capability_catalog.candidates
                                                if candidate.catalog_id.startswith("capability:")
                                                and CORE_CAPABILITIES[candidate.ref].risk_level != "admin")])

    monkeypatch.setattr(agent_generator, "match_agent_capabilities", match)
    seen: dict = {}

    async def meanwhile(part):
        if part != "knowledge":
            return
        # While designers run, another connection locks the Draft at once and the person edits it.
        async with sessions() as other:
            row = (await other.execute(select(WorkspaceDraft).where(WorkspaceDraft.id == draft.id)
                                       .with_for_update(nowait=True))).scalar_one()
            row.fields = {**row.fields, "name": "Weekly article studio"}
            await other.commit()
            seen["locked"] = True

    def agent(service_key):
        return {"service_key": service_key, "agent_name": f"{service_key.title()} Agent",
                "system_prompt": f"An expert {service_key} worker who plans, drafts and checks articles carefully. " * 3}

    scripts = {
        "agents": [("ag_read_context", {}), ("ag_match_capabilities", {"service_key": "writing"}),
                   ("ag_match_capabilities", {"service_key": "review", "intent": "saves Word docx files"}),
                   ("ag_submit_candidate", {"agents": [agent("writing"), agent("review")]})],
        "knowledge": [("kn_read_context", {}), ("kn_submit_candidate", {"nets": [{
            "key": "brand", "name": "Brand voice", "purpose": "How the publisher writes.",
            "linked_service_keys": ["writing"], "starter_outline": ["语气", "禁用词", "范例"]}]})],
        "workflows": [("wf_read_context", {}), ("wf_pattern_report_stat", REPORT),
                      ("wf_submit_candidate", {"use_patterns": ["weekly_report"]})],
        "automations": [("au_read_context", {}), ("au_submit_candidate", {"automations": [{
            "key": "weekly_report", "workflow": "weekly_report", "description": "Report the week's numbers.",
            "said": "每周一出周报", "cadence": {"kind": "weekly", "days": [1], "at": "09:00"}}]})],
        "app": [("app_read_context", {}), ("app_submit_candidate", {"app_view": {
            "title": "Article studio", "hero": "workflow:weekly_report",
            "icons": {"service:review": "checklist", "service:writing": "document", "workflow:weekly_report": "report"},
            # The numbers its report records are on the page.
            "sections": [{"block": "actions"}, {"block": "metrics", "items": ["stat:articles_published"]}]},
            "recipes": []})],
    }
    scripted = _scripted(scripts, before=meanwhile)
    monkeypatch.setattr(parts, "run_part_designer", scripted)
    for module in (workspace_agents_designer, workspace_workflow_designer, workspace_app_designer):
        monkeypatch.setattr(module, "run_part_designer", scripted)
    # The spec says review makes docx; the stand-in matcher selects no such capability.
    spec = _spec(agents=[{"service_key": "writing", "role": "Writes"}, {"service_key": "review", "role": "Edits"}])

    turn = DraftTurn(db_session, draft_id=draft.id, entity_id=entity_id, user_id=user_id)
    await turn.claim(wait_seconds=0)
    await db_session.commit()
    run = runtime_workspace_architect_tool_executor(db_session, draft_id=draft.id, entity_id=entity_id,
                                                    user_id=user_id, turn=turn, plan_first=True)

    async def call(name, **args):
        return json.loads(await run(name, {"draft_id": draft.id, **args}))

    committed = await call("ws_commit_build_spec", **spec)
    assert committed["ok"] is True and committed["mode"] == "team", committed
    # The plan is saved; only its page is designed before the person confirms it.
    assert committed["plan"] == "saved" and "Call ws_draft_page now" in committed["next"]
    # Whatever the turn was offered, a tool that builds is refused until then.
    for name in ("ws_design_parts", "ws_propose_workflow", "ws_mark_ready"):
        refused = await call(name)
        assert refused["ok"] is False and "has not confirmed" in refused["error"], (name, refused)
    refused = await call("ws_design_parts", parts=[{"part": "agents"}], _preview=True)
    assert refused["ok"] is False and "has not confirmed" in refused["error"], refused
    # What the page is shown with is written once for it, in one model call.
    asked_for: list[dict] = []

    async def write_samples(messages, **_kwargs):
        slots = json.loads(messages[-1]["content"])
        asked_for.append(slots)
        return SimpleNamespace(content=json.dumps({
            "records": {slot["slot"]: [{"title": f"Spring piece {n}", "summary": "Ready for Friday.",
                                        "values": {name: 7 if kind == "number" else "Two drafts in"
                                                   for name, kind in slot["fields"].items()}} for n in (1, 2)]
                        for slot in slots["records"]},
            "stats": {stat["key"]: 17 for stat in slots["stats"]},
            "results": {row["section"]: {"title": "This week's articles", "summary": "Three went out."}
                        for row in slots["results"]},
        }))

    monkeypatch.setattr("packages.core.ai.runtime.completions.runtime_execute_text_completion", write_samples)
    drafted = await call("ws_draft_page")
    assert drafted["ok"] is True and drafted["designed"] == ["app", "workflows"], drafted
    assert drafted["page_version"] == 1 and drafted["changes"] == []
    await db_session.commit()
    stored = await db_session.get(WorkspaceDraft, draft.id, populate_existing=True)
    assert {part: state for part, state in stored.fields["_build_spec"]["progress"].items() if state == "accepted"} == {
        "workflows": "accepted", "app": "accepted"}
    # The page beside the plan is read as the App page reads itself, with sample records, and nothing is kept.
    from packages.core.models.workspace import Workspace
    from packages.core.services.workspace_page_preview import read_draft_page

    async with sessions() as reading:  # as the route reads it: its own session, rolled back
        shown = await read_draft_page(reading, draft=await reading.get(WorkspaceDraft, draft.id),
                                      user=await reading.get(User, user_id), locale="en")
    assert shown["view"]["title"] == "Article studio" and "metrics" in shown["sections"], shown["view"]
    metrics = json.dumps(shown["sections"]["metrics"], default=str)
    assert "Articles published" in metrics, metrics
    # A sample number reads as measured: what will measure it is the build's, not missing configuration.
    assert "configuration_error" not in metrics and "not_assessed" not in metrics, metrics
    # It shows the figure written for it, marked as a sample, and the records written for the page.
    assert len(asked_for) == 1 and asked_for[0]["stats"], asked_for
    tiles = [item for item in shown["sections"]["metrics"]["items"] if item["kind"] == "stat"]
    assert tiles and all(item["value"] == 17 and item["sample"] and item["updated_at"] is None for item in tiles), tiles
    assert (await db_session.execute(select(Workspace).where(Workspace.entity_id == entity_id))).scalars().all() == []
    assert (await db_session.execute(select(WorkflowDefinition).where(
        WorkflowDefinition.entity_id == entity_id))).scalars().all() == []
    # The person asks for a change: the next version says what changed.
    scripts["app"][1][1]["app_view"]["title"] = "Your weekly articles"
    revised = await call("ws_draft_page", feedback="Call it your weekly articles")
    assert revised["ok"] is True and revised["designed"] == ["app"] and revised["page_version"] == 2, revised
    assert revised["changes"] == [{"what": "page", "key": "title", "change": "changed",
                                   "title": "Your weekly articles"}], revised
    await db_session.commit()
    stored = await db_session.get(WorkspaceDraft, draft.id, populate_existing=True)
    turn.finish(stored)
    await db_session.commit()

    # Create is refused while the plan itself is incomplete; what only the build supplies does not count.
    stored = await db_session.get(WorkspaceDraft, draft.id, populate_existing=True)
    stored.fields = {**stored.fields, "primary_work": ""}
    await db_session.commit()
    with pytest.raises(WorkspaceDraftPlanNotReadyError, match="primary_work"):
        await request_build(db_session, draft_id=draft.id, entity_id=entity_id, user_id=user_id)
    await db_session.commit()  # as the route does: the fresh check's findings are kept
    stored = await db_session.get(WorkspaceDraft, draft.id, populate_existing=True)
    state = plan_state(stored)
    assert {key: state[key] for key in ("phase", "confirmed", "missing", "ready")} == {
        "phase": "plan", "confirmed": False, "missing": ["primary_work"], "ready": False}
    assert state["page"]["version"] == 2 and state["page"]["asked"] == "Call it your weekly articles"
    stored.fields = {**stored.fields, "primary_work": "Weekly articles."}
    await db_session.commit()
    confirmed = await request_build(db_session, draft_id=draft.id, entity_id=entity_id, user_id=user_id)
    await db_session.commit()
    state = plan_state(confirmed)
    assert (state["phase"], state["confirmed"]) == ("building", True)
    build_request = confirmed.fields[TURN_REQUEST_FIELD]
    assert build_request["build"] is True and "confirmed the plan" in build_request["message"]
    assert confirmed.messages == []  # pressing Create puts no words in the person's mouth
    # Create approves the page they were shown with the plan.
    assert confirmed.fields["_plan_confirmed"]["page_version"] == 2

    # The worker's build turn, driven here tool by tool.
    stored = await db_session.get(WorkspaceDraft, draft.id, populate_existing=True)
    stored.fields = {key: value for key, value in stored.fields.items() if key != TURN_REQUEST_FIELD}
    await db_session.commit()
    turn = DraftTurn(db_session, draft_id=draft.id, entity_id=entity_id, user_id=user_id)
    await turn.claim(wait_seconds=0)
    await db_session.commit()
    run = runtime_workspace_architect_tool_executor(db_session, draft_id=draft.id, entity_id=entity_id,
                                                    user_id=user_id, turn=turn, plan_first=True)
    wave = await call("ws_design_parts")
    # The Workflows and the page were designed with the plan; the rest is built now.
    assert {part: row["status"] for part, row in wave["parts"].items()} == {
        "agents": "candidate", "knowledge": "candidate", "automations": "candidate"}, wave
    assert seen == {"locked": True}
    accepted = await call("ws_accept_parts", parts=["agents", "knowledge", "automations"])
    assert accepted["ok"] is True, accepted
    assert set(accepted["accepted"]["agents"]["agents"]) == {"writing", "review"}
    lint = await call("ws_lint_draft")
    assert "by_part" not in lint or not lint["by_part"].get("automations"), lint

    await db_session.commit()
    stored = await db_session.get(WorkspaceDraft, draft.id, populate_existing=True)
    assert stored.fields["name"] == "Weekly article studio"  # the person's edit during the wave is kept
    assert stored.fields["_build_spec"]["progress"] == {part: "accepted" for part in build.SPEC_PARTS}
    assert "_automations_needed" not in stored.fields and "_candidates" not in stored.fields
    turn.finish(stored)

    async def ready(_db, checked, **_kwargs):
        # Built is, here, having its App page.
        checked.ready = isinstance((checked.fields or {}).get("app_view"), dict)
        checked.status = "ready" if checked.ready else "active"
        return True
    monkeypatch.setattr("packages.core.services.workspace_draft_service._refresh_missing_from_lint", ready)
    stored.ready, stored.status = True, "ready"
    # The person chose a language for this Workspace while it was planned.
    stored.fields = {**stored.fields, "language": "zh", "_language_source": "asked"}
    draft_id = stored.id
    await db_session.commit()
    started = []

    async def start(_db, *, workspace_id, entity_id):
        started.append(workspace_id)

    monkeypatch.setattr("packages.core.services.workspace_setup_service.dispatch_workspace_post_commit", start)
    monkeypatch.setattr(workspace_draft_tasks, "async_session", sessions)
    told = []

    async def notify(entity, user, kind, title, **rest):
        told.append((user, kind, title, rest["link"], rest["workspace_id"]))

    monkeypatch.setattr("packages.core.services.notify.notify", notify)

    # The page is read on its Workspace before anyone sees it. One that fails there is not created:
    # it goes back to its designer with what it failed on, and the confirmed build goes on.
    from packages.core.models.workspace import Workspace
    from packages.core.services.workspace_part_designers import accept_candidate, keep_candidate, with_findings

    from packages.core.services import workspace_app_selfcheck

    page_reads: list[list[str]] = [["desk.list would show people an id in its name"]]
    read_page, self_check, reports = workspace_draft_tasks._page_failures, workspace_app_selfcheck.self_check_app_page, []

    async def checked(db, shown, **who):
        reports.append(await self_check(db, shown, **who))
        return reports[-1]

    monkeypatch.setattr(workspace_app_selfcheck, "self_check_app_page", checked)

    async def page_failures(db, **where):
        # The real read, as the creator, on the Workspace not yet committed.
        assert await read_page(db, **where) == [] and reports[-1]["counts"]["passed"] > 0, reports[-1:]
        return page_reads[0]

    monkeypatch.setattr(workspace_draft_tasks, "_page_failures", page_failures)
    # Its Workflows are rehearsed there too. One whose own step fails is held against that Workflow
    # until the step changes, and the same build goes on.
    from packages.core.services.workspace_draft_service import flow_proof_issues

    flow_reads = [{"workflow": "Weekly report", "slug": "weekly_report",
                   "message": "Workflow 'Weekly report' fails at its step 'Save'."}]
    rehearse = workspace_draft_tasks._flow_failures

    async def flow_failures(db, **where):
        # The real rehearsal, as the creator, on the Workspace not yet committed.
        assert await rehearse(db, **where) == []
        return flow_reads

    monkeypatch.setattr(workspace_draft_tasks, "_flow_failures", flow_failures)
    faults = []

    async def fault(**reported):
        faults.append((reported["code"], reported["context"]["failures"]))

    monkeypatch.setattr("packages.core.services.platform_faults.report_platform_fault", fault)
    assert await workspace_draft_tasks.create_confirmed_workspace(draft_id) is None
    db_session.expire_all()
    assert (await db_session.execute(select(Workspace).where(Workspace.entity_id == entity_id))).scalars().all() == []
    returned = await db_session.get(WorkspaceDraft, draft_id)
    assert not returned.ready and "app_view" not in returned.fields and (started, told) == ([], [])
    held = flow_proof_issues(returned.fields)
    assert [(issue["severity"], issue["where"]) for issue in held] == [("P0", "workflows.weekly_report")], held
    assert held[0]["message"].startswith(flow_reads[0]["message"])
    # A build turn later it no longer blocks, and a Workflow whose steps changed is judged by its next rehearsal.
    later = {**returned.fields, "_plan_confirmed": {**returned.fields["_plan_confirmed"], "builds": 3}}
    assert [issue["severity"] for issue in flow_proof_issues(later)] == ["P1"]
    changed = [{**row, "steps": [*row["steps"], {"id": "note", "type": "note"}]} for row in returned.fields["workflows"]]
    assert flow_proof_issues({**returned.fields, "workflows": changed}) == []
    assert returned.fields["_build_spec"]["progress"]["app"] == "candidate"
    waiting = returned.fields["_candidates"]["app"]
    assert waiting["failed_on_workspace"] == page_reads[0]
    # As it is, it cannot be accepted again; whoever sends it back hands the designer the findings.
    _, refused = accept_candidate(dict(returned.fields), "app")
    assert refused["findings"] == page_reads[0] and "send it back" in refused["error"]
    assert with_findings(waiting, None).endswith(page_reads[0][0]) and with_findings({"value": {}}, "Shorter.") == "Shorter."
    assert plan_state(returned)["phase"] == "building"

    # The designer's revision is accepted. If that one fails too, the person still gets their Workspace
    # and the operators hear of it: a page goes back once.
    fields = dict(returned.fields)
    keep_candidate(fields, "app", {"value": waiting["value"]})
    summary, refused = accept_candidate(fields, "app")
    assert refused is None and isinstance(fields["app_view"], dict)
    returned.fields, returned.ready, returned.status = fields, True, "ready"
    await db_session.commit()
    # Built and confirmed. Its Workflows have a step an Agent carries out, so before the Workspace is
    # created they are tried with their real Agents, in a copy of it that nobody sees.
    from packages.core.governance.approval_policy_service import load_policy_chain
    from packages.core.models.scheduler import ScheduledJob as Job
    from packages.core.services import workflow_rehearsal
    from packages.core.services.entity_service import list_trashed_workspaces, list_workspaces
    from packages.core.services.plan_gate import _count_workspaces

    async def rows_held() -> dict[str, int]:
        """How many rows each table holds for this account."""
        from sqlalchemy import func, table as sql_table, column as sql_column

        from packages.core.models.base import Base

        async with sessions() as counting:
            return {table.name: await counting.scalar(
                select(func.count()).select_from(sql_table(table.name, sql_column("entity_id")))
                .where(sql_column("entity_id") == entity_id))
                for table in Base.metadata.sorted_tables if "entity_id" in table.c}

    held_before = await rows_held()
    queued: list[str] = []
    monkeypatch.setattr(workspace_draft_tasks, "_enqueue_trial", lambda queued_id: queued.append(queued_id) or True)
    assert await workspace_draft_tasks.create_confirmed_workspace(draft_id) is None
    assert queued == [draft_id] and (started, told, faults) == ([], [], [])
    db_session.expire_all()
    trying = await db_session.get(WorkspaceDraft, draft_id)
    assert trying.status == "ready" and trying.finalized_workspace_id is None
    assert plan_state(trying)["phase"] == "built" and plan_state(trying)["trying"] is True
    copy_id = trying.fields["_flow_proof"]["trial"]["workspace_id"]
    copy = await db_session.get(Workspace, copy_id)
    assert (copy.status, copy.heartbeat_enabled, copy.settings["rehearsal_of_draft"]) == ("paused", False, draft_id)
    # Out of the person's lists and their plan's count, with no Automation that could start by itself.
    assert await list_workspaces(db_session, entity_id, initialize_artifact_folder=False) == []
    assert await _count_workspaces(db_session, entity_id) == 0
    assert (await db_session.execute(select(Job).where(Job.workspace_id == copy_id))).scalars().all() == []
    # Its approval settings are the account's own: a trial adds no rule and chooses no mode.
    chain = await load_policy_chain(db_session, entity_id=entity_id, workspace_id=copy_id, user_id=user_id)
    assert chain.local.policy.rules == [] and chain.local.policy.mode is None
    assert chain.root.policy.rules == []
    # A sweep that finds the draft built while its trial runs leaves it alone.
    assert await workspace_draft_tasks.create_confirmed_workspace(draft_id) is None and queued == [draft_id]

    tried: list[dict] = []

    async def trial(**where):
        # The model boundary: the real Agents would run here.
        tried.append(where)
        return []

    monkeypatch.setattr(workflow_rehearsal, "trial_workspace_workflows", trial)
    create, held_after = workspace_draft_tasks.create_confirmed_workspace, {}

    folders_after: list[str] = []

    async def create_after_the_trial(created_id):
        from packages.core.models.document import DocumentFolder

        held_after.update(await rows_held())
        async with sessions() as counting:
            folders_after.extend((await counting.execute(select(DocumentFolder.name).where(
                DocumentFolder.entity_id == entity_id))).scalars())
        return await create(created_id)

    monkeypatch.setattr(workspace_draft_tasks, "create_confirmed_workspace", create_after_the_trial)
    # The copy goes with its trial, and the Workspace is created without another click, once.
    workspace_id = await workspace_draft_tasks.try_built_workflows(draft_id)
    monkeypatch.setattr(workspace_draft_tasks, "create_confirmed_workspace", create)
    # Whatever the copy's creation made for the account went with it. A new table that keeps a row is a
    # leftover a person would find (an Agent, a package, a record), unless it is a log of what happened.
    left = {name: held_after[name] - count for name, count in held_before.items() if held_after[name] != count}
    # The account's root folder and built-in Skills come with its first Workspace of any kind; the rest
    # is a record of what happened (growth events, the change log of the copy's install, which no list
    # shows once the copy is gone) and the queued cleanup of the copy's files.
    assert set(left) <= {
        "document_folders", "skills", "product_growth_events", "automation_revisions", "workspace_artifact_purge_jobs",
    }, left
    assert folders_after == ["Workspaces"] and left.get("agents") is None
    assert tried and tried[0]["workspace_id"] == copy_id and "Weekly article studio" in tried[0]["about"]
    assert workspace_id and workspace_id != copy_id and started == [workspace_id]
    db_session.expire_all()
    assert await db_session.get(Workspace, copy_id) is None
    assert await list_trashed_workspaces(db_session, entity_id) == []
    # Its Agents, Workflows and runs went with it: the account holds one set, the Workspace's own.
    from packages.core.models.workspace import Agent

    agents = (await db_session.execute(select(Agent).where(Agent.entity_id == entity_id))).scalars().all()
    assert sorted(agent.name for agent in agents) == ["Review Agent", "Writing Agent"], agents
    assert {row.workspace_id for row in (await db_session.execute(select(WorkflowDefinition).where(
        WorkflowDefinition.entity_id == entity_id))).scalars()} == {workspace_id}
    assert [row.id for row in await list_workspaces(db_session, entity_id, initialize_artifact_folder=False)] == [workspace_id]
    assert (await db_session.get(WorkspaceDraft, draft_id)).fields["_flow_proof"]["trial"]["state"] == "passed"
    assert faults == [("workspace_page_unproven", page_reads[0]),
                      ("workspace_flows_unproven", [flow_reads[0]["message"]])]
    assert await workspace_draft_tasks.create_confirmed_workspace(draft_id) is None
    # Nobody has to be watching: its creator is told, once.
    assert told == [(user_id, "workspace_created", "Weekly article studio is ready",
                     f"/workspaces/{workspace_id}", workspace_id)]
    db_session.expire_all()
    assert plan_state(await db_session.get(WorkspaceDraft, draft_id))["phase"] == "created"
    # It is kept on the Workspace, where the work its Agents produce reads it.
    from packages.core.models.workspace import Workspace
    from packages.core.services.workspace_language import workspace_language

    assert (await db_session.get(Workspace, workspace_id)).settings["language"] == "zh"
    assert await workspace_language(workspace_id, db=db_session) == "zh"
    installed = (await db_session.execute(select(WorkflowDefinition).where(
        WorkflowDefinition.workspace_id == workspace_id))).scalars().all()
    assert [row.name for row in installed] == ["weekly_report"]
    jobs = (await db_session.execute(select(ScheduledJob).where(ScheduledJob.workspace_id == workspace_id))).scalars().all()
    assert [(job.cron_expr, job.timezone) for job in jobs if job.cron_expr == "0 9 * * 1"] == [("0 9 * * 1", "Asia/Shanghai")]
    group = (await db_session.execute(select(DocumentGroup).where(
        DocumentGroup.workspace_id == workspace_id, DocumentGroup.name == "Brand voice"))).scalar_one()
    assert group.settings["starter_document"]["outline"] == ["语气", "禁用词", "范例"]


async def test_create_on_a_plan_confirms_it_and_hands_the_build_to_a_worker(client, db_session, monkeypatch):
    from packages.core.models.user import User
    from packages.core.services.workspace_setup_service import DEFAULT_FIELDS
    from packages.core.tasks import workspace_draft_tasks

    registered = await client.post("/api/v1/auth/register", json={
        "username": "plan_first_build", "email": "plan_first_build@test.com", "password": "pass123",
        "entity_name": "Plan First Corp"})
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    user = (await db_session.execute(select(User).where(User.email == "plan_first_build@test.com"))).scalar_one()
    fields = {**dict(DEFAULT_FIELDS), "name": "Article studio", "kind": "content",
              "operating_context": "A small publisher.", "primary_work": "Weekly articles.",
              "services": [{key: row[key] for key in ("service_key", "name", "description")} for row in SERVICES],
              "agent_mappings": [], "goals": [], "stats": []}
    unplanned = WorkspaceDraft(entity_id=user.entity_id, user_id=user.id, fields=dict(fields), messages=[],
                               missing=[], ready=False, status="active")
    spec, errors = build.validate_build_spec(_spec(), fields)
    assert not errors
    build.commit_spec(fields, spec, {})
    planned = WorkspaceDraft(entity_id=user.entity_id, user_id=user.id, fields=_with_drafted_page(fields),
                             messages=[], missing=[], ready=False, status="active")
    db_session.add_all([unplanned, planned])
    await db_session.commit()
    handed = []
    monkeypatch.setattr(workspace_draft_tasks, "enqueue_draft_turn_recovery", handed.append)

    refused = await client.post(f"/api/v1/workspace-drafts/{unplanned.id}/build", headers=headers)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "plan_not_ready", refused.text
    read = (await client.get(f"/api/v1/workspace-drafts/{planned.id}", headers=headers)).json()
    assert {key: value for key, value in read["plan"].items() if key != "page"} == {
        "phase": "plan", "confirmed": False, "ready": True, "missing": [], "delayed": False, "trying": False}
    assert read["plan"]["page"]["version"] == 1

    accepted = await client.post(f"/api/v1/workspace-drafts/{planned.id}/build", headers=headers)
    assert accepted.status_code == 202, accepted.text
    body = accepted.json()
    assert (body["plan"]["phase"], body["plan"]["confirmed"], body["working"]) == ("building", True, True)
    assert body["build_progress"] and handed == [planned.id] and body["messages"] == []
    # While it builds the draft is busy: a second press does not start a second build.
    again = await client.post(f"/api/v1/workspace-drafts/{planned.id}/build", headers=headers)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "draft_busy", again.text
    assert handed == [planned.id]


async def test_a_confirmed_plan_left_unbuilt_is_built_on_without_the_person(db_session, monkeypatch):
    """A build turn that ends before the plan is built is the system's to follow up: the next turn is
    handed to a worker, a bounded number of times, then the operators are told. Never the person."""
    from packages.core.models.user import User, UserMembership
    from packages.core.services import platform_faults
    from packages.core.services import workspace_draft_service as drafts
    from packages.core.services.workspace_setup_service import DEFAULT_FIELDS
    from packages.core.tasks import workspace_draft_tasks

    entity_id, user_id = generate_ulid(), generate_ulid()
    fields = {**dict(DEFAULT_FIELDS), "name": "Article studio", "kind": "content",
              "operating_context": "A small publisher.", "primary_work": "Weekly articles.",
              "services": [{key: row[key] for key in ("service_key", "name", "description")} for row in SERVICES],
              "agent_mappings": [], "goals": [], "stats": []}
    build.commit_spec(fields, build.validate_build_spec(_spec(), fields)[0], parts.designer_dependencies())
    draft = WorkspaceDraft(id=generate_ulid(), entity_id=entity_id, user_id=user_id, fields=_with_drafted_page(fields),
                           messages=[],
                           missing=[], ready=False, status="active")
    db_session.add_all([
        User(id=user_id, entity_id=entity_id, email=f"{user_id}@example.test", password_hash="x", role="owner",
             status="active"),
        UserMembership(user_id=user_id, entity_id=entity_id, role="owner", status="active"), draft])
    await db_session.commit()
    draft_id = draft.id
    sessions = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(workspace_draft_tasks, "async_session", sessions)
    handed, faults = [], []
    monkeypatch.setattr(workspace_draft_tasks, "enqueue_draft_turn_recovery", handed.append)

    async def report(**fault):
        faults.append(fault)
        return True

    monkeypatch.setattr(platform_faults, "report_platform_fault", report)
    told = []

    async def notify(entity, user, kind, title, **rest):
        told.append((kind, title, rest["link"]))

    monkeypatch.setattr("packages.core.services.notify.notify", notify)

    async def stored() -> WorkspaceDraft:
        return await db_session.get(WorkspaceDraft, draft_id, populate_existing=True)

    async def turn_ended(*, asked: bool = False) -> None:
        """The build turn is over and the plan is still not built."""
        row = await stored()
        row.fields = {key: value for key, value in row.fields.items() if key != drafts.TURN_REQUEST_FIELD}
        row.messages = [{"role": "user", "content": "帮我建一个每周写文章的工作空间"},
                        {"role": "assistant", "content": "还差一点。", **({"question": {"text": "哪一天？"}} if asked else {})}]
        await db_session.commit()

    await drafts.request_build(db_session, draft_id=draft_id, entity_id=entity_id, user_id=user_id)
    await db_session.commit()
    # While its turn runs there is nothing to continue.
    assert await workspace_draft_tasks.continue_confirmed_build(draft_id) is None
    assert draft_id not in await drafts.unbuilt_confirmed_drafts(db_session)

    # A question only the person can answer waits for them, and they are told: nobody watches a background build.
    await turn_ended(asked=True)
    assert await workspace_draft_tasks.continue_confirmed_build(draft_id) is None and handed == []
    await workspace_draft_tasks._tell_creator_the_build_waits(draft_id)
    assert told == [("workspace_build_needs_you", "Article studio：继续搭建前需要你回答一个问题",
                     f"/workspaces/new?draft={draft_id}")]

    for builds in (2, 3):
        await turn_ended()
        assert draft_id in await drafts.unbuilt_confirmed_drafts(db_session)
        if builds == 2:
            assert await workspace_draft_tasks.continue_confirmed_build(draft_id) == drafts.BUILD_CONTINUED
        else:
            await workspace_draft_tasks.recover_draft_turns()  # the sweep finds what no worker followed up
        row = await stored()
        assert row.fields[drafts.TURN_REQUEST_FIELD]["build"] is True and row.fields["_plan_confirmed"]["builds"] == builds
        assert drafts.plan_state(row)["delayed"] is False
    assert handed == [draft_id, draft_id] and faults == []

    # Out of attempts: the operators hear it, once, and the person is not asked to do anything.
    await turn_ended()
    assert await workspace_draft_tasks.continue_confirmed_build(draft_id) == drafts.BUILD_STALLED
    assert [(fault["code"], fault["target"]) for fault in faults] == [
        ("workspace_build_stalled", f"workspace_draft:{draft_id}")]
    row = await stored()
    state = drafts.plan_state(row)
    assert (state["phase"], state["confirmed"], state["delayed"]) == ("building", True, True)
    assert drafts.TURN_REQUEST_FIELD not in row.fields
    assert await workspace_draft_tasks.continue_confirmed_build(draft_id) is None and len(faults) == 1
    assert draft_id not in await drafts.unbuilt_confirmed_drafts(db_session)
    # A build that ran out of attempts is the operators' to look at: the person is not sent a notice about it.
    await workspace_draft_tasks._tell_creator_the_build_waits(draft_id)
    assert len(told) == 1

    # A plan changed since their go-ahead is theirs to confirm again; nothing builds it meanwhile.
    row = await stored()
    changed = dict(row.fields)
    build.commit_spec(changed, build.validate_build_spec(
        _spec(automations=[{"key": "weekly_report", "workflow": "weekly_report", "cadence": "每周五下午3点"}]),
        changed)[0], parts.designer_dependencies())
    row.fields = changed
    await db_session.commit()
    row = await stored()
    assert "_plan_confirmed" not in row.fields and drafts.plan_state(row)["phase"] == "plan"
    assert await workspace_draft_tasks.continue_confirmed_build(draft_id) is None
    await workspace_draft_tasks._tell_creator_the_build_waits(draft_id)
    assert told[1:] == [("workspace_build_needs_you", "Article studio：方案有调整，需要你确认",
                         f"/workspaces/new?draft={draft_id}")]

