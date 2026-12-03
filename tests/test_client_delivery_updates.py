"""A provider's newer release reaches a delivered Workspace through the Blueprint upgrade."""

from datetime import datetime

import pytest
from sqlalchemy import select

from packages.core.models.staff import Staff, StaffRole
from packages.core.models.user import UserMembership
from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition
from packages.core.models.client_delivery import ClientWorkspaceDelivery
from packages.core.models.workspace import Workspace, WorkspaceStaff
from tests.test_client_workspace_delivery import register


def _steps(label):
    return [
        {"id": "trigger", "type": "trigger", "name": "Start", "config": {}, "next": ["end"]},
        {"id": "end", "type": "end", "name": label, "config": {}, "next": []},
    ]


async def _workflow(client, headers, workspace_id, name):
    created = await client.post("/api/v1/workflows", headers=headers, json={"name": name, "steps": _steps("Done")})
    assert created.status_code in (200, 201), created.text
    bound = await client.post("/api/v1/workflows/bindings", headers=headers, json={
        "workflow_id": created.json()["id"], "workspace_id": workspace_id, "trigger_type": "manual",
    })
    assert bound.status_code in (200, 201), bound.text
    return created.json()["id"]


async def _edit(client, headers, workflow_id, label):
    edited = await client.put(f"/api/v1/workflows/{workflow_id}", headers=headers, json={"steps": _steps(label)})
    assert edited.status_code == 200, edited.text


async def _delivered(client, db, *, auto_follow=False, prepare=None):
    ph, provider = await register(client, db, "provider")
    rh, recipient = await register(client, db, "recipient")
    cid = (await client.post("/api/v1/clients", headers=ph, json={"name": "Customer"})).json()["id"]
    contact = (await client.post(
        f"/api/v1/clients/{cid}/contacts", headers=ph, json={"name": "Owner", "email": recipient.email},
    )).json()
    source = (await client.post("/api/v1/workspaces", headers=ph, json={"name": "Intake", "kind": "campaign"})).json()["id"]
    flows = {name: await _workflow(client, ph, source, name) for name in ("Intake", "Follow up")}
    if prepare is not None:
        await prepare(ph, source, flows)
    created = await client.post(
        f"/api/v1/clients/{cid}/deliveries", headers=ph, json={"workspace_id": source, "contact_id": contact["id"]},
    )
    assert created.status_code == 201, created.text
    assert created.json()["content_version"] == "1.0.0"
    token = created.json()["invite_path"].rsplit("/", 1)[-1]
    accepted = await client.post(f"/api/v1/client-deliveries/invites/{token}/accept", headers=rh,
                                 json={"auto_follow": auto_follow})
    assert accepted.status_code == 200, accepted.text
    target = accepted.json()["target_workspace_id"]
    copies = {
        row.name: row for row in (await db.scalars(
            select(WorkflowDefinition).join(WorkflowBinding, WorkflowBinding.workflow_id == WorkflowDefinition.id)
            .where(WorkflowBinding.workspace_id == target)
        )).all()
    }
    return ph, provider, rh, cid, created.json()["id"], source, flows, target, copies


