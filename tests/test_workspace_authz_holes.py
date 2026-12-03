"""Regression tests for workspace authorization holes.

1. Cross-workspace data leak: standalone list routers (tasks/goals/plans/
   dashboard) filtered only by entity_id + an attacker-supplied workspace_id,
   with no workspace-read check, so a non-member could read a members_only
   workspace's data via `?workspace_id=W`.
2. Expired workspace-owner grants still authorized management because the
   manage path (`_workspace_role_of`) ignored `expires_at` while the read path
   honored it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

import packages.core.database as db_module
from packages.core.models.workspace import Workspace, WorkspaceStaff
from packages.core.services.task_service import create_task
from tests.test_document_permissions import _auth, _create_entity_user


async def _entity_id(client: AsyncClient, headers: dict) -> str:
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    return me.json()["entity_id"]


async def _make_members_only_workspace(entity_id: str, name: str, owner_user_id: str) -> str:
    async with db_module.async_session() as db:
        ws = Workspace(
            entity_id=entity_id, name=name,
            settings={"access_mode": "members_only"},
        )
        db.add(ws)
        await db.flush()
        ws_id = ws.id
        db.add(WorkspaceStaff(
            workspace_id=ws_id, staff_id=None, user_id=owner_user_id,
            role="owner", status="active",
        ))
        await db.commit()
    return ws_id


@pytest.mark.asyncio
async def test_non_member_cannot_read_workspace_tasks_via_side_door(client: AsyncClient):
    owner_headers = await _auth(client, "wsauthz_owner")
    entity_id = await _entity_id(client, owner_headers)
    owner_me = await client.get("/api/v1/auth/me", headers=owner_headers)
    _me = owner_me.json()
    owner_id = _me.get("user_id") or _me.get("id")

    ws_id = await _make_members_only_workspace(entity_id, "Secret Ops", owner_id)
    async with db_module.async_session() as db:
        await create_task(
            db, entity_id, title="Confidential board task", workspace_id=ws_id,
        )
        await db.commit()

    # A plain member of the entity who is NOT in the workspace.
    outsider = await _create_entity_user(entity_id, "wsauthz_outsider", role="member")

    # Side-door: GET /tasks?workspace_id=W must NOT leak the workspace's tasks.
    r = await client.get(
        f"/api/v1/tasks?workspace_id={ws_id}", headers=outsider["headers"]
    )
    assert r.status_code == 404, f"tasks side-door leaked: {r.status_code} {r.text}"

    r = await client.get(
        f"/api/v1/dashboard/stats?workspace_id={ws_id}", headers=outsider["headers"]
    )
    assert r.status_code == 404, f"dashboard side-door leaked: {r.status_code}"

    r = await client.get(
        f"/api/v1/goals?workspace_id={ws_id}", headers=outsider["headers"]
    )
    assert r.status_code == 404, f"goals side-door leaked: {r.status_code}"

    # The workspace member (also the entity owner) CAN read it — the gate does
    # not over-block a legitimate reader.
    r = await client.get(
        f"/api/v1/tasks?workspace_id={ws_id}", headers=owner_headers
    )
    assert r.status_code == 200, r.text
    titles = {t["title"] for t in r.json()["items"]}
    assert "Confidential board task" in titles


@pytest.mark.asyncio
async def test_expired_workspace_owner_cannot_manage(client: AsyncClient):
    admin_headers = await _auth(client, "wsauthz_admin2")
    entity_id = await _entity_id(client, admin_headers)

    # A non-admin member who will hold a TIME-BOXED workspace-owner grant.
    grantee = await _create_entity_user(entity_id, "wsauthz_grantee", role="member")

    async with db_module.async_session() as db:
        ws = Workspace(entity_id=entity_id, name="Time-boxed",
                       settings={"access_mode": "members_only"})
        db.add(ws)
        await db.flush()
        ws_id = ws.id
        # Expired owner grant.
        db.add(WorkspaceStaff(
            workspace_id=ws_id, staff_id=None, user_id=grantee["id"],
            role="owner", status="active",
            expires_at=datetime.now(timezone.utc) - timedelta(days=1),
        ))
        await db.commit()

    # Manage action (rename) must be denied now that the grant has expired.
    r = await client.put(
        f"/api/v1/workspaces/{ws_id}",
        headers=grantee["headers"],
        json={"name": "Renamed by expired owner"},
    )
    assert r.status_code in (403, 404), (
        f"expired workspace-owner still managed: {r.status_code} {r.text}"
    )

    # Give them a NON-expired owner grant → manage works.
    async with db_module.async_session() as db:
        row = (await db.execute(
            __import__("sqlalchemy").select(WorkspaceStaff).where(
                WorkspaceStaff.workspace_id == ws_id,
                WorkspaceStaff.user_id == grantee["id"],
            )
        )).scalar_one()
        row.expires_at = datetime.now(timezone.utc) + timedelta(days=1)
        await db.commit()

    r = await client.put(
        f"/api/v1/workspaces/{ws_id}",
        headers=grantee["headers"],
        json={"name": "Renamed by valid owner"},
    )
    assert r.status_code == 200, f"valid workspace-owner wrongly blocked: {r.text}"


@pytest.mark.asyncio
async def test_workspace_delete_capability_matches_effective_delete_permission(client: AsyncClient):
    owner_headers = await _auth(client, "wsdelete_capability_owner")
    owner = (await client.get("/api/v1/auth/me", headers=owner_headers)).json()
    entity_id = owner["entity_id"]
    owner_id = owner.get("user_id") or owner.get("id")
    workspace_id = await _make_members_only_workspace(
        entity_id, "Delete capability", owner_id,
    )
    admin = await _create_entity_user(entity_id, "wsdelete_capability_admin", role="admin")
    workspace_owner = await _create_entity_user(
        entity_id, "wsdelete_capability_workspace_owner", role="member",
    )
    viewer = await _create_entity_user(entity_id, "wsdelete_capability_viewer", role="member")
    async with db_module.async_session() as db:
        db.add_all([
            WorkspaceStaff(
                workspace_id=workspace_id, user_id=admin["id"],
                role="viewer", status="active",
            ),
            WorkspaceStaff(
                workspace_id=workspace_id, user_id=workspace_owner["id"],
                role="owner", status="active",
            ),
            WorkspaceStaff(
                workspace_id=workspace_id, user_id=viewer["id"],
                role="viewer", status="active",
            ),
        ])
        await db.commit()

    actors = [
        (owner_headers, True, True),
        (admin["headers"], False, False),
        (workspace_owner["headers"], True, True),
        (viewer["headers"], False, False),
    ]
    for headers, can_manage, can_delete in actors:
        detail = await client.get(f"/api/v1/workspaces/{workspace_id}", headers=headers)
        assert detail.status_code == 200, detail.text
        listing = await client.get("/api/v1/workspaces", headers=headers)
        assert listing.status_code == 200, listing.text
        row = next(item for item in listing.json() if item["id"] == workspace_id)
        for payload in (detail.json(), row):
            assert payload["can_manage"] is can_manage
            assert payload["can_delete"] is can_delete

    admin_denied = await client.delete(
        f"/api/v1/workspaces/{workspace_id}", headers=admin["headers"],
    )
    assert admin_denied.status_code == 403
    deleted = await client.delete(
        f"/api/v1/workspaces/{workspace_id}", headers=workspace_owner["headers"],
    )
    assert deleted.status_code == 204
    trash = await client.get("/api/v1/workspaces/trash/list", headers=owner_headers)
    assert trash.status_code == 200, trash.text
    trashed = next(item for item in trash.json() if item["id"] == workspace_id)
    assert trashed["deleted_at"] is not None
    assert trashed["can_delete"] is True


@pytest.mark.asyncio
async def test_entity_wide_task_list_excludes_unreadable_workspaces(client: AsyncClient):
    """GET /tasks with no workspace_id must not surface members_only tasks the
    caller can't read — only entity-level (workspace-less) tasks + readable
    workspaces' tasks."""
    owner_headers = await _auth(client, "wsscope_owner")
    entity_id = await _entity_id(client, owner_headers)
    _me = (await client.get("/api/v1/auth/me", headers=owner_headers)).json()
    owner_id = _me.get("user_id") or _me.get("id")

    ws_id = await _make_members_only_workspace(entity_id, "Private WS", owner_id)
    async with db_module.async_session() as db:
        await create_task(db, entity_id, title="ws-only secret task", workspace_id=ws_id)
        await create_task(db, entity_id, title="entity-level task", workspace_id=None)
        await db.commit()

    outsider = await _create_entity_user(entity_id, "wsscope_outsider", role="member")

    # No workspace_id filter: the outsider sees the entity-level task but NOT
    # the members_only workspace's task.
    r = await client.get("/api/v1/tasks", headers=outsider["headers"])
    assert r.status_code == 200, r.text
    titles = {t["title"] for t in r.json()["items"]}
    assert "entity-level task" in titles
    assert "ws-only secret task" not in titles, f"members_only task leaked: {titles}"

    # The board view is scoped the same way.
    r = await client.get("/api/v1/tasks/board", headers=outsider["headers"])
    assert r.status_code == 200, r.text
    board_titles = {
        t["title"] for tasks in r.json().values()
        if isinstance(tasks, list) for t in tasks
    }
    assert "ws-only secret task" not in board_titles, board_titles


