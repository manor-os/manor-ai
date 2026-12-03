"""A file-creating call that needs approval runs first; the card shows what it made.

The gate, the approval store, the image saver, the atomic filesystem writer
and Knowledge projection are real. Only the provider is absent: the handler
saves fixed image bytes the way generate_file(kind=image) does.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from test_generated_media_authorization_contract import PNG
from test_runtime_guard_unified_store import _fixture, _runtime_envelope

from packages.core import database
from packages.core.ai.runtime import runtime_execute_registered_tool
from packages.core.ai.runtime.tool_context import runtime_tool_call_context_from_kwargs
from packages.core.ai.tools import extended_tools
from packages.core.config import get_settings
from packages.core.governance.approvals import deny_approval, grant_approval
from packages.core.models.document import Document
from packages.core.models.hitl_request import HitlRequest
from packages.core.models.user import User
from packages.core.models.workspace import Workspace
from packages.core.services.document_access import get_visible_document
from packages.core.services.version_service import list_trash
from packages.core.services.workspace_artifacts import ensure_workspace_artifact_folder


pytestmark = pytest.mark.oss_smoke

ARGUMENTS = {
    "kind": "image", "name": "launch-cover", "params": {"prompt": "A launch cover"},
    "_runtime_run_id_from_context": "run-1", "_runtime_tool_call_id_from_context": "call-1",
}


@pytest.fixture
async def staged(db_session, monkeypatch, tmp_path):
    from packages.core.services import knowledge_sync

    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions)
    monkeypatch.setattr(database, "create_worker_session", lambda: sessions)
    monkeypatch.setattr(knowledge_sync, "async_session", sessions)
    monkeypatch.setattr(extended_tools, "_meter_media", AsyncMock())
    settings = get_settings()
    monkeypatch.setattr(settings, "MANOR_FS_ENABLED", True)
    monkeypatch.setattr(settings, "MANOR_FS_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "DEPLOYMENT_MODE", "oss")
    ids = await _fixture(db_session, hitl_capability="file.write")
    workspace = await db_session.get(Workspace, ids["workspace_id"])
    await ensure_workspace_artifact_folder(db_session, workspace)
    await db_session.commit()
    runs = []

    async def save_image(entity_id: str = "", user_id: str = "", **kwargs):
        context = runtime_tool_call_context_from_kwargs(kwargs)
        runs.append(kwargs)
        return await extended_tools._save_generated_image_bytes(
            entity_id=entity_id, user_id=user_id, prompt="A launch cover", model="gpt-image-1",
            size="1024x1024", image_bytes=PNG, mime="image/png", is_byok=True,
            output_name="launch-cover", workspace_id=context.workspace_id, task_id=None,
            conversation_id=context.conversation_id, save_to_knowledge=True,
        )

    async def call(arguments):
        return await runtime_execute_registered_tool(
            tool_name="generate_file", arguments=dict(arguments),
            handler_resolver=lambda _name: save_image,
            entity_id=ids["entity_id"], user_id=ids["user_id"],
            workspace_id=ids["workspace_id"], conversation_id=ids["conversation_id"],
            runtime_envelope=_runtime_envelope(ids, name="generate_file"),
        )

    return ids, runs, call, tmp_path / ids["entity_id"]


async def _documents(db, entity_id):
    db.expire_all()
    return (await db.execute(select(Document).where(Document.entity_id == entity_id))).scalars().all()


def test_every_file_creating_tool_shows_its_files_or_is_a_named_gap():
    """A new file-creating tool must not fall back to a card that only names files."""
    from packages.core.ai.runtime.approval_classifier import _FILE_CREATE_TOOLS, _FIXED_TOOL_ACTIONS
    from packages.core.ai.runtime.staged_approvals import APPROVED_BEFORE_RUN, STAGED_REVIEW_TOOLS

    creating = {
        name for name, action in _FIXED_TOOL_ACTIONS.items()
        if action.action_key == "workspace.file.create"
    } | set(_FILE_CREATE_TOOLS) | {"generate_image", "generate_audio", "generate_file"}
    assert creating - STAGED_REVIEW_TOOLS - set(APPROVED_BEFORE_RUN) == set()
    assert not STAGED_REVIEW_TOOLS & set(APPROVED_BEFORE_RUN)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_the_card_shows_the_file_the_call_made_and_the_decision_keeps_or_deletes_it(
    db_session, staged, decision,
):
    ids, runs, call, entity_root = staged

    card = json.loads(await call(ARGUMENTS))
    assert card["__hitl__"] is True and card["error"] == "approval_required"
    assert len(runs) == 1
    [document] = await _documents(db_session, ids["entity_id"])
    # One file was made, and that one file is what the card names and shows.
    assert card["hitl"]["paths"] == [document.fs_path]
    assert card["hitl"]["review"]["files"][0]["document_id"] == document.id
    assert (entity_root / document.fs_path).read_bytes() == PNG
    # Held: out of Knowledge and Trash, readable by whoever decides the approval.
    assert document.is_trashed and document.trashed_by == f"approval:{card['approval_token']}"
    assert await list_trash(db_session, ids["entity_id"]) == []
    assert (await get_visible_document(
        db_session, document.id, ids["entity_id"], user_id=ids["user_id"], role="owner",
    )).id == document.id
    assert await get_visible_document(
        db_session, document.id, ids["entity_id"], user_id="someone-else", role="member",
    ) is None
    # The card plays it from the bytes route, which loads documents on its own.
    from apps.api.routers.documents import preview_document_content

    owner = await db_session.get(User, ids["user_id"])
    response = await preview_document_content(doc_id=document.id, user=owner, db=db_session)
    assert response.status_code == 200

    # Asking again while the card waits runs nothing new and shows the same file.
    again = json.loads(await call(ARGUMENTS))
    assert again["approval_token"] == card["approval_token"]
    assert again["hitl"]["review"]["files"][0]["document_id"] == document.id
    assert len(runs) == 1

    request = await db_session.get(HitlRequest, card["approval_token"])
    if decision == "reject":
        await deny_approval(db_session, request, by_user_id=ids["user_id"], via="chat_card")
        await db_session.commit()
        assert await _documents(db_session, ids["entity_id"]) == []
        assert not (entity_root / document.fs_path).exists()
        return

    await grant_approval(db_session, request, by_user_id=ids["user_id"], via="chat_card")
    await db_session.commit()
    result = await call({**ARGUMENTS, "approval_token": card["approval_token"]})
    # The approved retry keeps what was reviewed: no second generation, same file.
    assert len(runs) == 1
    assert "__hitl__" not in result and document.fs_path in result
    [kept] = await _documents(db_session, ids["entity_id"])
    assert kept.id == document.id and not kept.is_trashed and kept.trashed_by is None
    await db_session.refresh(request)
    assert request.status == "consumed"
    assert request.context["staged_outputs"]["status"] == "kept"
    # The grant is spent: replaying it neither runs the tool nor reveals anything else.
    replay = await call({**ARGUMENTS, "approval_token": card["approval_token"]})
    assert len(runs) == 1 and "approval" in replay


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_fails", [False, True])
async def test_inflight_staging_runs_once_and_cleans_partial_outputs(
    db_session, staged, monkeypatch, provider_fails,
):
    ids, runs, call, entity_root = staged
    entered, release = asyncio.Event(), asyncio.Event()
    save = extended_tools._save_generated_image_bytes

    async def blocked_save(**kwargs):
        entered.set()
        await release.wait()
        result = await save(**kwargs)
        if provider_fails:
            raise asyncio.CancelledError("generation interrupted after saving")
        return result

    monkeypatch.setattr(extended_tools, "_save_generated_image_bytes", blocked_save)
    first = asyncio.create_task(call(ARGUMENTS))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        again = json.loads(await asyncio.wait_for(call(ARGUMENTS), timeout=10))
        assert again["error"] == "approval_required"
        assert len(runs) == 1
    finally:
        release.set()
    if provider_fails:
        with pytest.raises(asyncio.CancelledError, match="generation interrupted"):
            await first
        assert await _documents(db_session, ids["entity_id"]) == []
        assert not list(entity_root.rglob("*.png"))
        request = await db_session.get(HitlRequest, again["approval_token"])
        assert request.status == "expired"
        assert request.context["staged_outputs"]["status"] == "discarded"
    else:
        card = json.loads(await first)
        assert card["approval_token"] == again["approval_token"]
        assert len(card["hitl"]["review"]["files"]) == 1
        assert len(await _documents(db_session, ids["entity_id"])) == 1
