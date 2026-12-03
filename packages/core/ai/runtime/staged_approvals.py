"""Approve Workspace files after seeing them.

The gate asks before a call creates Workspace files, but the files do not
exist yet, so a card could only name them. For the tools below the call does
not wait: it runs at once with its new Documents held
(``packages.core.services.approval_staged_outputs``), and the approval card
shows the files it made — to play, look at or read. The approved retry does
not run the tool again: it reveals the held files and returns the result the
run produced. A refused or abandoned approval deletes them.

Only tools that finish their files inside the call can be held this way. A
tool that hands its output to background work (``generate_video`` renders in a
worker) keeps the gate before execution.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

STAGED_REVIEW_ACTION_KEY = "workspace.file.create"

# Tools whose files are complete when the call returns.
STAGED_REVIEW_TOOLS = frozenset({
    "align_subtitles",
    "apply_demo_effects",
    "build_narration_timeline",
    "compose_creative_deck",
    "compose_creative_dub",
    "compose_creative_publication",
    "compose_creative_video",
    "compose_video_timeline",
    "derive_image_aspect",
    "generate_audio",
    "generate_file",
    "generate_image",
    "import_free_music",
    "merge_videos",
    "normalize_audio_loudness",
    "prepare_creative_studio",
    "prepare_narration_timeline",
    "prepare_recording",
    "render_frame_samples",
    "render_recording",
    "sandbox_save_result",
    "still_to_video",
    "verify_creative_studio",
})

# File-creating calls still approved before they run, and why. Each is a
# known gap, not a choice: the card names the files it will create.
APPROVED_BEFORE_RUN = {
    "generate_video": "renders in a background worker after the call returns",
    "bash": "writes back from the sandbox working copy after the command",
    "code_project": "creates project records beside its files",
}


def _generate_file_kind(arguments: dict[str, Any]) -> str:
    params = arguments.get("params") if isinstance(arguments.get("params"), dict) else {}
    return str(arguments.get("kind") or params.get("kind") or "").strip().lower()


def stages_for_review(tool_name: str, arguments: dict[str, Any]) -> bool:
    if tool_name not in STAGED_REVIEW_TOOLS:
        return False
    # A generated video renders in the background worker, like generate_video.
    return not (tool_name == "generate_file" and _generate_file_kind(arguments) == "video")


def staged_review_approval_id(
    tool_name: str, arguments: dict[str, Any], classification: Any, blocked_result: Any,
) -> str | None:
    """The approval this blocked call can run for, or ``None`` when it must wait."""
    from packages.core.services.approval_staged_outputs import current_staged_outputs_scope

    action = getattr(classification, "action", None)
    if getattr(action, "action_key", None) != STAGED_REVIEW_ACTION_KEY:
        return None
    if current_staged_outputs_scope() is not None:
        # A call made inside a staged run waits for its own answer as usual.
        return None
    if not stages_for_review(tool_name, arguments):
        return None
    try:
        payload = json.loads(str(blocked_result))
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not payload.get("__hitl__") or payload.get("error") != "approval_required":
        return None
    approval_id = str(payload.get("approval_token") or "").strip()
    return approval_id or None


def _review_files(documents: list[Any]) -> list[dict[str, Any]]:
    files = []
    for document in documents:
        media = str(document.mime_type or "").split("/", 1)[0]
        files.append({
            "document_id": document.id,
            "name": document.name,
            "fs_path": document.fs_path,
            "mime_type": document.mime_type,
            # The card plays or shows a file by its kind.
            **({"kind": media} if media in {"image", "audio", "video"} else {}),
        })
    return files


def _payload_with_review(blocked_result: Any, review: dict[str, Any], paths: list[str]) -> str:
    payload = json.loads(str(blocked_result))
    for key in ("hitl", "operation"):
        section = payload.get(key)
        if isinstance(section, dict):
            section["review"] = review
            section["paths"] = paths
    if isinstance(payload.get("hitl"), dict):
        # Made files are approved as they are; there is nothing to edit first.
        payload["hitl"]["review_read_only"] = True
    return json.dumps(payload, ensure_ascii=False)


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, (dict, list)):
        return json.dumps(result, ensure_ascii=False, default=str)
    return str(result)


async def runtime_run_staged_for_review(
    *,
    approval_id: str,
    entity_id: str,
    blocked_result: Any,
    run: Callable[[], Awaitable[Any]],
) -> Any:
    """Run a call whose files await approval; answer with the card showing them.

    Returns the tool's own result when the run made no file (an error, a
    handoff): there is then nothing to approve, and the request is closed.
    """
    from packages.core.ai.runtime.control import is_runtime_tool_suspension
    from packages.core.ai.runtime.tool_results import RuntimeGateToolResult
    from packages.core.constants.approvals import ApprovalStatus
    from packages.core.database import async_session
    from packages.core.models.hitl_request import HitlRequest
    from packages.core.services.approval_staged_outputs import (
        STAGED_OUTPUTS_CONTEXT_KEY,
        discard_staged_outputs,
        held_documents,
        staged_outputs_of,
        staged_outputs_scope,
    )

    async with async_session() as db:
        request = await db.get(HitlRequest, approval_id, with_for_update=True)
        if request is None or request.entity_id != entity_id or request.status != ApprovalStatus.PENDING.value:
            return blocked_result
        if staged_outputs_of(request) is not None:
            # Running or already made: a duplicate must never repeat provider I/O.
            return blocked_result
        context = dict(request.context or {})
        context[STAGED_OUTPUTS_CONTEXT_KEY] = {"status": "running"}
        request.context = context
        # Claim before provider I/O, without holding a transaction while it runs.
        await db.commit()

    with staged_outputs_scope(approval_id=approval_id, entity_id=entity_id) as scope:
        try:
            result = await run()
        except BaseException:
            async with async_session() as db:
                request = await db.get(HitlRequest, approval_id, with_for_update=True)
                await discard_staged_outputs(
                    db, entity_id=entity_id, approval_id=approval_id, created_paths=scope.created_paths,
                )
                if request is not None and request.entity_id == entity_id:
                    context = dict(request.context or {})
                    context[STAGED_OUTPUTS_CONTEXT_KEY] = {"status": "discarded"}
                    request.context = context
                    if request.status == ApprovalStatus.PENDING.value:
                        await _close_unneeded_request(db, request)
                await db.commit()
            raise

    if is_runtime_tool_suspension(result):
        # A known suspension has not completed the call. Release its claim so
        # the normal continuation may resume; no partial output is reviewable.
        async with async_session() as db:
            request = await db.get(HitlRequest, approval_id, with_for_update=True)
            await discard_staged_outputs(
                db, entity_id=entity_id, approval_id=approval_id, created_paths=scope.created_paths,
            )
            if request is not None and request.entity_id == entity_id:
                context = dict(request.context or {})
                context.pop(STAGED_OUTPUTS_CONTEXT_KEY, None)
                request.context = context
            await db.commit()
        return result

    async with async_session() as db:
        request = await db.get(HitlRequest, approval_id, with_for_update=True)
        documents = await held_documents(db, entity_id=entity_id, approval_id=approval_id)
        if request is None or request.status != ApprovalStatus.PENDING.value or not (
            documents or scope.created_paths
        ):
            await discard_staged_outputs(
                db, entity_id=entity_id, approval_id=approval_id, created_paths=scope.created_paths,
            )
            if request is not None and request.status == ApprovalStatus.PENDING.value:
                await _close_unneeded_request(db, request)
            await db.commit()
            return result
        review = {"files": _review_files(documents), "staged": True}
        paths = [document.fs_path for document in documents if document.fs_path] or list(scope.created_paths)
        context = dict(request.context or {})
        context[STAGED_OUTPUTS_CONTEXT_KEY] = {
            "status": "staged",
            "result": _result_text(result),
            "document_ids": [document.id for document in documents],
            "created_paths": list(scope.created_paths),
        }
        context["review"] = review
        context["paths"] = paths
        request.context = context
        await db.commit()
    return RuntimeGateToolResult(_payload_with_review(blocked_result, review, paths))


async def _close_unneeded_request(db, request: Any) -> None:
    """The run made no file, so the card has nothing to ask about."""
    from datetime import datetime, timezone

    from packages.core.constants.approvals import ApprovalStatus
    from packages.core.services.hitl_requests import mark_hitl_request_resolved

    request.status = ApprovalStatus.EXPIRED.value
    request.resolved_reason = "no_output"
    request.decided_at = datetime.now(timezone.utc)
    if request.origin_conversation_id:
        await mark_hitl_request_resolved(
            db, conversation_id=request.origin_conversation_id, hitl_id=request.id, choice="cancelled",
        )
    from packages.core.services.task_agent_loop_hitl import wake_run_for_closed_request

    await wake_run_for_closed_request(db, request)


async def staged_retry_held_paths(
    approval_token: Any, entity_id: str | None, operation_id: str | None,
) -> list[str]:
    """Entity paths held for the call being retried: by its token, or by its operation while it waits."""
    from sqlalchemy import select

    from packages.core.constants.approvals import ApprovalStatus
    from packages.core.database import async_session
    from packages.core.models.hitl_request import HitlRequest
    from packages.core.services.approval_staged_outputs import held_documents, staged_outputs_of

    approval_id = str(approval_token or "").strip()
    if not entity_id or not (approval_id or operation_id):
        return []
    async with async_session() as db:
        if approval_id:
            request = await db.get(HitlRequest, approval_id)
        else:
            candidates = (await db.execute(select(HitlRequest).where(
                HitlRequest.entity_id == entity_id,
                HitlRequest.status == ApprovalStatus.PENDING.value,
                HitlRequest.action_key == STAGED_REVIEW_ACTION_KEY,
            ))).scalars().all()
            request = next((
                row for row in candidates
                if (row.context or {}).get("operation_id") == operation_id and staged_outputs_of(row) is not None
            ), None)
        staged = staged_outputs_of(request) if request is not None else None
        if staged is None or request.entity_id != entity_id or staged.get("status") != "staged":
            return []
        approval_id = request.id
        documents = await held_documents(db, entity_id=entity_id, approval_id=approval_id)
    return list(dict.fromkeys(
        [str(path) for path in staged.get("created_paths") or [] if path]
        + [str(document.fs_path) for document in documents if document.fs_path]
    ))


async def runtime_reveal_staged_review(*, approval_id: str, entity_id: str) -> str | None:
    """The approved retry of a staged call: keep its files and return its result.

    ``None`` when the approval held no files — the tool then runs as usual.
    """
    from packages.core.database import async_session
    from packages.core.models.hitl_request import HitlRequest
    from packages.core.services.approval_staged_outputs import (
        reveal_staged_documents,
        staged_outputs_of,
        STAGED_OUTPUTS_CONTEXT_KEY,
    )

    async with async_session() as db:
        request = await db.get(HitlRequest, approval_id, with_for_update=True)
        staged = staged_outputs_of(request) if request is not None else None
        if request is None or request.entity_id != entity_id or staged is None:
            return None
        if staged.get("status") != "staged":
            # Settled already (a sweep kept them): the result still stands.
            return str(staged.get("result") or "")
        await reveal_staged_documents(db, entity_id=entity_id, approval_id=approval_id)
        context = dict(request.context or {})
        context[STAGED_OUTPUTS_CONTEXT_KEY] = {**staged, "status": "kept"}
        request.context = context
        await db.commit()
    return str(staged.get("result") or "")
