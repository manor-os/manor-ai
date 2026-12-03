from __future__ import annotations

import asyncio
from dataclasses import replace
import importlib
import json
from unittest.mock import AsyncMock, Mock

import pytest

from packages.core.services.youtube_public_video import YouTubePublicVideoMetrics


def _module():
    return importlib.import_module("packages.core.ai.tools.youtube_tools")


def _metrics() -> YouTubePublicVideoMetrics:
    return YouTubePublicVideoMetrics(
        video_id="tsJff6wc2XQ",
        public_url="https://www.youtube.com/watch?v=tsJff6wc2XQ",
        title="The Two-Minute Shutdown Ritual | Stickman Productivity",
        channel_id="UCbIyc_cOTGbOyC7CaIr_ZXg",
        channel_name="Dao Simon",
        subscribers=42,
        published_at="2026-08-10T05:01:29-07:00",
        views=0,
        likes=0,
        comments=None,
        unavailable_fields=("comments",),
        collected_at="2026-08-10T10:00:00+00:00",
    )


def test_youtube_tool_schemas_do_not_expose_paths_or_arbitrary_metric_urls() -> None:
    schemas = {
        schema["function"]["name"]: schema["function"]["parameters"]
        for schema, _ in _module().get_tools()
    }

    assert set(schemas) == {
        "record_youtube_publication",
        "read_youtube_public_metrics",
    }
    assert set(schemas["record_youtube_publication"]["properties"]) == {
        "public_url",
        "expected_title",
        "expected_video_id",
        "expected_channel_name",
        "expected_channel_id",
        "source_kind",
    }
    assert schemas["read_youtube_public_metrics"]["properties"] == {}




@pytest.mark.asyncio
async def test_read_metrics_uses_only_the_current_workspace_receipt(
    monkeypatch,
) -> None:
    module = _module()
    receipt = {
        "public_url": "https://www.youtube.com/watch?v=tsJff6wc2XQ",
        "video_id": "tsJff6wc2XQ",
        "source_task_id": "publish-task-1",
    }
    read_receipt = AsyncMock(return_value=receipt)
    fetch_metrics = AsyncMock(return_value=_metrics())
    monkeypatch.setattr(module, "read_publication_receipt", read_receipt)
    monkeypatch.setattr(module, "fetch_youtube_public_metrics", fetch_metrics)

    result = json.loads(
        await module._read_youtube_public_metrics(
            entity_id="entity-1",
            workspace_id="workspace-1",
        )
    )

    assert result["ok"] is True
    assert result["views"] == 0
    assert result["likes"] == 0
    assert result["comments"] is None
    assert result["unavailable_fields"] == ["comments"]
    assert result["timezone"] == "UTC"
    assert result["source_task_id"] == "publish-task-1"
    read_receipt.assert_awaited_once_with(
        entity_id="entity-1",
        workspace_id="workspace-1",
    )
    fetch_metrics.assert_awaited_once_with(
        receipt["public_url"],
        expected_video_id=receipt["video_id"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_kind", "expected_task_id"),
    [
        ("workspace_publication", "task-1"),
        ("verified_backfill", None),
    ],
)
async def test_record_publication_uses_runtime_task_provenance(
    source_kind: str,
    expected_task_id: str | None,
    monkeypatch,
) -> None:
    module = _module()
    receipt = {
        "schema_version": 1,
        "video_id": "tsJff6wc2XQ",
        "public_url": "https://www.youtube.com/watch?v=tsJff6wc2XQ",
        "title": _metrics().title,
        "channel_name": _metrics().channel_name,
        "source_kind": source_kind,
        "source_task_id": expected_task_id,
    }
    fetch_metrics = AsyncMock(return_value=_metrics())
    build_receipt = Mock(return_value=receipt)
    write_receipt = AsyncMock(
        return_value={
            "path": "Workspaces/_by_id/folder/technical/latest-youtube-publication.json",
            "display_path": "Workspaces/Demo/technical/latest-youtube-publication.json",
            "document_id": "document-1",
            "receipt": receipt,
        }
    )
    monkeypatch.setattr(module, "fetch_youtube_public_metrics", fetch_metrics)
    monkeypatch.setattr(module, "build_publication_receipt", build_receipt)
    monkeypatch.setattr(module, "write_publication_receipt", write_receipt)

    result = json.loads(
        await module._record_youtube_publication(
            entity_id="entity-1",
            workspace_id="workspace-1",
            task_id="task-1",
            conversation_id="conversation-1",
            _agent_id_from_context="agent-1",
            _user_id_from_context="user-1",
            public_url="https://youtu.be/tsJff6wc2XQ",
            expected_title=_metrics().title,
            expected_video_id=_metrics().video_id,
            expected_channel_name=_metrics().channel_name,
            source_kind=source_kind,
        )
    )

    assert result["ok"] is True
    assert result["receipt_status"] == "recorded"
    assert result["video_id"] == "tsJff6wc2XQ"
    fetch_metrics.assert_awaited_once_with(
        "https://youtu.be/tsJff6wc2XQ",
        include_comments=False,
    )
    assert build_receipt.call_args.kwargs["source_task_id"] == expected_task_id
    write_receipt.assert_awaited_once()


@pytest.mark.asyncio
async def test_tools_require_workspace_context() -> None:
    result = json.loads(
        await _module()._read_youtube_public_metrics(entity_id="")
    )

    assert result == {
        "ok": False,
        "error": {
            "code": "missing_workspace_context",
            "message": "Entity and Workspace context are required",
        },
    }
