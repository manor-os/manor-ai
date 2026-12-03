"""Narrow Workspace tools for public YouTube publication receipts and metrics."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

from packages.core.ai.runtime.tool_context import (
    runtime_tool_call_context_from_kwargs,
)
from packages.core.services.youtube_public_video import (
    YouTubePublicVideoError,
    fetch_youtube_public_metrics,
)
from packages.core.services.youtube_publication_receipts import (
    YouTubePublicationReceiptError,
    build_publication_receipt,
    read_publication_receipt,
    write_publication_receipt,
)


logger = logging.getLogger(__name__)




RECORD_YOUTUBE_PUBLICATION_SCHEMA = {
    "type": "function",
    "function": {
        "name": "record_youtube_publication",
        "description": (
            "Verify a public YouTube video against the completed Studio publish "
            "result and atomically save it as this Workspace's latest publication."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "public_url": {
                    "type": "string",
                    "description": "The public youtube.com/watch or youtu.be URL returned by Studio.",
                },
                "expected_title": {
                    "type": "string",
                    "description": "The final title verified in YouTube Studio.",
                },
                "expected_video_id": {
                    "type": "string",
                    "description": "The exact video ID returned by the verified YouTube Studio upload.",
                },
                "expected_channel_name": {
                    "type": "string",
                    "description": "Optional channel name only when it was independently verified in Studio; otherwise the authoritative public page value is recorded.",
                },
                "expected_channel_id": {
                    "type": "string",
                    "description": "Optional exact UC channel ID verified in Studio; reject a public video from another channel.",
                },
                "source_kind": {
                    "type": "string",
                    "enum": ["workspace_publication", "verified_backfill"],
                    "description": (
                        "Use workspace_publication after this Task publishes; use "
                        "verified_backfill only to register an already published video."
                    ),
                },
            },
            "required": [
                "public_url",
                "expected_title",
                "expected_video_id",
                "source_kind",
            ],
        },
    },
}

READ_YOUTUBE_PUBLIC_METRICS_SCHEMA = {
    "type": "function",
    "function": {
        "name": "read_youtube_public_metrics",
        "description": (
            "Read real public metrics for the video in this Workspace's latest "
            "verified YouTube publication receipt. Does not use Chrome or login state."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
}



def _result(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _context_error(entity_id: str, workspace_id: str | None) -> str | None:
    if entity_id and workspace_id:
        return None
    return _result(
        {
            "ok": False,
            "error": {
                "code": "missing_workspace_context",
                "message": "Entity and Workspace context are required",
            },
        }
    )


def _service_error(exc: Exception) -> str:
    return _result(
        {
            "ok": False,
            "error": {
                "code": str(getattr(exc, "code", "youtube_public_error")),
                "message": str(exc),
            },
        }
    )




async def _record_youtube_publication(
    entity_id: str = "",
    **kwargs: Any,
) -> str:
    context = runtime_tool_call_context_from_kwargs(kwargs)
    workspace_id = context.workspace_id
    if error := _context_error(entity_id, workspace_id):
        return error

    public_url = str(kwargs.get("public_url") or "").strip()
    expected_title = str(kwargs.get("expected_title") or "").strip()
    expected_video_id = str(kwargs.get("expected_video_id") or "").strip()
    expected_channel_name = str(
        kwargs.get("expected_channel_name") or ""
    ).strip()
    expected_channel_id = str(kwargs.get("expected_channel_id") or "").strip()
    source_kind = str(kwargs.get("source_kind") or "").strip()
    if not public_url or not expected_title or not expected_video_id:
        return _service_error(
            YouTubePublicationReceiptError(
                "invalid_input",
                "public_url, expected_title, and expected_video_id are required",
            )
        )
    if source_kind not in {"workspace_publication", "verified_backfill"}:
        return _service_error(
            YouTubePublicationReceiptError(
                "invalid_source_kind",
                "source_kind must be workspace_publication or verified_backfill",
            )
        )

    try:
        metrics = await fetch_youtube_public_metrics(
            public_url,
            include_comments=False,
        )
        source_task_id = (
            context.task_id if source_kind == "workspace_publication" else None
        )
        receipt = build_publication_receipt(
            metrics=metrics,
            expected_title=expected_title,
            expected_video_id=expected_video_id,
            expected_channel_name=expected_channel_name,
            expected_channel_id=expected_channel_id,
            source_kind=source_kind,
            source_task_id=source_task_id,
            source_workflow_run_id=context.workflow_run_id,
        )
        written = await write_publication_receipt(
            entity_id=entity_id,
            workspace_id=str(workspace_id),
            receipt=receipt,
            agent_id=context.agent_id,
            task_id=context.task_id,
            conversation_id=context.conversation_id,
            user_id=context.user_id,
        )
    except (YouTubePublicVideoError, YouTubePublicationReceiptError) as exc:
        return _service_error(exc)
    except Exception as exc:
        logger.exception("Failed to record YouTube publication")
        return _service_error(
            YouTubePublicationReceiptError(
                "receipt_write_failed",
                f"YouTube publication receipt could not be recorded: {exc}",
            )
        )

    return _result(
        {
            "ok": True,
            "receipt_status": "recorded",
            "video_id": receipt["video_id"],
            "public_url": receipt["public_url"],
            "title": receipt["title"],
            "channel_name": receipt["channel_name"],
            "channel_id": receipt.get("channel_id"),
            "published_at": receipt.get("published_at"),
            "source_kind": receipt["source_kind"],
            "path": written["path"],
            "display_path": written["display_path"],
            "document_id": written.get("document_id"),
        }
    )


async def _read_youtube_public_metrics(
    entity_id: str = "",
    **kwargs: Any,
) -> str:
    context = runtime_tool_call_context_from_kwargs(kwargs)
    workspace_id = context.workspace_id
    if error := _context_error(entity_id, workspace_id):
        return error

    try:
        receipt = await read_publication_receipt(
            entity_id=entity_id,
            workspace_id=str(workspace_id),
        )
        metrics = await fetch_youtube_public_metrics(
            receipt["public_url"],
            expected_video_id=receipt["video_id"],
        )
    except (YouTubePublicVideoError, YouTubePublicationReceiptError) as exc:
        return _service_error(exc)
    except Exception as exc:
        logger.exception("Failed to read public YouTube metrics")
        return _service_error(
            YouTubePublicVideoError(
                "metrics_read_failed",
                f"YouTube public metrics could not be read: {exc}",
            )
        )

    return _result(
        {
            "ok": True,
            **asdict(metrics),
            "source_task_id": receipt.get("source_task_id"),
            "timezone": "UTC",
        }
    )




def get_tools() -> list[tuple[dict[str, Any], Any]]:
    return [
        (RECORD_YOUTUBE_PUBLICATION_SCHEMA, _record_youtube_publication),
        (READ_YOUTUBE_PUBLIC_METRICS_SCHEMA, _read_youtube_public_metrics),
    ]
