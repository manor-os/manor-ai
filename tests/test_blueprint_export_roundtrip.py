"""A Blueprint kept in git changes only where its Workspace changed.

Teams develop a Blueprint in Workspaces installed from it and export each
Workspace over the file in git. That works only when exporting an unchanged
Workspace reproduces the file: anything else shows up as an edit nobody made,
and every merge conflicts on it.
"""

import json
from pathlib import Path

import pytest

from packages.core.blueprints.export_alignment import align_export_to_release
from packages.core.blueprints.exporter import ExportContext, export_workspace
from packages.core.blueprints.installer import InstallMode, install_blueprint
from packages.core.blueprints.registry import PackageSpec, installed_release_payload, record_release
from packages.core.models.base import generate_ulid
from packages.core.services.builtin_skill_loader import seed_builtin_skills

BUILTIN_BLUEPRINTS = sorted(Path("packages/core/blueprints/configs").rglob("*.json"))


def _first_differences(a, b, path="", out=None, limit=5):
    out = [] if out is None else out
    if len(out) >= limit or a == b:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=str):
            _first_differences(a.get(key), b.get(key), f"{path}.{key}", out, limit)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for index, (x, y) in enumerate(zip(a, b)):
            _first_differences(x, y, f"{path}[{index}]", out, limit)
    else:
        out.append(path or "(root)")
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("config", BUILTIN_BLUEPRINTS, ids=lambda path: path.stem)
async def test_reexporting_an_unchanged_install_reproduces_the_export(db_session, isolated_test_redis, config):
    db = db_session
    await seed_builtin_skills(db)

    async def install_and_export(payload, *, release=None):
        result = await install_blueprint(
            db, payload=json.loads(json.dumps(payload)), entity_id=generate_ulid(),
            mode=InstallMode.LIVE, create_missing_agents=True,
        )
        await db.flush()
        exported = await export_workspace(
            db, result.workspace_id, title=payload["manifest"]["title"],
            context=ExportContext(include_embedded_agents=True, include_embedded_skills=True),
        )
        return align_export_to_release(
            json.loads(json.dumps(exported, default=str)), release if release is not None else payload,
        )

    # The first export normalises a hand-written file; from then on an
    # unchanged Workspace must export exactly what it was installed from.
    first = await install_and_export(json.loads(config.read_text()))
    second_input = json.loads(json.dumps(first))
    # Independent schedules have no execution order; their insertion order must not change the export.
    second_input["recipe"]["scheduled_jobs"].reverse()
    second = await install_and_export(second_input, release=first)
    assert second == first, _first_differences(first, second)


def test_an_export_keeps_the_release_order_listing_copy_and_unbound_channels():
    release = {
        "embedded": {"agents": [{"slug": "publisher", "mcp_bindings": [
            {"server_slug": "chrome", "allowed_tools": ["open"]},
            {"server_slug": "twitter_x", "allowed_tools": ["post"]},
        ]}]},
        "manifest": {"title": "Studio", "summary": "Make songs", "tags": ["music"], "author": {"handle": "jr"}},
        "contract": {"channels": [{"channel_type": "internal_chat", "linked_service_key": "ops"},
                                  {"channel_type": "slack", "linked_service_key": "gone"}]},
        "recipe": {"workflows": [{"slug": "b", "name": "B"}, {"slug": "a", "name": "A"}],
                   "subscriptions": [{"service_key": "ops"}]},
    }
    exported = {
        "embedded": {"agents": [{"slug": "publisher", "mcp_bindings": [
            {"server_slug": "twitter_x", "allowed_tools": ["post", "read"]},
            {"server_slug": "chrome", "allowed_tools": ["open"]},
            {"server_slug": "gmail", "allowed_tools": None},
        ]}]},
        "manifest": {"title": "Studio", "summary": None, "tags": [], "author": {"handle": None}},
        "contract": {"channels": []},
        "recipe": {"workflows": [{"slug": "a", "name": "A2"}, {"slug": "c", "name": "C"}, {"slug": "b", "name": "B"}],
                   "subscriptions": [{"service_key": "ops"}]},
    }
    aligned = align_export_to_release(exported, release)
    # Order follows the release; new items follow; edits stay.
    assert [w["slug"] for w in aligned["recipe"]["workflows"]] == ["b", "a", "c"]
    assert aligned["recipe"]["workflows"][1]["name"] == "A2"
    assert aligned["manifest"] == {"title": "Studio", "summary": "Make songs", "tags": ["music"], "author": {"handle": "jr"}}
    # A required channel the copy never connected stays; one whose service is gone does not.
    assert aligned["contract"]["channels"] == [{"channel_type": "internal_chat", "linked_service_key": "ops"}]
    assert exported["recipe"]["workflows"][0]["slug"] == "a"
    bindings = aligned["embedded"]["agents"][0]["mcp_bindings"]
    assert [binding["server_slug"] for binding in bindings] == ["chrome", "twitter_x", "gmail"]
    assert bindings[1]["allowed_tools"] == ["post", "read"]  # Scope edits are preserved.
    assert bindings[2]["allowed_tools"] is None  # New bindings retain their scope semantics.
    assert exported["embedded"]["agents"][0]["mcp_bindings"][0]["server_slug"] == "twitter_x"


