"""An access key limited to one Workspace, through the real routes and the MCP endpoint.

The key a deploy job uses: it reaches only its Workspace's routes, by the same
default-deny classification scoped collaborator sessions use, and only while
its person can still change that Workspace.
"""
from __future__ import annotations

import pytest

from tests.test_mcp_endpoint import _call
from tests.test_workspace_database import _signed_in

pytestmark = pytest.mark.integration


async def _key(client, headers, **body):
    created = await client.post("/api/v1/oauth/personal-tokens", headers=headers,
                                json={"name": "deploy", **body})
    return created


async def test_a_key_for_one_workspace_reaches_that_workspace_and_nothing_else(client):
    headers = await _signed_in(client, "keyowner")
    mine = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Shop"})).json()["id"]
    other = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Second shop"})).json()["id"]
    created = await _key(client, headers, workspace_id=mine)
    assert created.status_code == 201, created.text
    assert created.json()["workspace_id"] == mine
    token = created.json()["token"]

    listed = (await client.get("/api/v1/oauth/connections", headers=headers)).json()
    assert [c["workspace_id"] for c in listed if c["kind"] == "personal_token"] == [mine]

    result, me = await _call(client, "whoami", token=token)
    assert not result["isError"] and me["workspace_id"] == mine

    result, workspace = await _call(client, "get_workspace", {"workspace_id": mine}, token=token)
    assert not result["isError"] and workspace["workspace"]["id"] == mine
    result, database = await _call(client, "get_workspace_database", {"workspace_id": mine}, token=token)
    assert not result["isError"] and database["exists"] is False
    result, rows = await _call(client, "list_workspaces", token=token)
    assert not result["isError"] and [row["id"] for row in rows] == [mine]

    # Another Workspace of the same person, the company's clients, and taking the Workspace away.
    for name, arguments, refusal in (
        ("get_workspace", {"workspace_id": other}, "Workspace not found"),
        ("list_clients", {}, "only reaches its own Workspace"),
        ("export_blueprint", {"workspace_id": mine}, "only reaches its own Workspace"),
    ):
        result, text = await _call(client, name, arguments, token=token)
        assert result["isError"] and refusal in text, (name, text)

    # A key for every Workspace still reaches both.
    every = (await _key(client, headers)).json()["token"]
    result, rows = await _call(client, "list_workspaces", token=every)
    assert {row["id"] for row in rows} >= {mine, other}
    _, me = await _call(client, "whoami", token=every)
    assert me["workspace_id"] is None


async def test_a_key_is_made_only_for_a_workspace_its_person_can_change_and_ends_with_it(client):
    owner = await _signed_in(client, "keyowner2")
    stranger = await _signed_in(client, "keystranger")
    mine = (await client.post("/api/v1/workspaces", headers=owner, json={"name": "Studio"})).json()["id"]

    assert (await _key(client, stranger, workspace_id=mine)).status_code == 404
    assert (await _key(client, owner, workspace_id="01NOPENOPENOPENOPENOPENOPE")).status_code == 404

    token = (await _key(client, owner, workspace_id=mine)).json()["token"]
    result, _ = await _call(client, "get_workspace", {"workspace_id": mine}, token=token)
    assert not result["isError"]

    assert (await client.delete(f"/api/v1/workspaces/{mine}", headers=owner)).status_code in (200, 204)
    refused = await client.post("/api/v1/mcp", headers={"Authorization": f"Bearer {token}"},
                                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "whoami", "arguments": {}}})
    assert refused.status_code == 401, refused.text
