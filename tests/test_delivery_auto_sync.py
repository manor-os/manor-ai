"""Real persistence boundaries for browser-independent customer delivery updates."""
import asyncio
from copy import deepcopy
from datetime import timedelta
import pytest
from sqlalchemy import func, select

from packages.core.models.blueprint_registry import WorkspaceBlueprintUpgrade
from packages.core.models.channel import ChannelConfig
from packages.core.models.client_delivery import ClientWorkspaceDelivery, DeliverySyncUpdate
from packages.core.models.task import Task
from packages.core.models.workspace import Workspace
from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition
from packages.core.services.delivery_auto_sync import process_delivery, now, sync_views
from tests.test_client_delivery_updates import _apply_version, _delivered, _edit, _release_file, _send_file
from tests.test_team_package_releases import _export, _publish, _apply_upgrade


async def _process(db, delivery_id):
    await process_delivery(db, delivery_id)
    await db.commit()
    row = await db.get(ClientWorkspaceDelivery, delivery_id, populate_existing=True)
    return row.auto_sync


@pytest.mark.asyncio
async def test_delivery_sync_defers_runtime_setup_but_not_new_channel_bindings(client, db_session):
    ph, provider, rh, cid, delivery, source, _, target, copies = await _delivered(client, db_session, auto_follow=True)
    payload = await _release_file(client, ph, source, "New instructions")
    payload["contract"]["requires"]["mcp_servers"] = [{"slug": "chrome", "required": True}]
    sent = await _send_file(client, ph, cid, delivery, payload)
    assert sent.status_code == 200, sent.text
    manual = await client.post(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3/recommended", headers=rh, json={})
    assert manual.status_code == 409, manual.text
    state = await _process(db_session, delivery)
    assert state["state"] == "synced", state
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "New instructions"

    # Even the only available maintainer-owned account is not a customer selection.
    workspace = await db_session.get(Workspace, target)
    db_session.add(ChannelConfig(entity_id=workspace.entity_id, owner_user_id=provider.id,
                                 channel_type="slack", provider="slack_app", status="active"))
    await db_session.commit()
    payload["contract"]["channels"] = [{"channel_type": "slack", "required": True}]
    sent = await _send_file(client, ph, cid, delivery, payload)
    assert sent.status_code == 200, sent.text
    blocked = await _process(db_session, delivery)
    assert (blocked["state"], blocked["reason"]) == ("needs_attention", "setup")
    assert [item["kind"] for item in blocked["requirements"]] == ["channel"]
    assert blocked["applied_version"] == state["applied_version"]


@pytest.mark.asyncio
async def test_source_upgrade_captures_exact_snapshot_waits_then_applies_without_browser(client, db_session):
    ph, _provider, rh, _cid, delivery, source, flows, target, copies = await _delivered(
        client, db_session, auto_follow=True,
    )
    # A live translation worker writes overlays after installation without a
    # customer edit or a revision bump. Both Flow steps and binding text change.
    for flow in copies.values():
        translated = deepcopy(flow.steps)
        translated[-1]["i18n"] = {"zh": {"name": "完成", "_auto": "qa-source"}}
        flow.steps = translated
    for binding in (await db_session.scalars(select(WorkflowBinding).where(
        WorkflowBinding.workspace_id == target,
    ))).all():
        binding.config = {**binding.config, "i18n": {"zh": {"name": "流程", "_auto": "qa-binding"}}}
    await db_session.commit()
    payload = await _export(client, ph, source)
    for flow in payload["recipe"]["workflows"]:
        flow["steps"][-1]["name"] = "Released fix"
    dry = await _publish(client, ph, source, payload, adopt=True, dry_run=True)
    assert dry.status_code == 200, dry.text
    published = await _publish(client, ph, source, payload, adopt=True)
    assert published.status_code == 200, published.text
    assert not await db_session.scalar(select(DeliverySyncUpdate.id).where(DeliverySyncUpdate.delivery_id == delivery))
    # Only applying the source release triggers delivery, not file publication.
    await _apply_upgrade(client, ph, source)
    event = await db_session.scalar(select(DeliverySyncUpdate).where(DeliverySyncUpdate.delivery_id == delivery))
    assert event is not None
    event_id = event.id
    visible = await client.get(f"/api/v1/workspaces/{target}/collaboration", headers=rh)
    assert visible.json()["auto_sync"]["state"] == "pending"
    # A subsequent ordinary source edit must never leak into the pinned update.
    await _edit(client, ph, flows["Intake"], "Unreleased draft")
    ws = await db_session.get(Workspace, target)
    task = Task(entity_id=ws.entity_id, workspace_id=target, title="Customer video render", status="in_progress")
    db_session.add(task)
    await db_session.commit()
    assert (await _process(db_session, delivery))["state"] == "waiting"
    await db_session.refresh(task)
    assert task.status == "in_progress"
    task.status = "completed"
    await db_session.commit()
    state = await _process(db_session, delivery)
    assert state["state"] == "synced", state
    for row in copies.values():
        await db_session.refresh(row)
        assert row.steps[-1]["name"] == "Released fix"
    await db_session.refresh(event)
    assert event.id == event_id and event.status == "applied" and event.next_attempt_at is None
    history = await db_session.scalar(select(func.count()).select_from(WorkspaceBlueprintUpgrade).where(
        WorkspaceBlueprintUpgrade.workspace_id == target,
    ))
    await _process(db_session, delivery)
    assert await db_session.scalar(select(func.count()).select_from(WorkspaceBlueprintUpgrade).where(
        WorkspaceBlueprintUpgrade.workspace_id == target,
    )) == history == 1
    # Pausing prevents writes but resuming still follows the latest confirmed
    # source release, even if the source was upgraded while following was off.
    policy = f"/api/v1/workspaces/{target}/delivery-auto-sync"
    assert (await client.put(policy, headers=rh, json={"enabled": False})).status_code == 200
    await _edit(client, ph, flows["Intake"], "Released fix")
    for flow in payload["recipe"]["workflows"]:
        flow["steps"][-1]["name"] = "Next confirmed release"
    assert (await _publish(client, ph, source, payload)).status_code == 200
    await _apply_upgrade(client, ph, source)
    await _process(db_session, delivery)
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Released fix"
    assert (await client.put(policy, headers=rh, json={"enabled": True})).status_code == 200
    assert (await _process(db_session, delivery))["state"] == "synced"
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Next confirmed release"


@pytest.mark.asyncio
async def test_a_source_going_back_to_an_older_release_holds_it_from_its_clients(client, db_session):
    # Catches: an older source release pushed to following customers (R11), or
    # resuming a customer's following that delivers the held older snapshot.
    from tests.test_client_workspace_delivery import register

    ph, _provider, rh, cid, delivery, source, _flows, target, copies = await _delivered(
        client, db_session, auto_follow=True,
    )
    payload = await _export(client, ph, source)
    versions = []
    for label in ("First release", "Second release"):
        for flow in payload["recipe"]["workflows"]:
            flow["steps"][-1]["name"] = label
        published = await _publish(client, ph, source, payload, adopt=not versions)
        assert published.status_code == 200, published.text
        versions.append(published.json()["version"])
        await _apply_upgrade(client, ph, source)
        assert (await _process(db_session, delivery))["state"] == "synced"
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Second release"
    # A second client invited now, who accepts only after the source went back.
    later_headers, later = await register(client, db_session, "later_recipient")
    contact = (await client.post(f"/api/v1/clients/{cid}/contacts", headers=ph,
                                 json={"name": "Later", "email": later.email})).json()
    invited = await client.post(f"/api/v1/clients/{cid}/deliveries", headers=ph,
                                json={"workspace_id": source, "contact_id": contact["id"]})
    assert invited.status_code == 201, invited.text

    back = await _apply_version(client, ph, source, versions[0])
    assert (back["deliveries_queued"], back["deliveries_held"]) == (0, 2)
    assert back["notices"] and "did not change" in back["notices"][0]
    held = (await db_session.scalars(select(DeliverySyncUpdate).where(
        DeliverySyncUpdate.delivery_id == delivery, DeliverySyncUpdate.trigger_id.startswith("downgrade:"),
    ))).one()
    assert (held.status, held.next_attempt_at) == ("parked", None)
    await _process(db_session, delivery)
    # Resuming follows the latest release that went forward, never the held one.
    policy = f"/api/v1/workspaces/{target}/delivery-auto-sync"
    assert (await client.put(policy, headers=rh, json={"enabled": False})).status_code == 200
    assert (await client.put(policy, headers=rh, json={"enabled": True})).status_code == 200
    await _process(db_session, delivery)
    await db_session.refresh(copies["Intake"])
    await db_session.refresh(held)
    assert copies["Intake"].steps[-1]["name"] == "Second release"
    assert held.status == "parked"
    # Accepting with following on gets what was offered, not the held older release.
    token = invited.json()["invite_path"].rsplit("/", 1)[-1]
    accepted = await client.post(f"/api/v1/client-deliveries/invites/{token}/accept", headers=later_headers,
                                 json={"auto_follow": True})
    assert accepted.status_code == 200, accepted.text
    await _process(db_session, invited.json()["id"])
    later_flows = (await db_session.scalars(select(WorkflowDefinition).join(
        WorkflowBinding, WorkflowBinding.workflow_id == WorkflowDefinition.id,
    ).where(WorkflowBinding.workspace_id == accepted.json()["target_workspace_id"],
            WorkflowDefinition.name == "Intake"))).all()
    assert [flow.steps[-1]["name"] for flow in later_flows] == ["Second release"]
    # The next release that goes forward reaches the customer again.
    for flow in payload["recipe"]["workflows"]:
        flow["steps"][-1]["name"] = "Third release"
    assert (await _publish(client, ph, source, payload)).status_code == 200
    forward = await _apply_upgrade(client, ph, source)
    assert forward["target_version"] not in versions
    assert (await _process(db_session, delivery))["state"] == "synced"
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Third release"


async def _three_releases(client, db_session):
    ph, _provider, rh, cid, delivery, source, _flows, target, copies = await _delivered(
        client, db_session, auto_follow=True,
    )
    payload = await _export(client, ph, source)
    versions = []
    for label in ("First release", "Second release", "Third release"):
        for flow in payload["recipe"]["workflows"]:
            flow["steps"][-1]["name"] = label
        published = await _publish(client, ph, source, payload, adopt=not versions)
        assert published.status_code == 200, published.text
        versions.append(published.json()["version"])
        await _apply_upgrade(client, ph, source)
        assert (await _process(db_session, delivery))["state"] == "synced"
    return ph, cid, delivery, source, payload, copies, versions


async def _client_step(db_session, copies):
    await db_session.refresh(copies["Intake"])
    return copies["Intake"].steps[-1]["name"]


@pytest.mark.asyncio
async def test_a_client_keeps_a_newer_release_while_the_source_stays_below_it(client, db_session):
    # Catches: an older release reaching a client after the source went back,
    # by re-applying it or by stepping only part of the way forward again; a
    # client invited after going back never getting later steps; a normal
    # forward release no longer queued.
    from tests.test_client_workspace_delivery import register

    ph, cid, delivery, source, payload, copies, versions = await _three_releases(client, db_session)
    back = await _apply_version(client, ph, source, versions[0])
    assert (back["deliveries_queued"], back["deliveries_held"]) == (0, 1)
    again = await _apply_version(client, ph, source, versions[0])
    assert (again["deliveries_queued"], again["deliveries_held"]) == (0, 1)
    assert again["notices"] and "newer version" in again["notices"][0]
    await _process(db_session, delivery)
    assert await _client_step(db_session, copies) == "Third release"

    # A client invited now starts from the release the source runs now.
    later_headers, later = await register(client, db_session, "after_going_back")
    contact = (await client.post(f"/api/v1/clients/{cid}/contacts", headers=ph,
                                 json={"name": "Later", "email": later.email})).json()
    invited = await client.post(f"/api/v1/clients/{cid}/deliveries", headers=ph,
                                json={"workspace_id": source, "contact_id": contact["id"]})
    assert invited.status_code == 201, invited.text
    token = invited.json()["invite_path"].rsplit("/", 1)[-1]
    accepted = await client.post(f"/api/v1/client-deliveries/invites/{token}/accept", headers=later_headers,
                                 json={"auto_follow": True})
    assert accepted.status_code == 200, accepted.text
    later_intake = (await db_session.scalars(select(WorkflowDefinition).join(
        WorkflowBinding, WorkflowBinding.workflow_id == WorkflowDefinition.id,
    ).where(WorkflowBinding.workspace_id == accepted.json()["target_workspace_id"],
            WorkflowDefinition.name == "Intake"))).one()
    later_copies = {"Intake": later_intake}
    assert await _client_step(db_session, later_copies) == "First release"

    # Partly forward: newer for the later client, still older for the first.
    partly = await _apply_version(client, ph, source, versions[1])
    assert (partly["deliveries_queued"], partly["deliveries_held"]) == (1, 1)
    # The status lists show the held release apart from the one on its way.
    rows = [await db_session.get(ClientWorkspaceDelivery, delivery, populate_existing=True),
            await db_session.get(ClientWorkspaceDelivery, invited.json()["id"], populate_existing=True)]
    views = await sync_views(db_session, rows)
    assert views[delivery]["held_source_version"] == versions[1] and views[delivery]["state"] != "pending"
    assert (views[rows[1].id]["state"], views[rows[1].id]["source_version"]) == ("pending", versions[1])
    assert "held_source_version" not in views[rows[1].id]
    await _process(db_session, delivery)
    await _process(db_session, invited.json()["id"])
    assert await _client_step(db_session, copies) == "Third release"
    assert await _client_step(db_session, later_copies) == "Second release"

    # A release past what every client has goes to all of them, as before.
    for flow in payload["recipe"]["workflows"]:
        flow["steps"][-1]["name"] = "Fourth release"
    assert (await _publish(client, ph, source, payload)).status_code == 200
    await _apply_upgrade(client, ph, source)
    forward = (await db_session.scalars(select(DeliverySyncUpdate).where(
        DeliverySyncUpdate.delivery_id.in_((delivery, invited.json()["id"])),
        DeliverySyncUpdate.status == "pending",
    ))).all()
    assert len(forward) == 2 and not any(e.trigger_id.startswith("downgrade:") for e in forward)
    assert (await _process(db_session, delivery))["state"] == "synced"
    assert (await _process(db_session, invited.json()["id"]))["state"] == "synced"
    assert await _client_step(db_session, copies) == "Fourth release"
    assert await _client_step(db_session, later_copies) == "Fourth release"


@pytest.mark.asyncio
async def test_undoing_the_source_update_then_applying_it_again_stays_held(client, db_session):
    # Catches: /blueprint/revert (which captures nothing) followed by applying
    # the release it went back to, reaching a client who already has newer.
    ph, _cid, delivery, source, _payload, copies, versions = await _three_releases(client, db_session)
    reverted = await client.post(f"/api/v1/workspaces/{source}/blueprint/revert", headers=ph)
    assert reverted.status_code == 200, reverted.text
    again = await _apply_version(client, ph, source, versions[1])
    assert (again["deliveries_queued"], again["deliveries_held"]) == (0, 1)
    await _process(db_session, delivery)
    assert await _client_step(db_session, copies) == "Third release"


@pytest.mark.asyncio
async def test_a_source_release_of_unknown_version_is_held_from_a_client_with_a_known_one(client, db_session):
    # Catches: right after adopting a team package the source record has no
    # version, so nothing proves the snapshot is not older than the client's.
    from sqlalchemy.orm.attributes import flag_modified

    from packages.core.services.delivery_auto_sync import capture_source_upgrade

    ph, _cid, delivery, source, _payload, copies, _versions = await _three_releases(client, db_session)
    workspace = await db_session.get(Workspace, source)
    settings = deepcopy(workspace.settings)
    settings["_blueprint"]["blueprint_version"] = None
    settings["_blueprint"].pop("package", None)
    workspace.settings = settings
    flag_modified(workspace, "settings")
    assert await capture_source_upgrade(db_session, workspace, "after-adoption") == (0, 1)
    await db_session.commit()
    await _process(db_session, delivery)
    assert await _client_step(db_session, copies) == "Third release"


@pytest.mark.asyncio
async def test_an_unsent_release_the_source_went_back_from_never_goes_out(client, db_session):
    # Catches: a forward snapshot still waiting when the source goes back
    # being sent anyway, after the older one was held.
    ph, _provider, _rh, _cid, delivery, source, _flows, _target, copies = await _delivered(
        client, db_session, auto_follow=True,
    )
    payload = await _export(client, ph, source)
    versions = []
    for label in ("First release", "Broken release"):
        for flow in payload["recipe"]["workflows"]:
            flow["steps"][-1]["name"] = label
        published = await _publish(client, ph, source, payload, adopt=not versions)
        assert published.status_code == 200, published.text
        versions.append(published.json()["version"])
        await _apply_upgrade(client, ph, source)
        if len(versions) == 1:
            assert (await _process(db_session, delivery))["state"] == "synced"
    # The client already has the release the source went back to: nothing older goes out.
    back = await _apply_version(client, ph, source, versions[0])
    assert (back["deliveries_queued"], back["deliveries_held"]) == (1, 0)
    events = {e.source_version: e for e in (await db_session.scalars(select(DeliverySyncUpdate).where(
        DeliverySyncUpdate.delivery_id == delivery, ~DeliverySyncUpdate.trigger_id.startswith("downgrade:"),
    ))).all()}
    assert (events[versions[1]].status, events[versions[1]].next_attempt_at) == ("superseded", None)
    await _process(db_session, delivery)
    assert await _client_step(db_session, copies) == "First release"


@pytest.mark.asyncio
async def test_managed_trial_reconciles_retained_definitions_on_the_same_release(client, db_session):
    ph, _, rh, cid, delivery, source, _, target, copies = await _delivered(client, db_session, auto_follow=True)
    payload = await _release_file(client, ph, source, "Pinned intake")
    payload["recipe"].setdefault("operating_model", {})["app_view"] = {"version": 1, "title": "Source view"}
    published = await _send_file(client, ph, cid, delivery, payload)
    assert published.status_code == 200, published.text
    assert (await _process(db_session, delivery))["state"] == "synced"
    workspace = await db_session.get(Workspace, target, populate_existing=True)
    workspace.operating_model = {**workspace.operating_model, "app_view": {"version": 1, "title": "Local view"}}
    await db_session.commit()
    await _edit(client, rh, copies["Intake"].id, "Retained workflow")
    policy = f"/api/v1/clients/{cid}/deliveries/{delivery}/auto-sync"
    response = await client.put(policy, headers=ph, json={"enabled": True, "source_managed": True})
    assert response.status_code == 200, response.text
    state = await _process(db_session, delivery)
    assert state["state"] == "synced", state
    await db_session.refresh(copies["Intake"])
    await db_session.refresh(workspace)
    assert copies["Intake"].steps[-1]["name"] == "Pinned intake"
    assert workspace.operating_model["app_view"]["title"] == "Source view"


@pytest.mark.asyncio
async def test_following_continues_after_acceptance_keeps_edits_and_pauses_on_revert(client, db_session):
    ph, _provider, rh, cid, delivery, _source, flows, target, copies = await _delivered(
        client, db_session, auto_follow=True,
    )
    confirmed = await client.post(f"/api/v1/workspaces/{target}/delivery-phase", headers=rh,
                                  json={"action": "accept", "provider": "keep"})
    assert confirmed.status_code == 200, confirmed.text
    assert (await client.put(f"/api/v1/clients/{cid}/deliveries/{delivery}/auto-sync", headers=ph,
                             json={"enabled": True, "source_managed": True})).status_code == 409
    await _edit(client, rh, copies["Follow up"].id, "Customer document wording")
    for flow in flows.values():
        await _edit(client, ph, flow, "Provider fix")
    published = await client.post(f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph, json={})
    assert published.status_code == 200 and published.json()["offered"] is None
    state = await _process(db_session, delivery)
    assert state["state"] == "needs_attention" and state["reason"] == "local_changes", state
    await db_session.refresh(copies["Intake"])
    await db_session.refresh(copies["Follow up"])
    assert copies["Intake"].steps[-1]["name"] == "Provider fix"
    assert copies["Follow up"].steps[-1]["name"] == "Customer document wording"
    assert (await client.put(f"/api/v1/workspaces/{target}/delivery-auto-sync", headers=rh,
                            json={"enabled": True})).status_code == 200
    assert (await _process(db_session, delivery))["reason"] == "local_changes"
    assert await db_session.scalar(select(func.count()).select_from(WorkspaceBlueprintUpgrade).where(
        WorkspaceBlueprintUpgrade.workspace_id == target,
    )) == 1  # Rechecking unresolved customization must preserve the actual undo point.
    # The user can undo the config update, and a late duplicate cannot undo that choice.
    reverted = await client.post(f"/api/v1/workspaces/{target}/blueprint/revert", headers=rh)
    assert reverted.status_code == 200, reverted.text
    state = await _process(db_session, delivery)
    assert state["enabled"] is False and state["reason"] == "rollback"
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Done"


@pytest.mark.asyncio
async def test_revoked_access_customer_pause_and_historical_consent_cannot_be_bypassed(client, db_session):
    ph, _provider, rh, cid, delivery, _source, flows, target, copies = await _delivered(client, db_session, auto_follow=True)
    policy = f"/api/v1/clients/{cid}/deliveries/{delivery}/auto-sync"
    customer_policy = f"/api/v1/workspaces/{target}/delivery-auto-sync"
    assert (await client.put(customer_policy, headers=ph, json={"enabled": True})).status_code == 404
    assert (await client.put(policy, headers=rh, json={"enabled": True})).status_code == 404
    assert (await client.put(customer_policy, headers=rh, json={"enabled": False})).status_code == 200
    assert (await client.put(policy, headers=ph, json={"enabled": True})).status_code == 403
    assert (await client.put(customer_policy, headers=rh, json={"enabled": True})).status_code == 200
    await _edit(client, ph, flows["Intake"], "Must not apply")
    assert (await client.post(f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph, json={})).status_code == 200
    assert (await client.post(f"/api/v1/workspaces/{target}/delivery-phase", headers=rh,
                             json={"action": "accept", "provider": "keep"})).status_code == 200
    data = (await client.get(f"/api/v1/workspaces/{target}/collaboration", headers=rh)).json()
    grant = next(g for g in data["grants"] if g["role"] == "maintainer")
    revoked = await client.post(f"/api/v1/workspaces/{target}/collaboration/{grant['id']}/revoke", headers=rh)
    assert revoked.status_code == 200, revoked.text
    state = await _process(db_session, delivery)
    assert state["state"] == "needs_attention" and state["reason"] == "authorization", state
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Done"
    row = await db_session.get(ClientWorkspaceDelivery, delivery)
    row.auto_sync = {}  # Historical formal delivery: no lasting follow consent.
    row.phase = "delivered"
    await db_session.commit()
    assert (await client.put(policy, headers=ph, json={"enabled": True})).status_code == 409


@pytest.mark.asyncio
async def test_retry_is_durable_and_acceptance_is_bound_to_reviewed_revision(client, db_session, monkeypatch):
    from packages.core.blueprints import recommended_upgrade

    ph, _provider, rh, cid, delivery, _source, flows, target, _copies = await _delivered(client, db_session, auto_follow=True)
    assert (await client.post(f"/api/v1/workspaces/{target}/delivery-phase", headers=rh,
                             json={"action": "request_acceptance"})).status_code == 200
    await _edit(client, ph, flows["Intake"], "Version two")
    await client.post(f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph, json={})
    original = recommended_upgrade.apply_recommended

    async def interrupted(*args, **kwargs):
        raise RuntimeError("temporary worker failure")

    monkeypatch.setattr(recommended_upgrade, "apply_recommended", interrupted)
    state = await _process(db_session, delivery)
    assert state["state"] == "retrying" and state["attempts"] == 1
    event = await db_session.scalar(select(DeliverySyncUpdate).where(DeliverySyncUpdate.delivery_id == delivery))
    assert event.next_attempt_at > now()
    for _ in range(4):
        state = await _process(db_session, delivery)
    assert state["state"] == "failed" and state["attempts"] == 5
    await db_session.refresh(event)
    assert event.next_attempt_at is None
    assert (await _process(db_session, delivery))["attempts"] == 5
    monkeypatch.setattr(recommended_upgrade, "apply_recommended", original)
    assert (await client.put(f"/api/v1/workspaces/{target}/delivery-auto-sync", headers=rh,
                            json={"enabled": True})).status_code == 200
    assert (await _process(db_session, delivery))["state"] == "synced"
    row = await db_session.get(ClientWorkspaceDelivery, delivery)
    assert row.phase == "trial"  # A new configuration invalidates the old review.
    response = await client.post(f"/api/v1/workspaces/{target}/delivery-phase", headers=rh,
                                 json={"action": "accept", "provider": "keep", "expected_revision": "stale"})
    assert response.status_code == 409
    response = await client.post(f"/api/v1/workspaces/{target}/delivery-phase", headers=rh, json={
        "action": "accept", "provider": "keep", "expected_revision": row.acceptance["configuration_revision"],
    })
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_outbox_recovers_lost_dispatch_and_serializes_duplicate_workers(client, db_session, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from packages.core.tasks import delivery_tasks

    ph, _provider, _rh, cid, delivery, _source, flows, target, copies = await _delivered(
        client, db_session, auto_follow=True,
    )
    for label in ("Second release", "Latest release"):
        await _edit(client, ph, flows["Intake"], label)
        response = await client.post(f"/api/v1/clients/{cid}/deliveries/{delivery}/publish-update", headers=ph, json={})
        assert response.status_code == 200, response.text
    # The actual dispatcher/worker use isolated PostgreSQL; only broker delivery is replaced.
    monkeypatch.setattr(delivery_tasks, "async_session", async_sessionmaker(db_session.bind, expire_on_commit=False))
    dispatched = []
    monkeypatch.setattr(delivery_tasks.apply_delivery_update, "delay", dispatched.append)
    assert await delivery_tasks.dispatch_updates() == 1
    assert dispatched == [delivery]
    assert await delivery_tasks.dispatch_updates() == 0
    # Lost queue message: the durable dispatch lease eventually permits redelivery.
    later = now() + timedelta(minutes=6)
    monkeypatch.setattr(delivery_tasks, "now", lambda: later)
    assert await delivery_tasks.dispatch_updates() == 1
    await asyncio.wait_for(asyncio.gather(
        delivery_tasks.apply_update(delivery), delivery_tasks.apply_update(delivery),
    ), timeout=20)
    await db_session.refresh(copies["Intake"])
    assert copies["Intake"].steps[-1]["name"] == "Latest release"
    assert await db_session.scalar(select(func.count()).select_from(WorkspaceBlueprintUpgrade).where(
        WorkspaceBlueprintUpgrade.workspace_id == target,
    )) == 1
    states = (await db_session.scalars(select(DeliverySyncUpdate.status).where(
        DeliverySyncUpdate.delivery_id == delivery,
    ))).all()
    assert sorted(states) == ["applied", "superseded"]


@pytest.mark.asyncio
async def test_migration_enables_only_historical_trial_authority_and_is_repeatable(db_session):
    import importlib
    import uuid
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module("packages.core.migrations.versions.20261117_01_delivery_auto_sync")
    connection = await db_session.connection()

    def check(conn):
        schema = f"delivery_sync_test_{uuid.uuid4().hex}"
        conn.execute(sa.schema.CreateSchema(schema))
        conn.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
        conn.execute(sa.text("CREATE TABLE client_workspace_deliveries (id text, phase text, status text)"))
        conn.execute(sa.text("""INSERT INTO client_workspace_deliveries VALUES
            ('trial', 'trial', 'delivered'), ('formal', 'delivered', 'delivered'),
            ('revoked', 'trial', 'revoked')"""))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            policies = dict(conn.execute(sa.text("SELECT id, auto_sync FROM client_workspace_deliveries")).all())
            assert policies["trial"]["enabled"] is True and policies["trial"]["consented"] is False
            assert policies["formal"] == policies["revoked"] == {}
            conn.execute(sa.text("UPDATE client_workspace_deliveries SET auto_sync = '{}' WHERE id = 'trial'"))
            migration.upgrade()
            assert conn.execute(sa.text("SELECT auto_sync FROM client_workspace_deliveries WHERE id = 'trial'")).scalar_one() == {}
            migration.downgrade()
            assert not sa.inspect(conn).has_table("delivery_sync_updates")
        conn.execute(sa.text("SET LOCAL search_path TO public"))
        conn.execute(sa.schema.DropSchema(schema, cascade=True))

    await connection.run_sync(check)