@pytest.mark.asyncio
async def test_missing_or_legacy_workspace_role_is_read_only(client: AsyncClient):
    owner_headers = await _auth(client, "wsrole_owner")
    entity_id = await _entity_id(client, owner_headers)
    member = await _create_entity_user(entity_id, "wsrole_member", role="member")
    async with db_module.async_session() as db:
        ws = Workspace(
            entity_id=entity_id,
            name="Role allowlist",
            settings={"access_mode": "members_only"},
        )
        db.add(ws)
        await db.flush()
        db.add(WorkspaceStaff(
            workspace_id=ws.id,
            user_id=member["id"],
            role=None,
            status="active",
        ))
        await db.commit()
        from packages.core.services.workspace_access import user_can_write_workspace_id

        assert not await user_can_write_workspace_id(
            db,
            workspace_id=ws.id,
            entity_id=entity_id,
            user_id=member["id"],
            role="member",
        )


async def _members_only_with_viewer(client: AsyncClient, prefix: str) -> dict:
    """A members-only Workspace, its owner, a viewer member and an outsider."""
    owner_headers = await _auth(client, f"{prefix}_owner")
    entity_id = await _entity_id(client, owner_headers)
    me = (await client.get("/api/v1/auth/me", headers=owner_headers)).json()
    ws_id = await _make_members_only_workspace(
        entity_id, f"{prefix} private", me.get("user_id") or me.get("id"),
    )
    viewer = await _create_entity_user(entity_id, f"{prefix}_viewer", role="member")
    async with db_module.async_session() as db:
        from packages.core.governance.approval_policy_service import initialize_workspace_approval

        await initialize_workspace_approval(db, await db.get(Workspace, ws_id))
        db.add(WorkspaceStaff(
            workspace_id=ws_id, staff_id=None, user_id=viewer["id"],
            role="viewer", status="active",
        ))
        await db.commit()
    outsider = await _create_entity_user(entity_id, f"{prefix}_outsider", role="member")
    return {
        "entity_id": entity_id,
        "workspace_id": ws_id,
        "owner_headers": owner_headers,
        "viewer": viewer,
        "outsider": outsider,
    }