@pytest.mark.asyncio
async def test_the_release_an_install_runs_is_what_its_export_aligns_to(db_session):
    payload = json.loads(BUILTIN_BLUEPRINTS[0].read_text())
    ref = f"test-{generate_ulid().lower()}"
    await record_release(db_session, ref, payload, "1.0.0", spec=PackageSpec(ref=ref, name=ref, kind="listing"))
    record = {"package": {"ref": ref, "version": "1.0.0", "base": "exact"}}
    assert await installed_release_payload(db_session, record) == payload
    assert await installed_release_payload(db_session, {"package": {**record["package"], "base": "unverified"}}) is None


@pytest.mark.asyncio
async def test_a_skill_bound_to_a_workspace_service_travels_with_its_export(db_session, isolated_test_redis):
    # 2026-11-28: a restaurant Workspace bound its own Skills on its services;
    # the export dropped their ids and embedded none, so an install had no Skill.
    from packages.core.models.skill import Skill
    from packages.core.models.workspace import Workspace
    from packages.core.services.skill_service import workspace_bound_skills

    db = db_session
    await seed_builtin_skills(db)
    payload = json.loads(Path("packages/core/blueprints/configs/practical/practical-meeting-notes-v1.json").read_text())
    source = await install_blueprint(db, payload=payload, entity_id=generate_ulid(), mode=InstallMode.LIVE,
                                     create_missing_agents=True)
    workspace = await db.get(Workspace, source.workspace_id)
    skill = Skill(entity_id=workspace.entity_id, workspace_id=workspace.id, name="Action item digest",
                  slug="action-item-digest", system_prompt="List each action item with its owner.", status="active")
    db.add(skill)
    await db.flush()
    workspace.operating_model = {**workspace.operating_model, "skill_bindings": [{
        "skill_id": skill.id, "binding_key": "skill:action-item-digest", "owner_scope": "service",
        "owner_service_key": "practical.meeting-notes", "capability_type": "skill",
    }]}
    await db.flush()

    exported = json.loads(json.dumps(await export_workspace(db, workspace.id, title="Notes"), default=str))
    [binding] = exported["recipe"]["operating_model"]["skill_bindings"]
    assert "skill_id" not in binding
    assert binding["skill_key"] in {item["slug"] for item in exported["embedded"]["skills"]}

    installed = await install_blueprint(db, payload=exported, entity_id=generate_ulid(), mode=InstallMode.LIVE,
                                        create_missing_agents=True)
    copy = await db.get(Workspace, installed.workspace_id)
    bound = await workspace_bound_skills(db, copy)
    assert [(row.name, service) for row, service, _ in bound] == [("Action item digest", "practical.meeting-notes")]
    assert bound[0][0].entity_id == copy.entity_id and bound[0][0].id != skill.id
