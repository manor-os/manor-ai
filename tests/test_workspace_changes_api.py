"""Workspace change history over REST: scope, permissions, content, undo and drift."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tests.auth_helpers import register_user_and_get_token
from packages.core.models.automation_revision import AutomationRevision
from packages.core.models.base import generate_ulid

# asyncio_mode is auto: a module-wide asyncio mark would also land on the sync test.
_BAD_CURSOR = "This page link is not valid; list the changes again."
_STEPS = [{"id": "trigger", "type": "trigger", "name": "Start", "config": {}, "next": ["end"]},
          {"id": "end", "type": "end", "name": "Done", "config": {}, "next": []}]


@pytest.fixture
def devops_on(monkeypatch):
    from packages.core.services import feature_flags

    state = {"on": True}

    async def is_enabled(db, key, *, entity_id=None, user_id=None, fallback=False):
        return state["on"] if key == "workspace_devops" else fallback

    monkeypatch.setattr(feature_flags, "is_enabled", is_enabled)
    return state


async def _owner(client, name):
    registered = await register_user_and_get_token(client, {
        "username": f"{name}_owner", "email": f"{name}_owner@example.test",
        "password": "ChangeHistory2026!", "entity_name": f"{name} team",
    })
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    created = await client.post("/api/v1/workspaces", headers=headers, json={"name": name})
    assert created.status_code == 201, created.text
    return headers, created.json()["id"], me


async def _member(entity_id: str, workspace_id: str, username: str, ws_role: str = "viewer"):
    """A plain company member holding ``ws_role`` in one Workspace: (id, headers)."""
    # Copied from tests/test_approval_matrix_api.py (importing it would collect it twice).
    import packages.core.database as dbmod
    from packages.core.governance.approval_policy_service import initialize_personal_approval
    from packages.core.models.user import User, UserMembership
    from packages.core.models.workspace import WorkspaceStaff
    from packages.core.services.auth_service import create_access_token, hash_password

    async with dbmod.async_session() as db:
        member = User(id=generate_ulid(), entity_id=entity_id, email=f"{username}@test.com",
                      display_name=username, password_hash=hash_password("pass123"), role="member")
        db.add_all([member, UserMembership(id=generate_ulid(), user_id=member.id, entity_id=entity_id,
                                           role="member", status="active", is_primary=True)])
        await db.flush()
        await initialize_personal_approval(db, user_id=member.id, entity_id=entity_id)
        db.add(WorkspaceStaff(id=generate_ulid(), workspace_id=workspace_id, user_id=member.id,
                              role=ws_role, status="active"))
        await db.commit()
    return member.id, {"Authorization": f"Bearer {create_access_token(member.id, entity_id, 'member')}"}


async def _log(**fields) -> str:
    import packages.core.database as dbmod

    async with dbmod.async_session() as db:
        row = AutomationRevision(id=generate_ulid(), source="ui", changed_by_kind="user", **fields)
        db.add(row)
        await db.commit()
    return row.id


async def _flow(client, headers, workspace_id, name="Intake"):
    body = {"name": name, "steps": _STEPS}
    if workspace_id:
        body["workspace_id"] = workspace_id
    created = await client.post("/api/v1/workflows", headers=headers, json=body)
    assert created.status_code in (200, 201), created.text
    return created.json()


async def test_the_change_list_is_newest_first_paged_and_content_on_request(client, db_session, devops_on):
    # Catches: oldest-first or unstable paging, content leaking into the plain
    # list, a change without its author, and a detail that loses before/after.
    headers, workspace_id, me = await _owner(client, "change_list")
    flow = await _flow(client, headers, workspace_id)
    for name in ("Intake 2", "Intake 3"):
        edited = await client.put(f"/api/v1/workflows/{flow['id']}", headers=headers, json={"name": name})
        assert edited.status_code == 200, edited.text
    base = f"/api/v1/workspaces/{workspace_id}/changes"

    first = await client.get(base, headers=headers, params={"target_kind": "workflow_definition", "limit": 2})
    assert first.status_code == 200, first.text
    page = first.json()
    assert [item["operation"] for item in page["items"]] == ["update", "update"]
    assert page["items"][0]["changed_fields"] == ["name"] and "after" not in page["items"][0]
    assert page["items"][0]["actor"] == {"kind": "user", "id": me["id"], "client": None}
    assert page["items"][0]["summary"]
    rest = await client.get(base, headers=headers, params={"target_kind": "workflow_definition",
                                                           "cursor": page["next_cursor"]})
    assert [item["operation"] for item in rest.json()["items"]] == ["create"]
    assert rest.json()["next_cursor"] is None and page["history_complete_since"]

    detail = await client.get(f"{base}/{page['items'][0]['id']}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert (detail.json()["before"], detail.json()["after"]) == ({"name": "Intake 2"}, {"name": "Intake 3"})

    for params in ({"cursor": "not a cursor"}, {"target_kind": "spreadsheet"}, {"source": "UI"}):
        refused = await client.get(base, headers=headers, params=params)
        assert refused.status_code == 422, refused.text


async def test_change_history_needs_manage_and_the_feature(client, db_session, devops_on):
    # Catches: a Workspace viewer reading the history, another Workspace's
    # change read through this one, and the routes answering with the feature off.
    headers, workspace_id, me = await _owner(client, "change_perm")
    _viewer_id, viewer = await _member(me["entity_id"], workspace_id, "change_viewer")
    denied = await client.get(f"/api/v1/workspaces/{workspace_id}/changes", headers=viewer)
    assert denied.status_code == 403, denied.text

    other = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Elsewhere"})).json()["id"]
    await _flow(client, headers, other, name="Not here")
    elsewhere = (await client.get(f"/api/v1/workspaces/{other}/changes", headers=headers)).json()["items"]
    assert elsewhere
    crossed = await client.get(f"/api/v1/workspaces/{workspace_id}/changes/{elsewhere[0]['id']}", headers=headers)
    assert crossed.status_code == 404, crossed.text

    # Undo: the same three gates, before anything is planned.
    crossed = await client.post(f"/api/v1/workspaces/{workspace_id}/changes/{elsewhere[0]['id']}/revert",
                                headers=headers, json={})
    assert crossed.status_code == 404, crossed.text
    own = await _log(entity_id=me["entity_id"], workspace_id=workspace_id, target_kind="goal",
                     target_id=generate_ulid(), revision=1, operation="update",
                     before={"title": "A"}, after={"title": "B"})
    undo = f"/api/v1/workspaces/{workspace_id}/changes/{own}/revert"
    assert (await client.post(undo, headers=viewer, json={})).status_code == 403
    # Drift: the same gates; a Workspace built by hand has no release to drift from.
    assert (await client.get(f"/api/v1/workspaces/{workspace_id}/drift", headers=viewer)).status_code == 403
    by_hand = (await client.get(f"/api/v1/workspaces/{workspace_id}/drift", headers=headers)).json()
    assert (by_hand["status"], by_hand["method"], by_hand["items"]) == ("not_from_blueprint", "none", [])

    devops_on["on"] = False
    for path in ("changes", f"changes/{elsewhere[0]['id']}", "blueprint/releases", "drift"):
        hidden = await client.get(f"/api/v1/workspaces/{other}/{path}", headers=headers)
        assert hidden.status_code == 404, (path, hidden.text)
    hidden = await client.post(undo, headers=headers, json={})
    assert hidden.status_code == 404, hidden.text


async def test_a_shared_flow_shows_up_with_its_content(client, db_session, devops_on):
    # Catches: a company-wide Flow this Workspace runs missing from its history.
    headers, workspace_id, me = await _owner(client, "change_shared")
    shared = await _flow(client, headers, None, name="Shared")
    bound = await client.post("/api/v1/workflows/bindings", headers=headers, json={
        "workflow_id": shared["id"], "workspace_id": workspace_id, "trigger_type": "manual"})
    assert bound.status_code in (200, 201), bound.text
    items = (await client.get(f"/api/v1/workspaces/{workspace_id}/changes", headers=headers,
                              params={"target_id": shared["id"], "include_content": True})).json()["items"]
    assert [item["operation"] for item in items] == ["create"]
    assert items[0]["content_hidden"] is False and items[0]["after"]["name"] == "Shared"


async def test_a_private_skill_homed_here_stays_hidden_from_a_member_who_owns_the_workspace(
    client, db_session, devops_on,
):
    # Catches: managing a Workspace standing in for VIEW on a private Skill homed
    # in it (its prompt, its named summary, a conversation id elsewhere leaking).
    import packages.core.database as dbmod
    from packages.core.models.skill import Skill

    headers, workspace_id, me = await _owner(client, "private_skill")
    _member_id, member = await _member(me["entity_id"], workspace_id, "skill_ws_owner", "owner")
    skill_id = generate_ulid()
    async with dbmod.async_session() as db:
        db.add(Skill(id=skill_id, entity_id=me["entity_id"], owner_user_id=me["id"], workspace_id=workspace_id,
                     visibility="private", name="Confidential pricing", system_prompt="TOPSECRET-A"))
        await db.commit()
    common = {"entity_id": me["entity_id"], "workspace_id": workspace_id, "target_kind": "skill"}
    await _log(**common, target_id=skill_id, revision=2, operation="update",
               before={"system_prompt": "TOPSECRET-A"}, after={"system_prompt": "TOPSECRET-B"},
               summary="Changed the skill “Confidential pricing”", context={
                   "conversation_id": generate_ulid(), "upgrade_id": "up-1", "on_behalf_of_user_id": me["id"]})
    # Gone Skills: a private owner in the delete row decides; otherwise home here does.
    gone_private = await _log(**common, target_id=generate_ulid(), revision=2, operation="delete",
                              before={"system_prompt": "TOPSECRET-C", "visibility": "private",
                                      "owner_user_id": me["id"]})
    gone_here = await _log(**common, target_id=generate_ulid(), revision=2, operation="delete",
                           before={"system_prompt": "plain"})
    assert (await client.get(f"/api/v1/skills/{skill_id}", headers=member)).status_code == 404

    base = f"/api/v1/workspaces/{workspace_id}/changes"
    listed = await client.get(base, headers=member, params={"target_kind": "skill", "include_content": True})
    assert listed.status_code == 200, listed.text
    items = {item["target_id"]: item for item in listed.json()["items"]}
    hidden = items[skill_id]
    assert (hidden["content_hidden"], "before" in hidden, "after" in hidden) == (True, False, False)
    assert hidden["summary"] == "Changed a Skill" and hidden["changed_fields"] == ["system_prompt"]
    assert hidden["context"] == {"upgrade_id": "up-1", "on_behalf_of_user_id": me["id"]}
    by_id = {item["id"]: item for item in items.values()}
    assert by_id[gone_private]["content_hidden"] is True and "TOPSECRET" not in listed.text
    assert by_id[gone_here]["content_hidden"] is False and by_id[gone_here]["before"] == {"system_prompt": "plain"}
    detail = (await client.get(f"{base}/{hidden['id']}", headers=member)).json()
    assert detail["content_hidden"] is True and "after" not in detail

    mine = (await client.get(base, headers=headers, params={"target_id": skill_id,
                                                            "include_content": True})).json()["items"]
    assert mine[0]["content_hidden"] is False and mine[0]["after"] == {"system_prompt": "TOPSECRET-B"}


async def test_a_flow_shared_from_a_workspace_the_reader_cannot_view_stays_hidden(client, db_session, devops_on):
    # Catches: a member managing this Workspace reading a Flow homed in another
    # Workspace of the company that they may not open.
    headers, workspace_id, me = await _owner(client, "shared_hidden")
    other = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Board room"})).json()["id"]
    flow = await _flow(client, headers, other, name="Board pricing")
    # REST binds only a Flow homed here or company-wide; the history must hold
    # for any binding that reaches one homed elsewhere, so write it directly.
    import packages.core.database as dbmod
    from packages.core.models.workflow import WorkflowBinding

    async with dbmod.async_session() as db:
        db.add(WorkflowBinding(id=generate_ulid(), entity_id=me["entity_id"], workflow_id=flow["id"],
                               workspace_id=workspace_id, trigger_type="manual", trigger_config={},
                               variables={}, config={}))
        await db.commit()
    _member_id, member = await _member(me["entity_id"], workspace_id, "flow_ws_owner", "owner")
    assert (await client.get(f"/api/v1/workflows/{flow['id']}", headers=member)).status_code in (403, 404)

    items = (await client.get(f"/api/v1/workspaces/{workspace_id}/changes", headers=member,
                              params={"target_id": flow["id"], "include_content": True})).json()["items"]
    assert [item["operation"] for item in items] == ["create"]
    assert items[0]["content_hidden"] is True and "after" not in items[0]
    assert "Board pricing" not in str(items)


async def test_reverted_by_names_only_an_undo_still_in_effect(client, db_session, devops_on):
    # Catches: a change shown as undone after its undo was itself undone.
    headers, workspace_id, me = await _owner(client, "undo_chain")
    target, start = generate_ulid(), datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
    common = {"entity_id": me["entity_id"], "workspace_id": workspace_id, "target_kind": "goal",
              "target_id": target, "operation": "update"}
    chain: list[str] = []
    for revision in range(1, 4):
        chain.append(await _log(**common, revision=revision, created_at=start + timedelta(minutes=revision),
                                reverts_change_id=chain[-1] if chain else None))
    change, undo, redo = chain

    async def reverted_by():
        items = (await client.get(f"/api/v1/workspaces/{workspace_id}/changes", headers=headers,
                                  params={"target_id": target})).json()["items"]
        return {item["id"]: item["reverted_by"] for item in items}

    assert await reverted_by() == {change: None, undo: redo, redo: None}
    again = await _log(**common, revision=4, created_at=start + timedelta(minutes=4), reverts_change_id=redo)
    assert await reverted_by() == {change: undo, undo: None, redo: again, again: None}


async def test_a_page_link_survives_a_hand_built_url(client, db_session, devops_on):
    # Catches: a cursor holding "+" (a UTC offset) that a hand-built URL turns
    # into a space, rows sharing a time skipped or repeated, and a forged link
    # answered with anything but the plain message.
    headers, workspace_id, me = await _owner(client, "cursor_url")
    stamp = datetime(2026, 11, 20, 12, 0, 0, 123456, tzinfo=timezone.utc)
    ids = [await _log(entity_id=me["entity_id"], workspace_id=workspace_id, target_kind="goal",
                      target_id=generate_ulid(), revision=1, operation="create", created_at=stamp)
           for _ in range(5)]
    base = f"/api/v1/workspaces/{workspace_id}/changes?target_kind=goal&limit=2"
    seen, cursor = [], None
    for _ in range(5):
        page = await client.get(base + (f"&cursor={cursor}" if cursor else ""), headers=headers)
        assert page.status_code == 200, page.text
        seen += [item["id"] for item in page.json()["items"]]
        cursor = page.json()["next_cursor"]
        if not cursor:
            break
        assert "+" not in cursor and "=" not in cursor
    assert sorted(seen) == sorted(ids) and len(seen) == 5

    forged = base64.urlsafe_b64encode(b"yesterday,nothing").rstrip(b"=").decode()
    for bad in (forged, f"{stamp.isoformat()},{ids[0]}", "%%%"):
        refused = await client.get(base, headers=headers, params={"cursor": bad})
        assert (refused.status_code, refused.json()["detail"]) == (422, _BAD_CURSOR), bad


async def test_releases_of_a_package_this_workspace_cannot_upgrade_from_are_not_listed(
    client, db_session, devops_on,
):
    # Catches: another team's package (or a delivery no longer delivered) named in
    # the Workspace's settings listing that package's releases.
    import packages.core.database as dbmod
    from sqlalchemy.orm.attributes import flag_modified
    from packages.core.blueprints.team_packages import team_package_ref
    from packages.core.models.blueprint_registry import (
        BlueprintPackage, BlueprintVersion, WorkspaceBlueprintUpgrade,
    )
    from packages.core.models.workspace import Workspace

    headers, workspace_id, me = await _owner(client, "foreign_pkg")
    _other_headers, _other_ws, other = await _owner(client, "foreign_pkg_owner")
    ref = team_package_ref(other["entity_id"], "@acme/pricing")
    async with dbmod.async_session() as db:
        db.add(BlueprintPackage(ref=ref, name="@acme/pricing", kind="team", owner_entity_id=other["entity_id"]))
        await db.flush()
        db.add(BlueprintVersion(package_ref=ref, version="1.0.0", format="json", content_fingerprint="f" * 64,
                                payload={"name": "Pricing"}, changelog="Secret roadmap"))
        workspace = await db.get(Workspace, workspace_id)
        workspace.settings = {**(workspace.settings or {}), "_blueprint": {
            "blueprint_id": ref, "package": {"ref": ref, "version": "1.0.0"}}}
        flag_modified(workspace, "settings")
        upgrade = WorkspaceBlueprintUpgrade(workspace_id=workspace_id, entity_id=me["entity_id"], package_ref=ref,
                                            from_version="0.9.0", to_version="1.0.0", applied_by=me["id"])
        db.add(upgrade)
        await db.commit()

    listed = await client.get(f"/api/v1/workspaces/{workspace_id}/blueprint/releases", headers=headers)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert (body["package_ref"], body["versions"], body["tags"]) == (None, [], {})
    assert "Secret roadmap" not in listed.text
    # Its own upgrade history is still its own.
    assert [(row["upgrade_id"], row["to_version"]) for row in body["history"]] == [(upgrade.id, "1.0.0")]


def test_a_changed_knowledge_document_is_drift_in_plain_words():
    # Catches: a starter document edit filed under the wrong Blueprint section
    # or named with its internal kind.
    from packages.core.services.workspace_change_service import drift_items

    [item] = drift_items({"items": [{
        "key": "knowledge_document:guide/faq", "kind": "knowledge_document", "name": "FAQ",
        "action": "keep_yours", "current_content": {"body_md": "Ours"}, "new_content": {"body_md": "Theirs"},
    }]})
    assert item["section"] == "embedded"
    assert item["message"] == "This Knowledge document was changed after the release was installed."


def test_content_leaves_without_credentials_or_hidden_binding_settings():
    # Catches: a credential stored before the log cleaned rows reaching a reader,
    # a Flow binding's variables shown to someone who may not edit it, and a
    # row from before the change log listing no changed fields.
    from packages.core.change_log import HIDDEN
    from packages.core.services import workspace_change_service as svc

    stamp = datetime.now(timezone.utc)
    legacy = AutomationRevision(id=generate_ulid(), entity_id="e1", workspace_id="ws", target_kind="goal",
                                target_id=generate_ulid(), revision=2, created_at=stamp, changed_by_kind="system",
                                patch={"title": "Grow", "status": "active"})
    old = svc.change_to_dict(legacy, include_content=True, content_visible=True)
    assert (old["operation"], old["changed_fields"], old["before"], old["after"]) == (
        "update", ["status", "title"], None, None)
    skill = AutomationRevision(id=generate_ulid(), entity_id="e1", workspace_id="ws", target_kind="skill",
                               target_id=generate_ulid(), revision=3, operation="update", created_at=stamp,
                               before={"config": {"api_key": "sk-live-1"}}, after={"config": {"api_key": "sk-live-2"}},
                               changed_by_kind="user")
    item = svc.change_to_dict(skill, include_content=True, content_visible=True)
    assert item["before"] == {"config": {"api_key": HIDDEN}} and "sk-live" not in str(item)

    binding = AutomationRevision(id=generate_ulid(), entity_id="e1", workspace_id="ws",
                                 target_kind="workflow_binding", target_id=generate_ulid(), revision=2,
                                 operation="update", created_at=stamp, changed_by_kind="user",
                                 before={"variables": {"region": "north"}, "enabled": True},
                                 after={"variables": {"region": "south"}, "enabled": False})
    shown = svc.change_to_dict(binding, include_content=True, content_visible=True)
    assert shown["after"] == {"variables": {"region": "south"}, "enabled": False}
    held = svc.change_to_dict(binding, include_content=True, content_visible=True, binding_settings_visible=False)
    assert held["after"] == {"variables": HIDDEN, "enabled": False}
    assert held["changed_fields"] == ["enabled", "variables"]


# ── Undo ─────────────────────────────────────────────────────────────────────

_RULE = {"description": "Ask before posting", "rule_type": "approval_required",
         "action_patterns": ["social_post.publish"]}


async def _rules(client, headers, workspace_id):
    current = await client.get(f"/api/v1/workspaces/{workspace_id}/operation/current", headers=headers)
    assert current.status_code == 200, current.text
    return [rule.get("description") for rule in current.json()["state"].get("rules") or []]


async def _put_rules(client, headers, workspace_id, rules):
    response = await client.put(f"/api/v1/workspaces/{workspace_id}/rules", headers=headers, json={"rules": rules})
    assert response.status_code == 200, response.text


async def _latest_change(db, workspace_id, kind="workspace_operation"):
    await db.commit()  # a fresh snapshot: the API wrote these rows in its own sessions
    return (await db.execute(select(AutomationRevision).where(
        AutomationRevision.target_id == workspace_id, AutomationRevision.target_kind == kind,
    ).order_by(AutomationRevision.created_at.desc(), AutomationRevision.id.desc()).limit(1))).scalar_one()


async def _apply(client, headers, workspace_id, result):
    applied = await client.post(f"/api/v1/workspaces/{workspace_id}/operation/drafts/{result['draft_id']}/apply",
                                headers=headers, json={"user_confirmation": True,
                                                       "expected_review_fingerprint": result["review_fingerprint"]})
    assert applied.status_code == 200, applied.text


async def test_undoing_a_rules_change_is_a_reviewed_draft_and_can_itself_be_undone(client, db_session, devops_on):
    # Catches: an undo applied without review, an undo row not naming what it
    # undoes, a second undo of the same change, and an undo that cannot be undone.
    headers, workspace_id, _me = await _owner(client, "revert_rules")
    rules_before = await _rules(client, headers, workspace_id)
    await _put_rules(client, headers, workspace_id, [_RULE])
    change = await _latest_change(db_session, workspace_id)
    url = f"/api/v1/workspaces/{workspace_id}/changes/{change.id}/revert"

    staged = await client.post(url, headers=headers, json={})
    assert staged.status_code == 200, staged.text
    result = staged.json()
    assert result["kind"] == "draft" and result["revertible_keys"] == ["rules"]
    assert result["validation"]["valid"], result["validation"]
    assert await _rules(client, headers, workspace_id) == ["Ask before posting"]  # nothing applied yet
    repeated = await client.post(url, headers=headers, json={})  # the open draft, not a second one
    assert repeated.status_code == 200 and repeated.json()["draft_id"] == result["draft_id"], repeated.text
    # Another manager gets a draft of their own: "staged by" never names someone else.
    _other_id, other = await _member(_me["entity_id"], workspace_id, "revert_rules_manager", "owner")
    theirs = await client.post(url, headers=other, json={})
    assert theirs.status_code == 200 and theirs.json()["draft_id"] != result["draft_id"], theirs.text
    await _apply(client, headers, workspace_id, result)
    assert await _rules(client, headers, workspace_id) == rules_before
    undo = await _latest_change(db_session, workspace_id)
    assert undo.reverts_change_id == change.id and undo.draft_id == result["draft_id"]

    again = await client.post(url, headers=headers, json={})
    assert again.status_code == 409 and again.json()["detail"]["code"] == "no_changes", again.text
    redo = await client.post(f"/api/v1/workspaces/{workspace_id}/changes/{undo.id}/revert", headers=headers, json={})
    assert redo.status_code == 200, redo.text
    await _apply(client, headers, workspace_id, redo.json())
    assert await _rules(client, headers, workspace_id) == ["Ask before posting"]


async def test_an_undo_needing_a_lock_it_did_not_take_first_asks_to_try_again(
    client, db_session, devops_on, monkeypatch,
):
    # Catches: a plan that changed under the Workspace lock taking the
    # company-wide lifecycle lock late (the wrong order), instead of stopping.
    from packages.core.models.workspace import WorkspaceOperationDraft
    from packages.core.services import workspace_change_revert as reverts

    headers, workspace_id, _me = await _owner(client, "revert_lock_order")
    await _put_rules(client, headers, workspace_id, [_RULE])
    change = await _latest_change(db_session, workspace_id)
    planned = reverts.plan_revert
    calls = []

    async def plan_then_widen(*args, **kwargs):
        plan = await planned(*args, **kwargs)
        calls.append(plan)
        if len(calls) == 2:
            plan.patches = [*plan.patches, {"op": "operating_model.update",
                                            "payload": {"operating_model": {"services": []}}}]
        return plan

    monkeypatch.setattr(reverts, "plan_revert", plan_then_widen)
    response = await client.post(f"/api/v1/workspaces/{workspace_id}/changes/{change.id}/revert",
                                 headers=headers, json={})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "revert_conflict", response.text
    await db_session.commit()
    assert (await db_session.execute(select(WorkspaceOperationDraft.id).where(
        WorkspaceOperationDraft.workspace_id == workspace_id,
        WorkspaceOperationDraft.source_event_id == f"change_revert:{change.id}"))).first() is None


async def test_a_setting_changed_again_is_a_conflict_with_all_three_values(client, db_session, devops_on):
    # Catches: an undo silently overwriting a later edit of the same setting.
    headers, workspace_id, _me = await _owner(client, "revert_conflict")
    await _put_rules(client, headers, workspace_id, [_RULE])
    change = await _latest_change(db_session, workspace_id)
    await _put_rules(client, headers, workspace_id, [{**_RULE, "description": "Ask before every post"}])
    response = await client.post(f"/api/v1/workspaces/{workspace_id}/changes/{change.id}/revert",
                                 headers=headers, json={})
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "revert_conflict" and detail["conflicts"][0]["key"] == "rules"
    assert {"before", "after", "current"} <= set(detail["conflicts"][0])
    assert "changed again" in detail["message"]


async def test_machine_translations_after_apply_do_not_read_as_a_conflict(client, db_session, devops_on):
    # Catches: the translation job's output (written without a change row)
    # making every App page change look edited again.
    from packages.core.models.workspace import Workspace

    headers, workspace_id, _me = await _owner(client, "revert_i18n")
    staged = await client.post(f"/api/v1/workspaces/{workspace_id}/operation/drafts", headers=headers, json={
        "patches": [{"op": "app_view.update", "payload": {"title": "Front desk"}}]})
    assert staged.status_code == 200, staged.text
    applied = await client.post(f"/api/v1/workspaces/{workspace_id}/operation/drafts/{staged.json()['id']}/apply",
                                headers=headers, json={"user_confirmation": True})
    assert applied.status_code == 200, applied.text
    change = await _latest_change(db_session, workspace_id)
    workspace = await db_session.get(Workspace, workspace_id, populate_existing=True)
    model = dict(workspace.operating_model)
    model["app_view"] = {**model["app_view"], "i18n": {"zh": {"_auto": True, "title": "前台"}}}
    workspace.operating_model = model  # what the translation job writes, without a revision
    await db_session.commit()
    result = await client.post(f"/api/v1/workspaces/{workspace_id}/changes/{change.id}/revert",
                               headers=headers, json={})
    assert result.status_code == 200 and result.json()["kind"] == "draft", result.text
    assert result.json()["revertible_keys"] == ["operating_model"] and result.json()["validation"]["valid"]


@pytest.mark.parametrize(("kind", "operation", "before", "after", "code", "source"), [
    ("governance_policy", "update", {"max_risk_level": "high"}, {"max_risk_level": "medium"}, "non_revertible", "ui"),
    ("workflow_definition", "delete", {"name": "Gone"}, None, "delete_not_revertible", "ui"),
    ("workspace_operation", "update",
     {"automations": [{"automation_key": "a", "source": "canonical_row", "enabled": True}]},
     {"automations": [{"automation_key": "a", "source": "canonical_row", "enabled": False}]}, "non_revertible", "ui"),
    ("workspace_operation", "update", {"channel_config": {"slack": {"bot_token": {"_hidden": "credential"}}}},
     {"channel_config": {}}, "non_revertible", "ui"),
    ("workspace_operation", "update", {"rules": []}, {"rules": [_RULE]}, "use_blueprint_undo", "blueprint_upgrade"),
    ("workflow_definition", "update", {"name": "A"}, {"name": "B"}, "use_blueprint_undo", "blueprint_upgrade"),
    ("goal", "create", None, {"title": "Grow"}, "part_of_install", "install"),
    ("goal", "update", None, {"title": "Grow"}, "history_too_old", "ui"),
], ids=["approval-boundary", "delete", "derived-automation", "hidden-credential", "blueprint-update",
        "blueprint-updated-flow", "installed", "no-before"])
async def test_changes_that_cannot_be_undone_say_so_plainly(
    client, db_session, devops_on, kind, operation, before, after, code, source,
):
    # Catches: an undo reaching approval settings, recreating something
    # deleted, rewriting rows that follow schedules, writing a credential
    # marker back, undoing one part of a Blueprint update or installation on
    # its own, or guessing an edit whose earlier value was never kept.
    from packages.core.models.workspace import Workspace

    headers, workspace_id, me = await _owner(client, f"revert_refuse_{kind[:6]}_{code[:8]}")
    if kind == "workspace_operation":
        workspace = await db_session.get(Workspace, workspace_id)
        model = dict(workspace.operating_model or {})
        model.update(after)
        workspace.operating_model = model
    row = AutomationRevision(
        id=generate_ulid(), entity_id=me["entity_id"], workspace_id=workspace_id, target_kind=kind,
        target_id=workspace_id if kind != "workflow_definition" else generate_ulid(),
        revision=900, operation=operation, before=before, after=after, source=source, changed_by_kind="user",
    )
    db_session.add(row)
    await db_session.commit()
    response = await client.post(f"/api/v1/workspaces/{workspace_id}/changes/{row.id}/revert",
                                 headers=headers, json={})
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == code
    # R15: the message is plain words, never the code, an internal key or a value.
    for word in (code, kind, "channel_config", "automations", "_hidden", "credential\""):
        assert word not in detail["message"], word


async def test_an_older_blueprint_update_is_undone_by_moving_to_its_release(client, db_session, devops_on):
    # Catches: an update that is no longer the latest one sent to the
    # one-step Blueprint undo (which would undo a different update).
    headers, workspace_id, me = await _owner(client, "revert_release")
    row = await _log(entity_id=me["entity_id"], workspace_id=workspace_id, target_kind="blueprint_release",
                     target_id=workspace_id, revision=2, operation="update",
                     before={"version": "1.0.0"}, after={"version": "1.1.0"}, context={"upgrade_id": "up-old"})
    response = await client.post(f"/api/v1/workspaces/{workspace_id}/changes/{row}/revert", headers=headers, json={})
    assert response.status_code == 200, response.text
    assert response.json()["kind"] == "use_upgrade" and response.json()["target_version"] == "1.0.0"


async def _change_of(db, target_id, operation):
    await db.commit()
    return (await db.execute(select(AutomationRevision).where(
        AutomationRevision.target_id == target_id, AutomationRevision.operation == operation,
    ).order_by(AutomationRevision.created_at.desc(), AutomationRevision.id.desc()).limit(1))).scalar_one()


async def test_a_flow_edit_is_undone_through_its_own_route_with_a_fingerprint(client, db_session, devops_on):
    # Catches: a direct undo writing without a confirmed preview, a stale
    # preview confirmed, and an undo row that does not name what it undoes
    # or records the wrong caller.
    headers, workspace_id, _me = await _owner(client, "revert_flow")
    flow = await _flow(client, headers, workspace_id)
    edited = await client.put(f"/api/v1/workflows/{flow['id']}", headers=headers, json={"name": "Intake v2"})
    assert edited.status_code == 200, edited.text
    change_id = (await _change_of(db_session, flow["id"], "update")).id
    url = f"/api/v1/workspaces/{workspace_id}/changes/{change_id}/revert"

    preview = (await client.post(url, headers=headers, json={"dry_run": True})).json()
    assert preview["kind"] == "direct" and preview["preview"] == [
        {"field": "name", "before": "Intake", "current": "Intake v2"}], preview
    unconfirmed = (await client.post(url, headers=headers, json={"dry_run": False})).json()
    assert "applied" not in unconfirmed
    stale = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": "r1.v1"})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "revert_conflict"
    assert (await client.get(f"/api/v1/workflows/{flow['id']}", headers=headers)).json()["name"] == "Intake v2"
    done = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": preview["fingerprint"]})
    assert done.status_code == 200, done.text
    assert (await client.get(f"/api/v1/workflows/{flow['id']}", headers=headers)).json()["name"] == "Intake"
    await db_session.commit()
    undo = await db_session.get(AutomationRevision, done.json()["change_id"])
    assert (undo.reverts_change_id, undo.source, undo.before, undo.after) == (
        change_id, "ui", {"name": "Intake v2"}, {"name": "Intake"})
    again = await client.post(url, headers=headers, json={})
    assert again.status_code == 409 and again.json()["detail"]["code"] == "no_changes", again.text


async def test_undo_keeps_the_route_checks_it_goes_through(client, db_session, devops_on):
    # Catches: an undo writing a schedule its own route refuses to change
    # (an Agent Initiative's driver stays behind the initiative's API), and a
    # route's refusal passed on as its raw body (a validation list) or status.
    from packages.core.models.scheduler import ScheduledJob

    headers, workspace_id, me = await _owner(client, "revert_route_checks")
    job = ScheduledJob(id=generate_ulid(), job_id=f"init:{generate_ulid()}", entity_id=me["entity_id"],
                       workspace_id=workspace_id, name="Driver", schedule_kind="cron", cron_expr="0 9 * * *",
                       execution_type="agent_initiative")
    plain = ScheduledJob(id=generate_ulid(), job_id=f"tz:{generate_ulid()}", entity_id=me["entity_id"],
                         workspace_id=workspace_id, name="Digest", schedule_kind="cron", cron_expr="0 9 * * *",
                         timezone="UTC", execution_type="agent", payload_message="hi")
    db_session.add_all([job, plain])
    await db_session.flush()
    rows = [AutomationRevision(id=generate_ulid(), entity_id=me["entity_id"], workspace_id=workspace_id,
                               target_kind="scheduled_job", target_id=target.id, revision=target.revision,
                               operation="update", before=before, after=after, source="ui", changed_by_kind="user")
            for target, before, after in ((job, {"cron_expr": "0 8 * * *"}, {"cron_expr": "0 9 * * *"}),
                                          (plain, {"timezone": 123}, {"timezone": "UTC"}))]
    db_session.add_all(rows)
    await db_session.commit()
    results = []
    for row in rows:
        url = f"/api/v1/workspaces/{workspace_id}/changes/{row.id}/revert"
        preview = (await client.post(url, headers=headers, json={})).json()
        assert preview["kind"] == "direct", preview
        results.append(await client.post(url, headers=headers,
                                         json={"dry_run": False, "fingerprint": preview["fingerprint"]}))
    hidden, invalid = results
    assert hidden.status_code == 409 and hidden.json()["detail"] == {
        "code": "target_gone", "message": "This item is no longer there."}, hidden.text
    assert invalid.status_code == 422 and invalid.json()["detail"]["code"] == "revert_refused", invalid.text
    assert invalid.json()["detail"]["message"] == "Input should be a valid string"
    await db_session.refresh(job)
    assert job.cron_expr == "0 9 * * *"


def test_a_signed_out_inner_call_asks_to_sign_in_again():
    # Catches: an expired sign-in during an undo passed on as the route's raw 401 body.
    from apps.api.routers.workspace_changes import _inner_refusal

    assert _inner_refusal(401, {"code": "token_expired", "message": "jwt expired"}) == (
        401, "signed_out", "Your sign-in ended while undoing; sign in again.")
    assert _inner_refusal(422, [{"loc": ["body", "a"], "msg": "Field required", "type": "missing"},
                                {"loc": ["body", "b"], "msg": "Input should be a number"}])[2] == (
        "Field required. Input should be a number")


async def test_undoing_a_created_binding_deletes_it_unless_it_is_in_use(client, db_session, devops_on):
    # Catches: undoing an addition leaving the item in place, or deleting it
    # outside its own route.
    from packages.core.models.workflow import WorkflowBinding

    headers, workspace_id, _me = await _owner(client, "revert_create")
    flow = await _flow(client, headers, workspace_id)
    bound = await client.post("/api/v1/workflows/bindings", headers=headers, json={
        "workflow_id": flow["id"], "workspace_id": workspace_id, "trigger_type": "manual"})
    assert bound.status_code in (200, 201), bound.text
    created = await _change_of(db_session, bound.json()["id"], "create")
    url = f"/api/v1/workspaces/{workspace_id}/changes/{created.id}/revert"
    preview = (await client.post(url, headers=headers, json={})).json()
    assert preview["preview"] == [{"field": "exists", "before": False, "current": True}], preview
    done = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": preview["fingerprint"]})
    assert done.status_code == 200, done.text
    await db_session.commit()
    assert await db_session.get(WorkflowBinding, bound.json()["id"]) is None
    gone = await client.post(url, headers=headers, json={})
    assert gone.status_code == 409 and gone.json()["detail"]["code"] == "target_gone", gone.text


async def test_an_agent_skill_binding_is_undone_by_unbinding_it(client, db_session, devops_on):
    # Catches: the Agent's access pseudo-fields (no column of their own)
    # written as fields instead of going through the unbind route.
    from packages.core.models.skill import AgentSkillBinding

    headers, workspace_id, _me = await _owner(client, "revert_access")
    agent = await client.post("/api/v1/agents", headers=headers, json={"name": "Desk", "workspace_id": workspace_id})
    assert agent.status_code == 201, agent.text
    skill = await client.post("/api/v1/skills", headers=headers, json={
        "name": "Greeting", "system_prompt": "Say hello.", "workspace_id": workspace_id})
    assert skill.status_code == 201, skill.text
    agent_id, skill_id = agent.json()["id"], skill.json()["id"]
    bound = await client.post(f"/api/v1/skills/agents/{agent_id}/bindings/{skill_id}", headers=headers)
    assert bound.status_code == 201, bound.text
    change = await _change_of(db_session, agent_id, "update")
    assert change.after == {"skills": {"bound": [skill_id]}}
    url = f"/api/v1/workspaces/{workspace_id}/changes/{change.id}/revert"
    preview = (await client.post(url, headers=headers, json={})).json()
    assert [item["field"] for item in preview["preview"]] == ["skills"], preview
    done = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": preview["fingerprint"]})
    assert done.status_code == 200, done.text
    await db_session.commit()
    still = (await db_session.execute(select(AgentSkillBinding).where(
        AgentSkillBinding.agent_id == agent_id, AgentSkillBinding.skill_id == skill_id,
        AgentSkillBinding.status == "active"))).scalar_one_or_none()
    assert still is None
    assert (await db_session.get(AutomationRevision, done.json()["change_id"])).reverts_change_id == change.id


async def test_an_item_the_reader_cannot_open_and_saved_credentials_are_not_undone(client, db_session, devops_on):
    # Catches: managing the Workspace standing in for VIEW on a private Skill
    # (its values would show in the preview), and a credential pseudo-field
    # or a hidden credential written back.
    import packages.core.database as dbmod
    from packages.core.models.skill import Skill

    headers, workspace_id, me = await _owner(client, "revert_private")
    _member_id, member = await _member(me["entity_id"], workspace_id, "revert_ws_owner", "owner")
    skill_id = generate_ulid()
    async with dbmod.async_session() as db:
        db.add(Skill(id=skill_id, entity_id=me["entity_id"], owner_user_id=me["id"], workspace_id=workspace_id,
                     visibility="private", name="Pricing", system_prompt="TOPSECRET-B",
                     config={"api_key": "sk-live-2"}))
        await db.commit()
    common = {"entity_id": me["entity_id"], "workspace_id": workspace_id, "target_kind": "skill",
              "target_id": skill_id, "operation": "update"}
    prompt = await _log(**common, revision=1, before={"system_prompt": "TOPSECRET-A"},
                        after={"system_prompt": "TOPSECRET-B"})
    secret = await _log(**common, revision=2, before={"credentials": None}, after={"credentials": "updated"})
    marker = await _log(**common, revision=3, before={"config": {"api_key": {"_hidden": "credential"}}},
                        after={"config": {"api_key": {"_hidden": "credential"}}})
    base = f"/api/v1/workspaces/{workspace_id}/changes"

    denied = await client.post(f"{base}/{prompt}/revert", headers=member, json={})
    assert denied.status_code == 403 and "TOPSECRET" not in denied.text, denied.text
    assert denied.json()["detail"]["code"] == "not_allowed"
    for change_id in (secret, marker):
        refused = await client.post(f"{base}/{change_id}/revert", headers=headers, json={})
        assert refused.status_code == 422 and refused.json()["detail"]["code"] == "non_revertible", refused.text
        assert "sk-live" not in refused.text and "credentials" not in refused.json()["detail"]["message"]
    preview = await client.post(f"{base}/{prompt}/revert", headers=headers, json={})
    assert preview.status_code == 200 and preview.json()["preview"] == [
        {"field": "system_prompt", "before": "TOPSECRET-A", "current": "TOPSECRET-B"}], preview.text


async def test_an_addition_changed_or_used_since_is_not_removed(client, db_session, devops_on):
    # Catches: undoing an addition deleting the item with everything done to it
    # since (an access binding is a logged change of the Agent, not a field),
    # and removing a Skill other Agents still use.
    from packages.core.models.skill import Skill
    from packages.core.models.workspace import Agent

    headers, workspace_id, _me = await _owner(client, "revert_added")
    agent = await client.post("/api/v1/agents", headers=headers, json={"name": "Desk", "workspace_id": workspace_id})
    skill = await client.post("/api/v1/skills", headers=headers, json={
        "name": "Greeting", "system_prompt": "Say hello.", "workspace_id": workspace_id})
    assert agent.status_code == 201 and skill.status_code == 201, (agent.text, skill.text)
    agent_id, skill_id = agent.json()["id"], skill.json()["id"]
    bound = await client.post(f"/api/v1/skills/agents/{agent_id}/bindings/{skill_id}", headers=headers)
    assert bound.status_code == 201, bound.text
    base = f"/api/v1/workspaces/{workspace_id}/changes"

    added = await _change_of(db_session, agent_id, "create")
    refused = await client.post(f"{base}/{added.id}/revert", headers=headers, json={})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "revert_conflict", refused.text
    in_use = await client.post(f"{base}/{(await _change_of(db_session, skill_id, 'create')).id}/revert",
                               headers=headers, json={})
    assert in_use.status_code == 409 and in_use.json()["detail"]["code"] == "TARGET_IN_USE", in_use.text
    assert "agent" in in_use.json()["detail"]["message"].lower()
    await db_session.commit()
    assert (await db_session.get(Agent, agent_id, populate_existing=True)).deleted_at is None
    assert (await db_session.get(Skill, skill_id, populate_existing=True)) is not None


async def _paused_job_change(db_session, me, workspace_id):
    """A schedule whose undo is half refused: the edit goes through, switching it on
    waits until the Workspace runs again."""
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.workspace import Workspace

    job = ScheduledJob(id=generate_ulid(), job_id=f"digest:{generate_ulid()}", entity_id=me["entity_id"],
                       workspace_id=workspace_id, name="Digest", schedule_kind="cron", cron_expr="0 9 * * *",
                       execution_type="agent", enabled=False, payload_message="hi")
    db_session.add(job)
    await db_session.flush()
    row = AutomationRevision(id=generate_ulid(), entity_id=me["entity_id"], workspace_id=workspace_id,
                             target_kind="scheduled_job", target_id=job.id, revision=job.revision,
                             operation="update", before={"cron_expr": "0 8 * * *", "enabled": True},
                             after={"cron_expr": "0 9 * * *", "enabled": False}, source="ui",
                             changed_by_kind="user")
    db_session.add(row)
    (await db_session.get(Workspace, workspace_id)).status = "paused"
    await db_session.commit()
    return job, row


async def test_an_undo_stopped_half_way_says_what_was_undone_and_finishes_on_retry(client, db_session, devops_on):
    # Catches: a part already put back read as "changed again" so the undo can
    # never be finished, and a half-done undo reported without saying what was done.
    from packages.core.models.workspace import Workspace

    headers, workspace_id, me = await _owner(client, "revert_partial")
    job, row = await _paused_job_change(db_session, me, workspace_id)
    url = f"/api/v1/workspaces/{workspace_id}/changes/{row.id}/revert"
    preview = (await client.post(url, headers=headers, json={})).json()
    stopped = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": preview["fingerprint"]})
    assert stopped.status_code == 409, stopped.text
    detail = stopped.json()["detail"]
    assert detail["code"] == "revert_refused" and detail["undone"] == [{"key": "cron_expr", "label": "schedule"}]
    assert "schedule" in detail["message"] and "cron_expr" not in detail["message"]
    await db_session.refresh(job)
    assert (job.cron_expr, job.enabled) == ("0 8 * * *", False)

    (await db_session.get(Workspace, workspace_id, populate_existing=True)).status = "active"
    await db_session.commit()
    retry = (await client.post(url, headers=headers, json={})).json()
    assert retry["preview"] == [{"field": "enabled", "before": True, "current": False}], retry
    done = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": retry["fingerprint"]})
    assert done.status_code == 200, done.text
    await db_session.refresh(job)
    assert (job.cron_expr, job.enabled) == ("0 8 * * *", True)
    again = await client.post(url, headers=headers, json={})
    assert again.status_code == 409 and again.json()["detail"]["code"] == "no_changes", again.text


async def test_a_fingerprint_confirms_only_the_change_it_was_shown_for(client, db_session, devops_on):
    # Catches: the dry run of one change confirming the undo of another change
    # of the same item (both read the item's same revision).
    headers, workspace_id, _me = await _owner(client, "revert_bound")
    flow = await _flow(client, headers, workspace_id)
    renamed = await client.put(f"/api/v1/workflows/{flow['id']}", headers=headers, json={"name": "Intake v2"})
    assert renamed.status_code == 200, renamed.text
    first = (await _change_of(db_session, flow["id"], "update")).id
    edited = await client.put(f"/api/v1/workflows/{flow['id']}", headers=headers,
                              json={"variables": {"region": "north"}})
    assert edited.status_code == 200, edited.text
    second = (await _change_of(db_session, flow["id"], "update")).id
    base = f"/api/v1/workspaces/{workspace_id}/changes"
    shown = (await client.post(f"{base}/{first}/revert", headers=headers, json={})).json()["fingerprint"]
    crossed = await client.post(f"{base}/{second}/revert", headers=headers,
                                json={"dry_run": False, "fingerprint": shown})
    assert crossed.status_code == 409 and crossed.json()["detail"]["code"] == "revert_conflict", crossed.text
    assert (await client.get(f"/api/v1/workflows/{flow['id']}", headers=headers)).json()["variables"]


async def test_only_fields_the_route_can_set_are_offered(client, db_session, devops_on):
    # Catches: an undo reported as done for a field its route ignores when empty
    # (a goal's target), a schedule's name left out though its route takes it,
    # an app's every-action access sent to a route that refuses it, and one
    # reason listed once per hidden part.
    from packages.core.models.goal import Goal
    from packages.core.models.scheduler import ScheduledJob

    headers, workspace_id, me = await _owner(client, "revert_fields")
    goal = Goal(id=generate_ulid(), entity_id=me["entity_id"], workspace_id=workspace_id, title="Leads",
                metric_key="leads", target_value=15, deadline=datetime(2026, 12, 31).date(), status="active")
    job = ScheduledJob(id=generate_ulid(), job_id=f"named:{generate_ulid()}", entity_id=me["entity_id"],
                       workspace_id=workspace_id, name="Digest", schedule_kind="cron", cron_expr="0 9 * * *",
                       execution_type="agent", payload_message="hi")
    agent = await client.post("/api/v1/agents", headers=headers, json={"name": "Desk", "workspace_id": workspace_id})
    assert agent.status_code == 201, agent.text
    db_session.add_all([goal, job])
    await db_session.commit()
    common = {"entity_id": me["entity_id"], "workspace_id": workspace_id, "operation": "update"}
    goal_change = await _log(**common, target_kind="goal", target_id=goal.id, revision=goal.revision,
                             before={"target_value": None, "deadline": None},
                             after={"target_value": "15", "deadline": "2026-12-31"})
    job_change = await _log(**common, target_kind="scheduled_job", target_id=job.id, revision=job.revision,
                            before={"name": "Morning digest"}, after={"name": "Digest"})
    every_action = await _log(**common, target_kind="agent", target_id=agent.json()["id"], revision=2,
                              before={"mcp_actions": {"unbound": ["mcp-action:crm/%2A"]}},
                              after={"mcp_actions": {"bound": ["mcp-action:crm/%2A"]}})
    hidden = {"_hidden": "credential"}
    two_hidden = await _log(**common, target_kind="workspace_operation", target_id=workspace_id, revision=900,
                            before={"operating_model": {"slack": hidden, "mail": hidden}},
                            after={"operating_model": {"slack": hidden, "mail": hidden}})
    base = f"/api/v1/workspaces/{workspace_id}/changes"

    goal_undo = (await client.post(f"{base}/{goal_change}/revert", headers=headers, json={})).json()
    assert [item["field"] for item in goal_undo["preview"]] == ["deadline"], goal_undo
    assert [item["key"] for item in goal_undo["non_revertible"]] == ["target_value"]
    done = await client.post(f"{base}/{goal_change}/revert", headers=headers,
                             json={"dry_run": False, "fingerprint": goal_undo["fingerprint"]})
    assert done.status_code == 200, done.text
    await db_session.refresh(goal)
    assert (goal.deadline, int(goal.target_value)) == (None, 15)

    job_undo = (await client.post(f"{base}/{job_change}/revert", headers=headers, json={})).json()
    confirmed = await client.post(f"{base}/{job_change}/revert", headers=headers,
                                  json={"dry_run": False, "fingerprint": job_undo["fingerprint"]})
    assert confirmed.status_code == 200, confirmed.text
    await db_session.refresh(job)
    assert job.name == "Morning digest"

    refused = await client.post(f"{base}/{every_action}/revert", headers=headers, json={})
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "non_revertible", refused.text
    assert "%2A" not in refused.json()["detail"]["message"]
    once = await client.post(f"{base}/{two_hidden}/revert", headers=headers, json={})
    assert once.status_code == 422 and len(once.json()["detail"]["non_revertible"]) == 1, once.text


async def _mcp_call(client, token, name, arguments):
    """One tools/call through the hosted MCP endpoint: (is_error, parsed result)."""
    import json

    response = await client.post("/api/v1/mcp", headers={"Authorization": f"Bearer {token}"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    text = result["content"][0]["text"]
    try:
        return result["isError"], json.loads(text)
    except ValueError:
        return result["isError"], text


async def test_an_undo_from_a_coding_agent_is_recorded_as_mcp_and_keeps_route_checks(client, db_session, devops_on):
    # Catches: the in-process calls an MCP undo makes re-signed as the plain
    # user (recorded as "ui"), or skipping the checks of the routes they call.
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.services import auth_service
    from packages.core.services.oauth_provider_service import MCP_TOKEN_AUDIENCE

    headers, workspace_id, me = await _owner(client, "revert_mcp")
    claims = auth_service.decode_token(headers["Authorization"].removeprefix("Bearer "))
    token = auth_service.create_access_token(claims["sub"], claims["entity_id"], claims["role"],
                                             token_version=claims.get("token_version", 0),
                                             audience=MCP_TOKEN_AUDIENCE)
    flow = await _flow(client, headers, workspace_id)
    edited = await client.put(f"/api/v1/workflows/{flow['id']}", headers=headers, json={"name": "Intake v2"})
    assert edited.status_code == 200, edited.text
    change_id = (await _change_of(db_session, flow["id"], "update")).id
    args = {"workspace_id": workspace_id, "change_id": change_id}

    failed, preview = await _mcp_call(client, token, "revert_workspace_change", args)
    assert not failed and preview["kind"] == "direct", preview
    failed, done = await _mcp_call(client, token, "revert_workspace_change",
                                   {**args, "dry_run": False, "fingerprint": preview["fingerprint"]})
    assert not failed and done["applied"] is True, done
    await db_session.commit()
    undo = await db_session.get(AutomationRevision, done["change_id"])
    assert (undo.source, undo.reverts_change_id, undo.after) == ("mcp", change_id, {"name": "Intake"})

    driver = ScheduledJob(id=generate_ulid(), job_id=f"init:{generate_ulid()}", entity_id=me["entity_id"],
                          workspace_id=workspace_id, name="Driver", schedule_kind="cron", cron_expr="0 9 * * *",
                          execution_type="agent_initiative")
    db_session.add(driver)
    await db_session.commit()
    driven = await _log(entity_id=me["entity_id"], workspace_id=workspace_id, target_kind="scheduled_job",
                        target_id=driver.id, revision=driver.revision, operation="update",
                        before={"cron_expr": "0 8 * * *"}, after={"cron_expr": "0 9 * * *"})
    args = {"workspace_id": workspace_id, "change_id": driven}
    _failed, preview = await _mcp_call(client, token, "revert_workspace_change", args)
    failed, refused = await _mcp_call(client, token, "revert_workspace_change",
                                      {**args, "dry_run": False, "fingerprint": preview["fingerprint"]})
    assert failed and refused["status"] == 409 and "no longer there" in str(refused), refused
    await db_session.refresh(driver)
    assert driver.cron_expr == "0 9 * * *"


async def test_a_collaborator_undo_stops_where_their_access_does(client, db_session, devops_on):
    # Catches: an undo by an external provider pinned to the customer's
    # Workspace writing through a route their scoped session may not use.
    from test_workspace_collaboration import accepted, minted

    provider, _p, customer, _r, _cid, source, target, delivery, _token = await accepted(client, db_session)
    inside = await minted(client, provider, source, delivery["id"])
    flow = await _flow(client, customer, target, name="Customer intake")
    edited = await client.put(f"/api/v1/workflows/{flow['id']}", headers=customer, json={"name": "Intake v2"})
    assert edited.status_code == 200, edited.text
    url = f"/api/v1/workspaces/{target}/changes/{(await _change_of(db_session, flow['id'], 'update')).id}/revert"

    preview = await client.post(url, headers=inside, json={})
    assert preview.status_code == 200, preview.text
    refused = await client.post(url, headers=inside,
                                json={"dry_run": False, "fingerprint": preview.json()["fingerprint"]})
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "revert_refused", refused.text
    assert (await client.get(f"/api/v1/workflows/{flow['id']}", headers=customer)).json()["name"] == "Intake v2"


async def test_undoing_a_settings_change_keeps_saved_secrets(client, db_session, devops_on):
    # Catches: an undo of a Skill's settings dropping its saved credentials (and
    # their "configured" flag), or of a webhook Flow's settings changing its URL.
    from packages.core.models.skill import Skill
    from packages.core.models.workflow import WorkflowBinding

    headers, workspace_id, _me = await _owner(client, "revert_secrets")
    skill = await client.post("/api/v1/skills", headers=headers, json={
        "name": "Mailer", "system_prompt": "Send mail.", "workspace_id": workspace_id, "config": {"tone": "warm"}})
    assert skill.status_code == 201, skill.text
    skill_id = skill.json()["id"]
    edited = await client.put(f"/api/v1/skills/{skill_id}", headers=headers, json={"config": {"tone": "brisk"}})
    assert edited.status_code == 200, edited.text
    skill_change = (await _change_of(db_session, skill_id, "update")).id
    stored = await db_session.get(Skill, skill_id, populate_existing=True)
    # What saving credentials leaves on the row (the values live in skill storage).
    stored.config = {**stored.config, "env_var_values": {"SMTP_PASSWORD": "pw-1"}, "credentials_configured": True}
    await db_session.commit()

    flow = await _flow(client, headers, workspace_id)
    bound = await client.post("/api/v1/workflows/bindings", headers=headers, json={
        "workflow_id": flow["id"], "workspace_id": workspace_id, "trigger_type": "webhook",
        "trigger_config": {"label": "orders"}})
    assert bound.status_code in (200, 201), bound.text
    binding_id = bound.json()["id"]
    token = (await db_session.get(WorkflowBinding, binding_id, populate_existing=True)).trigger_config["webhook_token"]
    moved = await client.put(f"/api/v1/workflows/bindings/{binding_id}", headers=headers,
                             json={"trigger_config": {"label": "refunds"}})
    assert moved.status_code == 200, moved.text
    binding_change = (await _change_of(db_session, binding_id, "update")).id

    for change_id in (skill_change, binding_change):
        url = f"/api/v1/workspaces/{workspace_id}/changes/{change_id}/revert"
        preview = (await client.post(url, headers=headers, json={})).json()
        assert preview["kind"] == "direct", preview
        done = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": preview["fingerprint"]})
        assert done.status_code == 200, done.text
    await db_session.commit()
    config = (await db_session.get(Skill, skill_id, populate_existing=True)).config
    assert (config["tone"], config["env_var_values"], config["credentials_configured"]) == (
        "warm", {"SMTP_PASSWORD": "pw-1"}, True)
    trigger = (await db_session.get(WorkflowBinding, binding_id, populate_existing=True)).trigger_config
    assert (trigger["label"], trigger["webhook_token"]) == ("orders", token)


async def test_the_latest_blueprint_update_is_undone_through_the_blueprint_undo(client, db_session, devops_on):
    # Catches: the direct undo of the latest Blueprint update not reaching the
    # Blueprint undo, or its fingerprint confirming once another update is latest.
    import json

    from test_client_workspace_delivery import register
    from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition

    headers, _user = await register(client, db_session, "revert_release_owner")
    source = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Intake"})).json()["id"]
    flow = await _flow(client, headers, source)
    bound = await client.post("/api/v1/workflows/bindings", headers=headers, json={
        "workflow_id": flow["id"], "workspace_id": source, "trigger_type": "manual"})
    assert bound.status_code in (200, 201), bound.text

    async def export():
        exported = await client.post(f"/api/v1/workspaces/{source}/export-blueprint-payload", headers=headers, json={})
        assert exported.status_code == 200, exported.text
        return exported.json()

    installed = await client.post("/api/v1/blueprints/install-payload", headers=headers,
                                  json={"payload": await export(), "mode": "simulate"})
    assert installed.status_code == 201, installed.text
    target = installed.json()["workspace_id"]
    steps = [*_STEPS[:1], {**_STEPS[1], "name": "Done v2"}]
    assert (await client.put(f"/api/v1/workflows/{flow['id']}", headers=headers,
                             json={"steps": steps})).status_code == 200
    published = await client.post(f"/api/v1/workspaces/{target}/blueprint/releases", headers=headers, files={
        "file": ("blueprint.json", json.dumps(await export()).encode(), "application/json")})
    assert published.status_code == 200 and published.json()["published"] is True, published.text
    plan = (await client.get(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=headers)).json()
    applied = await client.post(f"/api/v1/workspaces/{target}/blueprint/upgrade/v3", headers=headers, json={
        "expected_blueprint_fingerprint": plan["blueprint_fingerprint"],
        "expected_plan_fingerprint": plan["plan_fingerprint"],
        "configuration_resolutions": [{"key": item["key"], "resolution": "use_blueprint"}
                                      for item in plan["items"] if item["action"] != "unchanged"]})
    assert applied.status_code == 200, applied.text

    async def last_step():
        await db_session.commit()
        return (await db_session.execute(select(WorkflowDefinition).join(
            WorkflowBinding, WorkflowBinding.workflow_id == WorkflowDefinition.id,
        ).where(WorkflowBinding.workspace_id == target))).scalar_one().steps[-1]["name"]

    assert await last_step() == "Done v2"
    update = await _latest_change(db_session, target, kind="blueprint_release")
    url = f"/api/v1/workspaces/{target}/changes/{update.id}/revert"
    preview = (await client.post(url, headers=headers, json={})).json()
    assert preview["kind"] == "direct" and preview["preview"][0]["field"] == "version", preview
    done = await client.post(url, headers=headers, json={"dry_run": False, "fingerprint": preview["fingerprint"]})
    assert done.status_code == 200, done.text
    assert await last_step() == "Done"


@pytest.mark.parametrize("config", ["practical/practical-meeting-notes-v1.json",
                                    "creative/creative-podcast-v1.json"])
async def test_drift_trusts_the_release_fence_only_while_nothing_has_moved(db_session, config):
    # Catches: a fast answer after an edit, after a writer that moves only the
    # Workspace's settings revision, after a setting written without moving any
    # revision, or after an update that left the fence behind (legacy upgrade,
    # missing fence, a fence from before it covered the Workspace's settings);
    # and a Workspace's own clocks (heartbeat, briefing) reading as drift.
    import json
    from pathlib import Path

    from apps.api.routers.workspaces import _set_workspace_knowledge_policy
    from packages.core.blueprints.installer import InstallMode, install_blueprint
    from packages.core.blueprints.reconfigure import invalidate_after_legacy_upgrade
    from packages.core.blueprints.release_fence import FENCE_KEY, write_release_fence
    from packages.core.change_origin import request_origin_scope
    from packages.core.governance.approval_policy_service import account_defaults
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.user import Entity
    from packages.core.models.workflow import WorkflowBinding
    from packages.core.models.workspace import Workspace
    from packages.core.services import workflow_service, workspace_change_service as svc

    entity = Entity(id=generate_ulid(), name="drift", plan_id="plan_enterprise",
                    settings={"approval_defaults": account_defaults()})
    db_session.add(entity)
    await db_session.flush()
    payload = json.loads((Path(__file__).resolve().parents[1] / "packages/core/blueprints/configs" / config).read_text())
    with request_origin_scope():
        installed = await install_blueprint(db_session, entity_id=entity.id, payload=payload,
                                            mode=InstallMode.SIMULATE, blueprint_version="1.0.0",
                                            blueprint_id=f"builtin:{payload['manifest']['slug']}")
    workspace = await db_session.get(Workspace, installed.workspace_id)
    planned = []

    async def plan_installed():
        planned.append(True)
        return {"items": [
            {"key": "workflow:x", "kind": "workflow", "name": "X", "action": "customized",
             "current_content": {"name": "X2"}, "new_content": {"name": "X"}},
            # Only a machine translation differs: not drift.
            {"key": "skill:y", "kind": "skill", "name": "Y", "action": "unchanged",
             "current_content": {"name": "Y", "i18n": {"zh": {"name": "Y", "_auto": "t"}}},
             "new_content": {"name": "Y"}},
        ]}

    async def drift():
        return await svc.workspace_drift(db_session, workspace=workspace, user_id=None, role=None,
                                         deep=False, plan_installed=plan_installed)

    clean = await drift()
    assert (clean["status"], clean["method"], clean["changes_since_release"], planned) == (
        "in_sync", "fence", [], [])
    # The Workspace's own clocks come and go with its heartbeat and briefing.
    db_session.add(ScheduledJob(entity_id=entity.id, workspace_id=workspace.id, job_id=f"br:{workspace.id}",
                                name="Briefing", schedule_kind="cron", cron_expr="0 8 * * *",
                                execution_type="agent", execution_target={}))
    await db_session.flush()
    assert (await drift())["method"] == "fence"

    binding = (await db_session.execute(select(WorkflowBinding).where(
        WorkflowBinding.workspace_id == workspace.id))).scalars().first()
    await workflow_service.update_workflow(db_session, binding.workflow_id, entity.id, name="Renamed here")
    edited = await drift()
    assert (edited["status"], edited["method"], edited["sections_changed"]) == ("drifted", "plan", ["recipe"])
    assert [(item["name"], item["section"]) for item in edited["items"]] == [("X", "recipe")]
    assert "changed after" in edited["items"][0]["message"]
    assert [change["target_id"] for change in edited["changes_since_release"]] == [binding.workflow_id]

    # A writer that moves only the settings revision, outside any draft.
    await write_release_fence(db_session, workspace)
    assert (await drift())["method"] == "fence"
    _set_workspace_knowledge_policy(workspace, {"default_group_ids": ["g1"]})
    await db_session.flush()
    assert (await drift())["method"] == "plan"
    # A setting the release carries, written without moving any revision.
    await write_release_fence(db_session, workspace)
    assert (await drift())["method"] == "fence"
    workspace.primary_work = "Book dental visits"
    await db_session.flush()
    assert (await drift())["method"] == "plan"
    # A fence written before it covered the Workspace's own settings is not trusted.
    await write_release_fence(db_session, workspace)
    assert (await drift())["method"] == "fence"
    settings = dict(workspace.settings)
    fence = {key: value for key, value in settings["_blueprint"][FENCE_KEY].items() if key != "configuration"}
    settings["_blueprint"] = {**settings["_blueprint"], FENCE_KEY: fence}
    workspace.settings = settings
    await db_session.flush()
    assert (await drift())["method"] == "plan"
    # An update outside the reviewed path leaves an old fence that still matches.
    await write_release_fence(db_session, workspace)
    await invalidate_after_legacy_upgrade(db_session, workspace=workspace)
    await db_session.flush()
    assert (await drift())["method"] == "plan"
    await write_release_fence(db_session, workspace)
    settings = dict(workspace.settings)
    settings["_blueprint"] = {key: value for key, value in settings["_blueprint"].items() if key != FENCE_KEY}
    workspace.settings = settings
    await db_session.flush()
    assert (await drift())["method"] == "plan"