@pytest.mark.asyncio
async def test_workspace_sub_routers_hide_members_only_workspace_from_non_members(
    client: AsyncClient,
):
    """Observability, governance and human-queue reads use the Workspace read gate.

    Same-company membership is not enough: an entity member outside a
    members-only Workspace gets 404 on every read, as on /workspaces/{id}.
    """
    seed = await _members_only_with_viewer(client, "subrouter")
    ws_id = seed["workspace_id"]
    async with db_module.async_session() as db:
        task = await create_task(db, seed["entity_id"], title="Private", workspace_id=ws_id)
        await db.commit()
        task_id = task.id

    reads = [
        f"/api/v1/workspaces/{ws_id}/timeline?correlation_id=c1",
        f"/api/v1/workspaces/{ws_id}/strategy/reviews",
        f"/api/v1/workspaces/{ws_id}/strategy/reviews/01JNOREVIEW0000000000000000",
        f"/api/v1/workspaces/{ws_id}/automation-health",
        f"/api/v1/workspaces/{ws_id}/tasks/{task_id}/provenance",
        f"/api/v1/workspaces/{ws_id}/governance",
        f"/api/v1/workspaces/{ws_id}/governance/revisions",
        f"/api/v1/workspaces/{ws_id}/human-queue",
        f"/api/v1/workspaces/{ws_id}/human-participation",
    ]
    for path in reads:
        denied = await client.get(path, headers=seed["outsider"]["headers"])
        assert denied.status_code == 404, f"{path} leaked: {denied.status_code} {denied.text}"

    # Writes keep their manage check, and do not confirm the Workspace exists.
    policy = {"policy": {"max_risk_level": "low", "budget_caps_per_kind": {}}}
    hidden_write = await client.put(
        f"/api/v1/workspaces/{ws_id}/governance",
        headers=seed["outsider"]["headers"], json=policy,
    )
    assert hidden_write.status_code == 404, hidden_write.text
    viewer_write = await client.put(
        f"/api/v1/workspaces/{ws_id}/governance",
        headers=seed["viewer"]["headers"], json=policy,
    )
    assert viewer_write.status_code == 403, viewer_write.text

    # A Workspace member still reads them (the gate does not over-block).
    for path in reads:
        if "/strategy/reviews/" in path:
            continue  # that review id does not exist; its 404 is not the gate
        allowed = await client.get(path, headers=seed["viewer"]["headers"])
        assert allowed.status_code == 200, f"{path}: {allowed.status_code} {allowed.text}"