@pytest.mark.asyncio
async def test_published_update_previews_and_applies_while_customer_edits_stay(client, db_session):
    # Catches: a delivered Workspace with no update source; a delivery-only
    # apply path; overwriting a Flow the customer changed in their copy.
    ph, _provider, rh, cid, delivery, source, flows, target, copies = await _delivered(client, db_session)
    current = await client.get(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh)
    assert current.status_code == 200, current.text
    assert all(item["action"] == "unchanged" for item in current.json()["items"]), current.json()["items"]

    for flow in flows.values():
        await _edit(client, ph, flow, "Done v2")
    await _edit(client, rh, copies["Follow up"].id, "Customer wording")
    published = await client.post(
        f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph,
        json={"release_notes": "Clearer last step"},
    )
    assert published.status_code == 200, published.text
    assert published.json()["published"] is True and published.json()["content_version"] == "1.0.1"
    # Republishing unchanged content moves no version.
    again = await client.post(f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph, json={})
    assert again.json()["published"] is False and again.json()["content_version"] == "1.0.1"

    workspace = (await client.get(f"/api/v1/workspaces/{target}", headers=rh)).json()
    assert workspace["blueprint_update"]["status"] == "update_available"
    assert workspace["blueprint_update"]["current_version"] == "1.0.1"
    preview = await client.get(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    flow_items = {item["name"]: item for item in plan["items"] if item["kind"] == "workflow"}
    assert flow_items["Intake"]["action"] == "update"
    assert flow_items["Follow up"]["action"] == "keep_yours"

    applied = await client.post(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh, json={
        "expected_blueprint_fingerprint": plan["blueprint_fingerprint"],
        "expected_plan_fingerprint": plan["plan_fingerprint"],
        "configuration_resolutions": [
            {"key": item["key"], "resolution": "keep_yours" if item["action"] == "keep_yours" else "use_blueprint"}
            for item in plan["items"] if item["action"] != "unchanged"
        ],
    })
    assert applied.status_code == 200, applied.text
    for row in copies.values():
        await db_session.refresh(row)
    assert copies["Intake"].steps[-1]["name"] == "Done v2"
    assert copies["Follow up"].steps[-1]["name"] == "Customer wording"
    after = (await client.get(f"/api/v1/workspaces/{target}", headers=rh)).json()["blueprint_update"]
    assert after["installed_version"] == "1.0.1" and after["status"] != "update_available"
    # The source Workspace itself never changed hands.
    assert (await client.get(f"/api/v1/workspaces/{source}", headers=ph)).status_code == 200


@pytest.mark.asyncio
async def test_only_a_source_workspace_manager_can_publish_an_update(client, db_session):
    ph, provider, rh, cid, delivery, source, _flows, _target, _copies = await _delivered(client, db_session)
    path = f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update"
    # The customer cannot reach the provider's delivery record at all.
    assert (await client.post(path, headers=rh, json={})).status_code == 404
    for seat in (await db_session.scalars(select(WorkspaceStaff).where(
        WorkspaceStaff.workspace_id == source, WorkspaceStaff.user_id == provider.id,
    ))).all():
        seat.status = "inactive"
    # Their home company only: the trial also gave them a collaborator membership.
    home = (await db_session.execute(select(UserMembership).where(
        UserMembership.user_id == provider.id, UserMembership.entity_id == provider.entity_id,
    ))).scalar_one()
    home.role = provider.role = "member"
    staff = (await db_session.execute(select(Staff).where(
        Staff.user_id == provider.id, Staff.entity_id == provider.entity_id,
    ))).scalar_one()
    role = StaffRole(entity_id=provider.entity_id, name="No administrative permissions", permissions=[])
    db_session.add(role)
    await db_session.flush()
    staff.role_id = role.id
    await db_session.commit()
    refused = await client.post(path, headers=ph, json={})
    assert refused.status_code == 403, refused.text


@pytest.mark.asyncio
async def test_each_published_update_is_a_release_the_customer_can_name(client, db_session, monkeypatch):
    # Catches: a publish that overwrites the delivery without history; an
    # install or upgrade that leaves _blueprint.package naming the wrong
    # release; a freshness badge that cannot say how far behind or what
    # changed; an undo that leaves the upgrade history claiming it applied;
    # a release list that cannot say which version is installed or what to undo.
    from packages.core.models.blueprint_registry import BlueprintVersion, WorkspaceBlueprintUpgrade
    from packages.core.models.workspace import Workspace
    from packages.core.services import feature_flags

    async def devops(db, key, *, entity_id=None, user_id=None, fallback=False):
        return True if key == "workspace_devops" else fallback

    monkeypatch.setattr(feature_flags, "is_enabled", devops)

    ph, _provider, rh, cid, delivery, _source, flows, target, _copies = await _delivered(client, db_session)
    ref = f"client-delivery:{delivery}"
    workspace = await db_session.get(Workspace, target)
    package = workspace.settings["_blueprint"]["package"]
    assert (package["ref"], package["version"], package["base"]) == (ref, "1.0.0", "exact")
    installed_at = workspace.settings["_blueprint"]["release_fence"]["recorded_at"]
    from packages.core.blueprints.release_fence import fence_matches
    from packages.core.models.automation_revision import AutomationRevision

    for flow in flows.values():
        await _edit(client, ph, flow, "Done v2")
    published = await client.post(
        f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph,
        json={"release_notes": "Clearer last step"},
    )
    assert published.status_code == 200, published.text
    await _edit(client, ph, flows["Intake"], "Done v3")
    published = await client.post(f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph, json={})
    assert published.json()["content_version"] == "1.0.2"
    versions = (await db_session.scalars(
        select(BlueprintVersion.version).where(BlueprintVersion.package_ref == ref)
    )).all()
    assert sorted(versions) == ["1.0.0", "1.0.1", "1.0.2"]

    update = (await client.get(f"/api/v1/workspaces/{target}", headers=rh)).json()["blueprint_update"]
    assert (update["latest_version"], update["versions_behind"]) == ("1.0.2", 2)
    assert [(entry["version"], entry["changelog"]) for entry in update["changelog"]] == [
        ("1.0.1", "Clearer last step"), ("1.0.2", None),
    ]
    # The sidebar list reads only part of each install record; it badges the
    # same update, and names the same creator, as the full list. The requests
    # share this session, which would otherwise hand the list its whole row.
    db_session.expunge(workspace)
    views = {
        view: {row["id"]: row for row in (await client.get(
            "/api/v1/workspaces", headers=rh, params={"view": view},
        )).json()}
        for view in ("summary", "full")
    }
    assert views["summary"][target]["blueprint_update"] == update
    for key in ("blueprint_update", "created_by_user_id", "created_by_name"):
        assert views["summary"][target][key] == views["full"][target][key]
    workspace = await db_session.get(Workspace, target)
    # Any listed release can be the target, not only the latest.
    middle = (await client.get(
        f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh, params={"target_version": "1.0.1"},
    )).json()
    assert (middle["target_version"], middle["current_version"], middle["downgrade"]) == ("1.0.1", "1.0.1", False)
    assert [entry["version"] for entry in middle["available_versions"]] == ["1.0.2", "1.0.1", "1.0.0"]
    assert (middle["version_change"]["from"], middle["version_change"]["to"]) == ("1.0.0", "1.0.1")
    missing = await client.get(
        f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh, params={"target_version": "9.9.9"},
    )
    assert missing.status_code == 404
    plan = (await client.get(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh)).json()
    assert (plan["latest_version"], plan["versions_behind"]) == ("1.0.2", 2)
    assert (plan["target_version"], plan["blueprint_fingerprint"] != middle["blueprint_fingerprint"]) == ("1.0.2", True)

    applied = await client.post(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh, json={
        "expected_blueprint_fingerprint": plan["blueprint_fingerprint"],
        "expected_plan_fingerprint": plan["plan_fingerprint"],
        "configuration_resolutions": [
            {"key": item["key"], "resolution": "use_blueprint"}
            for item in plan["items"] if item["action"] != "unchanged"
        ],
    })
    assert applied.status_code == 200, applied.text
    await db_session.refresh(workspace)
    assert workspace.settings["_blueprint"]["package"]["version"] == "1.0.2"
    history = (await db_session.scalars(
        select(WorkspaceBlueprintUpgrade).where(WorkspaceBlueprintUpgrade.workspace_id == target)
    )).one()
    assert (history.package_ref, history.from_version, history.to_version) == (ref, "1.0.0", "1.0.2")
    assert history.reverted_at is None
    releases = await client.get(f"/api/v1/workspaces/{target}/blueprint/releases", headers=rh)
    assert releases.status_code == 200, releases.text
    listing = releases.json()
    assert (listing["package_ref"], listing["installed_version"]) == (ref, "1.0.2")
    assert [(v["version"], v["is_installed"]) for v in listing["versions"]] == [
        ("1.0.2", True), ("1.0.1", False), ("1.0.0", False)]
    assert [(h["upgrade_id"], h["from_version"], h["to_version"], h["reverted_at"])
            for h in listing["history"]] == [(history.id, "1.0.0", "1.0.2", None)]
    assert listing["can_revert"] is True and listing["restore_point"]["to_version"] == "1.0.2"
    upgrade_rows = (await db_session.scalars(select(AutomationRevision).where(
        AutomationRevision.workspace_id == target, AutomationRevision.source == "blueprint_upgrade",
    ))).all()
    parent = [r for r in upgrade_rows if r.target_kind == "blueprint_release"]
    assert len(parent) == 1 and parent[0].after["version"] == "1.0.2"
    assert parent[0].context["upgrade_id"] == history.id
    assert all((r.context or {}).get("upgrade_id") == history.id for r in upgrade_rows)
    assert await fence_matches(db_session, workspace) is True
    after = (await client.get(f"/api/v1/workspaces/{target}", headers=rh)).json()["blueprint_update"]
    assert (after["versions_behind"], after["changelog"]) == (0, [])

    reverted = await client.post(f"/api/v1/workspaces/{target}/blueprint/revert", headers=rh)
    assert reverted.status_code == 200, reverted.text
    undo = (await db_session.scalars(select(AutomationRevision).where(
        AutomationRevision.workspace_id == target, AutomationRevision.target_kind == "blueprint_release",
        AutomationRevision.reverts_change_id.is_not(None),
    ))).one()
    assert undo.reverts_change_id == parent[0].id and undo.after == {"version": "1.0.0"}
    upgrade_rows = (await db_session.scalars(select(AutomationRevision).where(
        AutomationRevision.workspace_id == target, AutomationRevision.source == "blueprint_upgrade",
    ))).all()
    assert {"workflow_definition", "blueprint_release"} <= {r.target_kind for r in upgrade_rows}
    assert {(r.context or {}).get("upgrade_id") for r in upgrade_rows} == {history.id}
    await db_session.refresh(workspace)
    await db_session.refresh(history)
    assert workspace.settings["_blueprint"]["package"]["version"] == "1.0.0"
    assert history.reverted_at is not None
    assert await fence_matches(db_session, workspace) is True
    # The release the undo put back has been in place since it was installed.
    drift = (await client.get(f"/api/v1/workspaces/{target}/drift", headers=rh)).json()
    assert (drift["status"], drift["installed_version"]) == ("in_sync", "1.0.0")
    assert drift["since"] == datetime.fromisoformat(installed_at).isoformat()
    undone = (await client.get(f"/api/v1/workspaces/{target}/blueprint/releases", headers=rh)).json()
    assert undone["installed_version"] == "1.0.0" and undone["history"][0]["reverted_at"]
    assert (undone["can_revert"], undone["restore_point"]) == (False, None)


@pytest.mark.asyncio
async def test_a_delivery_is_one_install_and_its_pause_is_not_drift(client, db_session):
    # Catches: the pause that ends a delivery logged as someone's edit, or
    # moving rows past the fence the install left.
    from packages.core.blueprints.release_fence import fence_matches
    from packages.core.models.automation_revision import AutomationRevision

    async def prepare(headers, source, flows):
        inbound = await client.post("/api/v1/workflows", headers=headers, json={
            "name": "Inbound", "steps": _steps("Done"), "trigger_type": "workspace_event",
        })
        assert inbound.status_code in (200, 201), inbound.text
        bound = await client.post("/api/v1/workflows/bindings", headers=headers, json={
            "workflow_id": inbound.json()["id"], "workspace_id": source, "trigger_type": "workspace_event",
            "trigger_config": {"event_type": "task.completed"},
        })
        assert bound.status_code in (200, 201), bound.text
        job = await client.post("/api/v1/jobs", headers=headers, json={
            "job_id": "morning-intake", "name": "Morning intake", "schedule_kind": "cron", "cron_expr": "0 8 * * *", "timezone": "UTC",
            "execution_type": "workflow", "execution_target": {"workflow_id": flows["Intake"]},
            "workspace_id": source,
        })
        assert job.status_code in (200, 201), job.text

    *_rest, target, _copies = await _delivered(client, db_session, prepare=prepare)
    workspace = await db_session.get(Workspace, target)
    rows = (await db_session.scalars(select(AutomationRevision).where(
        AutomationRevision.workspace_id == target,
    ))).all()
    assert {r.source for r in rows} == {"install"}
    assert len({(r.context or {}).get("install_id") for r in rows}) == 1
    paused = {r.target_kind for r in rows if r.operation == "update" and r.after.get("enabled") is False}
    assert paused == {"scheduled_job", "workflow_binding"}
    assert await fence_matches(db_session, workspace) is True


async def _apply_version(client, headers, workspace_id, version):
    plan = (await client.get(f"/api/v1/workspaces/{workspace_id}/blueprint/upgrade/v3", headers=headers,
                             params={"target_version": version})).json()
    applied = await client.post(f"/api/v1/workspaces/{workspace_id}/blueprint/upgrade/v3", headers=headers, json={
        "target_version": version,
        "expected_blueprint_fingerprint": plan["blueprint_fingerprint"],
        "expected_plan_fingerprint": plan["plan_fingerprint"],
        "configuration_resolutions": [{"key": item["key"], "resolution": "use_blueprint"}
                                      for item in plan["items"] if item["action"] != "unchanged"],
    })
    assert applied.status_code == 200, applied.text
    return applied.json()


@pytest.mark.asyncio
async def test_drift_sees_edits_and_going_back_pauses_following(client, db_session, monkeypatch):
    # Catches: drift that reports a clean install as changed or misses an edit
    # made after the release; an older target_version that cannot be applied;
    # a downgraded delivery target that the next provider update would move
    # forward again.
    from packages.core.services import feature_flags

    async def devops(db, key, *, entity_id=None, user_id=None, fallback=False):
        return True if key == "workspace_devops" else fallback

    monkeypatch.setattr(feature_flags, "is_enabled", devops)
    ph, _provider, rh, cid, delivery, _source, flows, target, copies = await _delivered(
        client, db_session, auto_follow=True)
    for label in ("Done v2", "Done v3"):
        for flow in flows.values():
            await _edit(client, ph, flow, label)
        published = await client.post(f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph, json={})
        assert published.status_code == 200, published.text
    forward = await _apply_version(client, rh, target, "1.0.2")
    assert (forward["deliveries_held"], forward["notices"]) == (0, [])

    # Drift: nothing moved since the release, then a customer edit.
    url = f"/api/v1/workspaces/{target}/drift"
    drift = (await client.get(url, headers=rh)).json()
    assert (drift["status"], drift["method"], drift["installed_version"], drift["latest_version"]) == (
        "in_sync", "fence", "1.0.2", "1.0.2")
    deep = (await client.get(url, headers=rh, params={"deep": True})).json()
    assert (deep["status"], deep["method"], deep["items"]) == ("in_sync", "plan", [])
    await _edit(client, rh, copies["Intake"].id, "Customer wording")
    drift = (await client.get(url, headers=rh)).json()
    assert (drift["status"], drift["method"], drift["sections_changed"]) == ("drifted", "plan", ["recipe"])
    assert [(item["kind"], item["name"]) for item in drift["items"]] == [("workflow", "Intake")]
    assert "changed after" in drift["items"][0]["message"]
    assert [change["target_id"] for change in drift["changes_since_release"]] == [copies["Intake"].id]

    result = await _apply_version(client, rh, target, "1.0.0")
    assert (result["deliveries_held"], result["deliveries_queued"]) == (0, 0)
    assert result["notices"] and "paused" in result["notices"][0]
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Done"
    row = await db_session.get(ClientWorkspaceDelivery, delivery)
    await db_session.refresh(row)
    assert (row.auto_sync["enabled"], row.auto_sync["state"], row.auto_sync["reason"]) == (False, "paused", "rollback")
    releases = (await client.get(f"/api/v1/workspaces/{target}/blueprint/releases", headers=rh)).json()
    assert releases["installed_version"] == "1.0.0"
    assert [(h["from_version"], h["to_version"]) for h in releases["history"]] == [("1.0.2", "1.0.0"), ("1.0.0", "1.0.2")]


def _devops_on(monkeypatch):
    from packages.core.services import feature_flags

    async def devops(db, key, *, entity_id=None, user_id=None, fallback=False):
        return True if key == "workspace_devops" else fallback

    monkeypatch.setattr(feature_flags, "is_enabled", devops)


@pytest.mark.asyncio
async def test_an_approval_limit_edit_is_drift(client, db_session, monkeypatch):
    # Catches: an edit to the Workspace's approval limits (its own revision,
    # not operation_revision) read as in_sync by the quick check, or missing
    # from the full comparison.
    _devops_on(monkeypatch)
    _ph, _p, rh, *_rest, target, _copies = await _delivered(client, db_session)
    put = await client.put(f"/api/v1/workspaces/{target}/governance", headers=rh,
                           json={"policy": {"max_risk_level": "medium"}})
    assert put.status_code == 200, put.text
    drift = (await client.get(f"/api/v1/workspaces/{target}/drift", headers=rh)).json()
    assert (drift["status"], drift["method"]) == ("drifted", "plan")
    assert ("governance", "policy") in [(item["kind"], item["section"]) for item in drift["items"]]


@pytest.mark.asyncio
async def test_a_purpose_edit_through_settings_is_drift_and_in_the_history(client, db_session, monkeypatch):
    # Catches: editing the Workspace's purpose through its settings leaving no
    # change row, so drift can't say who changed it.
    _devops_on(monkeypatch)
    _ph, _p, rh, *_rest, target, _copies = await _delivered(client, db_session)
    url = f"/api/v1/workspaces/{target}/drift"
    put = await client.put(f"/api/v1/workspaces/{target}", headers=rh,
                           json={"operating_context": "We now serve dentists", "primary_work": "Book visits"})
    assert put.status_code == 200, put.text
    drift = (await client.get(url, headers=rh)).json()
    assert drift["status"] == "drifted"
    assert {item["name"] for item in drift["items"]} >= {"operating_context", "primary_work"}
    [change] = drift["changes_since_release"]
    assert (change["target_kind"], change["changed_fields"]) == ("workspace_operation", ["workspace_settings"])
    assert drift["changes_truncated"] is False
    detail = (await client.get(f"/api/v1/workspaces/{target}/changes/{change['id']}", headers=rh)).json()
    assert detail["after"]["workspace_settings"] == {
        "operating_context": "We now serve dentists", "primary_work": "Book visits"}

    # A longer history than the list holds says it was cut.
    from packages.core.services import workspace_change_service

    monkeypatch.setattr(workspace_change_service, "MAX_LIMIT", 0)
    cut = (await client.get(url, headers=rh)).json()
    assert (cut["changes_since_release"], cut["changes_truncated"]) == ([], True)
    monkeypatch.undo()
    _devops_on(monkeypatch)

    # Part of the release the reader may not open: no comparison, no 403,
    # and the changes they may see are still listed.
    from packages.core.blueprints import reconfigure
    from packages.core.blueprints.upgrade import BlueprintUpgradeAccessDeniedError

    async def private(*_args, **_kwargs):
        raise BlueprintUpgradeAccessDeniedError("private Skill")

    monkeypatch.setattr(reconfigure, "plan", private)
    hidden = await client.get(url, headers=rh)
    assert hidden.status_code == 200, hidden.text
    assert (hidden.json()["status"], hidden.json()["method"]) == ("baseline_unknown", "plan")
    assert "private to someone else" in hidden.json()["reason"]
    assert [c["id"] for c in hidden.json()["changes_since_release"]] == [change["id"]]


async def _release_file(client, headers, source, label):
    """The source's Blueprint as a teammate or staging would hand it over, one step renamed."""
    exported = await client.post(f"/api/v1/workspaces/{source}/export-blueprint-payload", headers=headers, json={})
    assert exported.status_code == 200, exported.text
    payload = exported.json()
    intake = next(flow for flow in payload["recipe"]["workflows"] if flow["name"] == "Intake")
    intake["steps"][-1]["name"] = label
    return payload


async def _send_file(client, headers, cid, delivery, payload, **form):
    import json

    return await client.post(
        f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update-file", headers=headers,
        files={"file": ("blueprint.json", json.dumps(payload).encode(), "application/json")},
        data={key: str(value).lower() if isinstance(value, bool) else value for key, value in form.items()},
    )


@pytest.mark.asyncio
async def test_a_blueprint_built_elsewhere_reaches_the_customer_through_the_same_upgrade(client, db_session):
    # Catches: a file update that bypasses the release history, a preview that
    # sends, and a file update that touches the provider's source Workspace.
    ph, _provider, rh, cid, delivery, source, flows, target, copies = await _delivered(client, db_session)
    payload = await _release_file(client, ph, source, "Done on staging")

    preview = await _send_file(client, ph, cid, delivery, payload, dry_run=True)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["dry_run"] is True and body["would_publish"] is True and body["published"] is False
    assert body["version"] == "1.0.1" and body["level"] == "patch" and body["content_version"] == "1.0.0"
    assert any(key.startswith("workflow:") for key in body["components"]["changed"])
    workspace = (await client.get(f"/api/v1/workspaces/{target}", headers=rh)).json()
    assert workspace["blueprint_update"]["status"] != "update_available"

    sent = await _send_file(client, ph, cid, delivery, payload, release_notes="Tested on staging")
    assert sent.status_code == 200, sent.text
    assert sent.json()["published"] is True and sent.json()["content_version"] == "1.0.1"

    plan = (await client.get(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh)).json()
    applied = await client.post(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=rh, json={
        "expected_blueprint_fingerprint": plan["blueprint_fingerprint"],
        "expected_plan_fingerprint": plan["plan_fingerprint"],
        "configuration_resolutions": [
            {"key": item["key"], "resolution": "use_blueprint"} for item in plan["items"] if item["action"] != "unchanged"
        ],
    })
    assert applied.status_code == 200, applied.text
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Done on staging"
    source_flow = await db_session.get(WorkflowDefinition, flows["Intake"])
    await db_session.refresh(source_flow)
    assert source_flow.steps[-1]["name"] == "Done"


@pytest.mark.asyncio
async def test_a_file_from_another_workspace_or_with_files_before_acceptance_is_refused(client, db_session, monkeypatch):
    from packages.core.blueprints.package import asset_from_bytes
    from packages.core.services import client_delivery

    ph, provider, _rh, cid, delivery, source, _flows, target, _copies = await _delivered(client, db_session)
    payload = await _release_file(client, ph, source, "Done")
    unrelated = {**payload, "recipe": {**payload["recipe"], "workflows": [
        {**flow, "slug": f"other-{index}", "component_id": f"other-{index}", "name": f"Other {index}"}
        for index, flow in enumerate(payload["recipe"]["workflows"])
    ]}}
    refused = await _send_file(client, ph, cid, delivery, unrelated, dry_run=True)
    assert refused.status_code == 422 and "different Workspace" in refused.text

    # A package's files go into the customer's team, where their Workspace reads them.
    stored = {}

    async def fake_store(entity_id, assets):
        stored["entity_id"] = entity_id
        return {asset.sha256: f"/api/v1/fs/{entity_id}/marketplace/blueprint-assets/{asset.sha256}.png" for asset in assets}

    monkeypatch.setattr("packages.core.blueprints.package.store_assets", fake_store)
    asset = asset_from_bytes(b"png", name="cover.png", mime_type="image/png")
    with_file = await _release_file(client, ph, source, "Done with cover")
    with_file["manifest"]["cover_image_url"] = asset.placeholder
    user = await db_session.get(type(provider), provider.id)
    target_entity = (await db_session.get(Workspace, target)).entity_id
    result = await client_delivery.publish_update(
        db_session, user=user, client_id=cid, delivery_id=delivery, payload=with_file, assets=[asset],
    )
    assert result["published"] is True and stored["entity_id"] == target_entity

    row = await db_session.get(ClientWorkspaceDelivery, delivery)
    row.target_workspace_id = None
    with pytest.raises(ValueError, match="not accepted the delivery yet"):
        await client_delivery.publish_update(
            db_session, user=user, client_id=cid, delivery_id=delivery, payload=with_file, assets=[asset],
        )
