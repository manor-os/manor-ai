"""Company admin: baseline rules every Workspace stays within, the audit log and its export, the run overview."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

import pytest

from packages.core.services import company_rules
from tests.test_workspace_database import _signed_in

pytestmark = pytest.mark.integration


async def _me(client, headers) -> dict:
    return (await client.get("/api/v1/auth/me", headers=headers)).json()


@pytest.fixture(autouse=True)
def _fresh_rule_cache():
    company_rules._cache.clear()
    yield
    company_rules._cache.clear()


def test_rules_are_checked_before_they_are_stored():
    assert company_rules.parse_rules({"allowed_models": ["b", "a", "a"], "max_workspace_level": 1}) == {
        "allowed_models": ["a", "b"], "max_workspace_level": 1}
    assert company_rules.parse_rules({"allowed_models": None, "max_workspace_level": None}) == {}
    for bad in ({"allowed_models": []}, {"allowed_models": [""]}, {"max_workspace_level": 3},
                {"max_workspace_level": True}, {"allow_everything": True}, ["x"]):
        with pytest.raises(company_rules.CompanyRuleError):
            company_rules.parse_rules(bad)
    # A rule that cannot be read is no rule, so nothing stops on a stored typo.
    assert company_rules.rules_from_settings({"company_rules": {"max_workspace_level": 9}}) == {}


@pytest.mark.asyncio
async def test_an_admin_sets_rules_the_change_is_audited_and_only_admins_may(client):
    owner = await _signed_in(client, "rulesowner")
    got = (await client.get("/api/v1/admin/company-rules", headers=owner)).json()
    assert got["rules"] == {"allowed_models": None, "max_workspace_level": None}
    assert got["levels"] == {"0": "standard", "1": "own database", "2": "own service"}

    saved = await client.put("/api/v1/admin/company-rules", headers=owner,
                             json={"allowed_models": ["openai/gpt-x"], "max_workspace_level": 0})
    assert saved.status_code == 200, saved.text
    assert saved.json()["rules"] == {"allowed_models": ["openai/gpt-x"], "max_workspace_level": 0}
    bad = await client.put("/api/v1/admin/company-rules", headers=owner, json={"max_workspace_level": 7})
    assert bad.status_code == 422

    audit = (await client.get("/api/v1/admin/audit-logs?action=company_rules.changed", headers=owner)).json()
    assert audit["total"] == 1
    assert audit["items"][0]["details"]["after"] == {"allowed_models": ["openai/gpt-x"], "max_workspace_level": 0}

    stranger = await _signed_in(client, "rulesstranger")
    # Another company's admin sees its own (empty) rules, never these.
    assert (await client.get("/api/v1/admin/company-rules", headers=stranger)).json()["rules"]["max_workspace_level"] is None


@pytest.mark.asyncio
async def test_the_highest_level_stops_a_database_and_a_service_but_not_what_is_already_there(client, db_session):
    from packages.core.services import workspace_database as wsdb
    from packages.core.services import workspace_service_runner as runner
    from packages.core.workspace_service.spec import parse_service_spec

    owner = await _signed_in(client, "levelowner")
    me = await _me(client, owner)
    ws = (await client.post("/api/v1/workspaces", headers=owner, json={"name": "Shop"})).json()["id"]
    try:
        await client.put("/api/v1/admin/company-rules", headers=owner, json={"max_workspace_level": 0})
        refused = await client.post(f"/api/v1/workspaces/{ws}/database", headers=owner)
        assert refused.status_code == 403 and refused.json()["detail"]["code"] == "company_rule"
        assert "level 0" in refused.json()["detail"]["message"]

        # Allowed a database but not a service: the database comes, a release does not.
        await client.put("/api/v1/admin/company-rules", headers=owner, json={"max_workspace_level": 1})
        assert (await client.post(f"/api/v1/workspaces/{ws}/database", headers=owner)).status_code == 201
        spec = parse_service_spec({"files": {"handlers.py": "from manor_service import app\n"}, "endpoints": [
            {"name": "ping", "method": "GET", "path": "/ping", "effect": "read", "summary": "Ping"}]})
        with pytest.raises(runner.WorkspaceServiceError) as stopped:
            await runner.record_release(db_session, workspace_id=ws, entity_id=me["entity_id"], spec=spec)
        assert stopped.value.code == "company_rule"
        await db_session.rollback()

        # Tightened afterwards: the database keeps working, the Workspace is listed as above the level,
        # and a rehearsal copy of it can still be made.
        rules = (await client.put("/api/v1/admin/company-rules", headers=owner,
                                  json={"max_workspace_level": 0})).json()
        assert rules["workspaces_above_level"] == [ws]
        assert (await client.get(f"/api/v1/workspaces/{ws}/database", headers=owner)).json()["status"] == "ready"
        copy_id, _ = await wsdb.make_copy(db_session, workspace_id=ws)
        await wsdb.drop(db_session, workspace_id=copy_id)
        await db_session.commit()
    finally:
        await db_session.rollback()
        if await wsdb.get_runtime(db_session, ws) is not None:
            await wsdb.drop(db_session, workspace_id=ws)
            await db_session.commit()


@pytest.mark.asyncio
async def test_a_model_outside_the_allowed_list_is_refused_where_the_call_is_routed(client, monkeypatch):
    from packages.core.ai import llm_client

    owner = await _signed_in(client, "modelowner")
    me = await _me(client, owner)
    await client.put("/api/v1/admin/company-rules", headers=owner, json={"allowed_models": ["openai/allowed"]})

    async with llm_client.llm_billing_context(me["entity_id"], source="test"):
        refused = await llm_client.resolve_llm_routing_for_model("openai/other", {})
        assert (refused.api_key, refused.source) == ("", "company_model_not_allowed")
        allowed = await llm_client.resolve_llm_routing_for_model("openai/allowed", {})
        assert allowed.source != "company_model_not_allowed"
    message, code = llm_client._unroutable_detail(refused, "openai/other")
    assert code == "company_model_not_allowed" and "openai/other" in message

    # Another company's calls are not touched by these rules.
    other = await _me(client, await _signed_in(client, "modelother"))
    async with llm_client.llm_billing_context(other["entity_id"], source="test"):
        assert (await llm_client.resolve_llm_routing_for_model("openai/other", {})).source != "company_model_not_allowed"

    # Models the company uses by default and the list leaves out are named, so the admin can fix them first.
    assert company_rules.models_in_use_outside(
        {"models": {"primary": "openai/other", "worker": "openai/allowed"}}, {"allowed_models": ["openai/allowed"]},
    ) == ["openai/other"]


@pytest.mark.asyncio
async def test_the_audit_log_filters_names_people_and_exports_what_it_shows(client, db_session):
    from packages.core.services.audit_service import log_action

    owner = await _signed_in(client, "auditowner")
    me = await _me(client, owner)
    entity = me["entity_id"]
    now = datetime.now(timezone.utc)
    for action, user_id in (("workspace_database.created", me["id"]), ("workspace_database.queried", me["id"]),
                            ("workflow.deleted", None)):
        await log_action(db_session, entity, action=action, resource_type="workspace", user_id=user_id)
    await db_session.commit()

    prefixed = (await client.get("/api/v1/admin/audit-logs?action=workspace_database.*", headers=owner)).json()
    assert {item["action"] for item in prefixed["items"]} == {"workspace_database.created", "workspace_database.queried"}
    assert all(item["user_email"] == "auditowner@example.com" for item in prefixed["items"])
    mine = (await client.get(f"/api/v1/admin/audit-logs?user_id={me['id']}", headers=owner)).json()
    assert "workflow.deleted" not in {item["action"] for item in mine["items"]}
    later = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    assert (await client.get("/api/v1/admin/audit-logs", headers=owner, params={"since": later})).json()["total"] == 0

    exported = await client.get("/api/v1/admin/audit-logs/export?action=workspace_database.*", headers=owner)
    assert exported.status_code == 200 and exported.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(exported.text.lstrip("﻿"))))
    assert sorted(row["action"] for row in rows) == ["workspace_database.created", "workspace_database.queried"]
    assert all(row["email"] == "auditowner@example.com" for row in rows)
    # The export is itself in the log, with the filter it used.
    recorded = (await client.get("/api/v1/admin/audit-logs?action=audit.exported", headers=owner)).json()["items"]
    assert recorded[0]["details"]["rows"] == 2 and recorded[0]["details"]["filters"] == {"action": "workspace_database.*"}


@pytest.mark.asyncio
async def test_the_run_overview_lists_every_workspace_with_its_runs_level_and_broken_limits(client, db_session):
    from packages.core.models.base import generate_ulid
    from packages.core.models.workflow import WorkflowRun
    from packages.core.stats.service import create_stat_from_library

    owner = await _signed_in(client, "overviewowner")
    me = await _me(client, owner)
    busy = (await client.post("/api/v1/workspaces", headers=owner, json={"name": "Busy"})).json()["id"]
    quiet = (await client.post("/api/v1/workspaces", headers=owner, json={"name": "Quiet"})).json()["id"]
    now = datetime.now(timezone.utc)
    for status in ("completed", "completed", "failed"):
        run_id = generate_ulid()
        db_session.add(WorkflowRun(
            id=run_id, workflow_id=generate_ulid(), entity_id=me["entity_id"], workspace_id=busy, status=status,
            lineage_root_run_id=run_id, attempt_number=1, variables={}, step_results={}, trigger_data={},
            created_at=now - timedelta(hours=1), usage_summary={"total": {"credits": 4}},
        ))
    stat = await create_stat_from_library(
        db_session, entity_id=me["entity_id"], workspace_id=busy, library_key="workspace.flows.unattended_rate",
        collection_cadence=None, value_limit={"at_least": 90},
    )
    stat.current_value = 66
    await db_session.commit()

    overview = (await client.get("/api/v1/admin/run-overview", headers=owner)).json()
    rows = {row["name"]: row for row in overview["workspaces"]}
    assert [row["name"] for row in overview["workspaces"]][0] == "Busy"
    assert (rows["Busy"]["runs"], rows["Busy"]["failed"], rows["Busy"]["credits"]) == (3, 1, 12)
    assert rows["Busy"]["unattended_rate"] == pytest.approx(66.67, abs=0.01)
    assert rows["Busy"]["limits_broken"] == 1 and rows["Quiet"]["runs"] == 0
    assert overview["total"]["limits_broken"] == 1 and overview["total"]["failure_rate"] == pytest.approx(1 / 3)
    assert {row["workspace_id"] for row in overview["workspaces"]} == {busy, quiet}


@pytest.mark.parametrize("client", [{"DEPLOYMENT_MODE": "cloud"}], indirect=True)
@pytest.mark.asyncio
async def test_sso_settings_show_what_to_give_the_identity_provider_to_admins_only(client):
    owner = await _signed_in(client, "ssoowner")
    empty = await client.get("/api/v1/sso/config", headers=owner)
    if empty.status_code == 404:
        pytest.skip("SSO routes are mounted in Cloud only")
    assert empty.status_code == 200 and empty.json()["configured"] is False
    assert empty.json()["acs_url"].endswith("/api/v1/sso/saml/callback")
    saved = await client.put("/api/v1/sso/config", headers=owner, json={
        "idp_entity_id": "https://idp.example/entity", "idp_sso_url": "https://idp.example/sso",
        "idp_certificate": "MIIC...", "enabled": True})
    assert saved.status_code == 200, saved.text
    after = (await client.get("/api/v1/sso/config", headers=owner)).json()
    assert (after["configured"], after["enabled"], after["idp_sso_url"]) == (True, True, "https://idp.example/sso")
    assert (await client.get("/api/v1/admin/audit-logs?action=sso.configured", headers=owner)).json()["total"] == 1


def test_a_refused_model_reaches_the_person_as_its_reason_not_as_a_generic_failure():
    # Catches: the rule's sentence hidden behind "Sorry, the request failed. Please try again.",
    # which tells the person to retry something that will never work.
    from packages.core.ai import llm_client
    from packages.core.ai.runtime.output_policy import (
        PUBLIC_COMPANY_MODEL_NOT_ALLOWED_MESSAGE, PUBLIC_REQUEST_FAILURE_MESSAGE,
        runtime_assistant_stream_error_content,
    )

    routing = llm_client.ResolvedLLMRouting(api_key="", base_url="", provider=None, source="company_model_not_allowed")
    sentence, code = llm_client._unroutable_detail(routing, "openai/other")
    assert runtime_assistant_stream_error_content(sentence) == sentence
    assert runtime_assistant_stream_error_content(code) == PUBLIC_COMPANY_MODEL_NOT_ALLOWED_MESSAGE
    # Only the platform's own sentence passes: anything that merely starts the same and runs on stays hidden.
    assert runtime_assistant_stream_error_content(sentence + "\nTraceback: secret") == PUBLIC_REQUEST_FAILURE_MESSAGE


@pytest.mark.asyncio
async def test_self_hosted_workspace_runtime_needs_no_subscription(db_session, monkeypatch):
    from packages.core.models.base import generate_ulid
    from packages.core.models.user import Entity

    monkeypatch.delenv("DEPLOYMENT_MODE", raising=False)
    entity_id = generate_ulid()
    db_session.add(Entity(id=entity_id, name="Self-hosted", plan_id="plan_free"))
    await db_session.flush()
    await company_rules.require_level(db_session, entity_id=entity_id, level=2, workspace_id=generate_ulid())
    await db_session.rollback()