@pytest.mark.asyncio
async def test_public_task_code_requires_workspace_read_and_write(
    client: AsyncClient, monkeypatch,
):
    """A public task code grants status changes, so minting one is a Workspace write."""
    from apps.api.routers import public_task

    stored: dict[str, str] = {}

    class _FakeRedis:
        def setex(self, key, _ttl, value):
            stored[key] = value

    monkeypatch.setattr(public_task, "_redis", lambda: _FakeRedis())

    seed = await _members_only_with_viewer(client, "pubtask")
    async with db_module.async_session() as db:
        task = await create_task(
            db, seed["entity_id"], title="Field visit", workspace_id=seed["workspace_id"],
        )
        await db.commit()
        task_id = task.id

    outsider = await client.post(
        "/api/v1/public/task/generate-code",
        headers=seed["outsider"]["headers"], json={"task_id": task_id},
    )
    assert outsider.status_code == 404, outsider.text

    viewer = await client.post(
        "/api/v1/public/task/generate-code",
        headers=seed["viewer"]["headers"], json={"task_id": task_id},
    )
    assert viewer.status_code == 403, viewer.text
    assert stored == {}

    owner = await client.post(
        "/api/v1/public/task/generate-code",
        headers=seed["owner_headers"], json={"task_id": task_id},
    )
    assert owner.status_code == 200, owner.text
    assert len(stored) == 1
