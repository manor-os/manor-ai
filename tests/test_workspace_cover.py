"""A new Workspace with no picture of its own gets a cover for its App page, once."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, update

from packages.core.models.base import generate_ulid
from packages.core.models.workspace import Workspace, WorkspaceStaff
from packages.core.services import workspace_cover as cover


async def _workspace(db_session, **values) -> Workspace:
    workspace = Workspace(
        entity_id=generate_ulid(), name="三店手工烘焙经营助手", status="active",
        description="三家门店的手工烘焙店，每天出经营日报，每周写新品文案",
        operating_model={"app_view": {"theme": {"accent": "#c2410c"}}}, **values,
    )
    db_session.add(workspace)
    await db_session.flush()
    db_session.add(WorkspaceStaff(workspace_id=workspace.id, user_id=generate_ulid(), role="owner",
                                  added_at=datetime.now(timezone.utc)))
    await db_session.commit()
    return workspace


async def _cover_of(db_session, workspace_id: str) -> str | None:
    return (await db_session.execute(select(Workspace.cover_image_url).where(Workspace.id == workspace_id))).scalar_one()


@pytest.fixture
def images(monkeypatch):
    calls: list[dict] = []
    reply = {"value": {"image_url": "/api/v1/fs/workspaces/w/images/workspace-cover.png"}}

    async def generate(**kwargs):
        calls.append(kwargs)
        return json.dumps(reply["value"])

    monkeypatch.setattr("packages.core.ai.runtime.media.runtime_generate_image_media", generate)
    return calls, reply


@pytest.mark.asyncio
async def test_a_workspace_without_a_picture_gets_one_cover_in_its_colour(db_session, images):
    calls, _ = images
    workspace = await _workspace(db_session)

    assert (await cover.generate_workspace_cover(workspace.id))["status"] == "kept"
    [call] = calls
    # The trade and the App's colour are drawn; the name is not, or the model writes it into the picture.
    assert "#c2410c" in call["prompt"] and "烘焙" in call["prompt"] and "三店手工烘焙经营助手" not in call["prompt"]
    assert call["params"] == {"aspect_ratio": "16:9", "save_to_knowledge": False}
    assert (await _cover_of(db_session, workspace.id)).endswith("workspace-cover.png")

    # Asked for once: a person who removes it is not handed another.
    await db_session.execute(update(Workspace).where(Workspace.id == workspace.id).values(cover_image_url=None))
    await db_session.commit()
    assert (await cover.generate_workspace_cover(workspace.id))["status"] == "not_needed"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_picture_of_its_own_or_no_image_model_leaves_the_colour_band(db_session, images):
    calls, reply = images
    uploaded = await _workspace(db_session, cover_image_url="/api/v1/fs/workspaces/w/uploads/shop.jpg")
    assert (await cover.generate_workspace_cover(uploaded.id))["status"] == "not_needed"
    assert calls == []

    reply["value"] = {"error": "No image generation API key configured"}
    bare = await _workspace(db_session)
    assert (await cover.generate_workspace_cover(bare.id))["status"] == "no_model"
    assert await _cover_of(db_session, bare.id) is None

    reply["value"] = {"error": "upstream 503"}
    assert (await cover.generate_workspace_cover(bare.id))["status"] == "failed"
