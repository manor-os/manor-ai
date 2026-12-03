"""remember: save what the person told the AI to the right memory layer."""
from __future__ import annotations

import json
from typing import Any

from packages.core.ai.runtime.tool_context import runtime_tool_call_context_from_kwargs

REMEMBER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "remember",
        "description": (
            "Save a lasting fact, preference, decision or correction the person stated, at once. "
            "Not one-off task instructions; update an entry a new statement replaces. "
            "org: company-wide (owners/admins). workspace: this Workspace. my_profile: name, role, contacts. "
            "my_preferences: how to work with them. my_private: health, money, relationships, anything "
            "not for others. Never passwords, keys or codes. Then end the reply with one short line, "
            "in the reply's language and plain words, saying what you will remember (e.g. "
            "'记住了：…' or 'Noted: …'); never the target name. undo reverts your last save here."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["org", "workspace", "my_profile", "my_preferences", "my_private"]},
                "action": {"type": "string", "enum": ["add", "update", "remove", "undo"]},
                "content": {"type": "string", "description": "One self-contained line."},
                "entry": {"type": "string", "description": "update/remove: part of the existing line."},
                "section": {"type": "string", "description": "add: Markdown heading to file under."},
            },
            "required": ["target", "action"],
        },
    },
}


async def _remember(entity_id: str = "", **kwargs: Any) -> str:
    from packages.core.database import async_session
    from packages.core.memory.layer_prompt import speaker_is_collaborator
    from packages.core.memory.layers import memory_scope_has_speaker_in_workspace, memory_turn_scope
    from packages.core.memory.remember import MemoryWriteRefused, remember_memory

    context = runtime_tool_call_context_from_kwargs(kwargs, entity_id=entity_id)
    entity_id = context.entity_id or entity_id
    if not entity_id:
        return json.dumps({"error": "No entity context available"})
    envelope = context.runtime_envelope
    async with async_session() as db:
        scope = memory_turn_scope(envelope, user_id=context.user_id)
        if memory_scope_has_speaker_in_workspace(scope):
            scope = memory_turn_scope(envelope, user_id=context.user_id, collaborator=await speaker_is_collaborator(
                db, entity_id=entity_id, user_id=scope.speaker_id,
            ))
        try:
            result = await remember_memory(
                db, scope, entity_id=entity_id,
                target=str(kwargs.get("target") or "").strip(), action=str(kwargs.get("action") or "add").strip(),
                content=str(kwargs.get("content") or ""), entry=str(kwargs.get("entry") or ""),
                section=str(kwargs.get("section") or ""),
                conversation_id=context.conversation_id or getattr(envelope, "conversation_id", None),
                run_id=context.runtime_run_id, agent_id=context.agent_id,
            )
        except MemoryWriteRefused as refused:
            return json.dumps({"error": str(refused)}, ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)


REVIEW_FILE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "review_file",
        "description": (
            "Record the person's verdict on a file the moment they give it: accepted, or rejected "
            "with their reason. supersedes: files the accepted one replaces. Only what the person "
            "said, never your own check."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "document_id": {"type": "string"},
                "path": {"type": "string", "description": "When there is no document_id."},
                "status": {"type": "string", "enum": ["accepted", "rejected"]},
                "reason": {"type": "string", "description": "Required for rejected, in their words."},
                "supersedes": {"type": "array", "items": {"type": "string"}, "description": "document ids"},
            },
            "required": ["status"],
        },
    },
}


async def _find_reviewed_document(db, entity_id: str, path: str) -> dict:
    """The file a person named: its exact path, else the one live file with that name."""
    import os

    from sqlalchemy import or_, select

    from packages.core.models.document import Document

    name = os.path.basename(path)
    rows = (await db.execute(select(Document.id, Document.fs_path, Document.is_trashed).where(
        Document.entity_id == entity_id, or_(Document.fs_path == path, Document.name == name),
    ).limit(20))).all()
    live = [row for row in rows if not row.is_trashed]
    exact = [row for row in live if row.fs_path == path]
    if exact or len(live) == 1:
        return {"document_id": (exact or live)[0].id}
    if live:
        return {"error": f"Several files are named {name}; pass one of these paths.",
                "paths": [row.fs_path for row in live]}
    if rows:
        return {"error": f"{name} is in the trash, so it is not used; restore it first if it needs a verdict."}
    return {"error": f"No file named {name}; pass its document_id or full path."}


async def _review_file(entity_id: str = "", **kwargs: Any) -> str:
    from packages.core.database import async_session
    from packages.core.memory.layers import memory_turn_scope
    from packages.core.services.document_review import DocumentReviewRefused, record_document_review

    context = runtime_tool_call_context_from_kwargs(kwargs, entity_id=entity_id)
    entity_id = context.entity_id or entity_id
    if not entity_id:
        return json.dumps({"error": "No entity context available"})
    # Same speaker rule as remember: a Task or scheduled run carries its owner's
    # user_id, but nobody spoke, so the agent's own check is never a verdict.
    scope = memory_turn_scope(context.runtime_envelope, user_id=context.user_id)
    if scope.external or not scope.speaker_id:
        return json.dumps({"error": "A verdict is recorded only when a person gives it in chat."})
    async with async_session() as db:
        document_id = str(kwargs.get("document_id") or "").strip()
        path = str(kwargs.get("path") or "").strip().lstrip("/")
        if not document_id and path:
            found = await _find_reviewed_document(db, entity_id, path)
            if "error" in found:
                return json.dumps(found, ensure_ascii=False)
            document_id = found["document_id"]
        if not document_id:
            return json.dumps({"error": "Pass the file's document_id or its path."})
        try:
            # The service takes a lone id string as one id, never as its characters.
            files = await record_document_review(
                db, entity_id=entity_id, document_ids=[document_id], status=str(kwargs.get("status") or ""),
                reason=str(kwargs.get("reason") or ""), supersedes=kwargs.get("supersedes") or (),
                actor_id=scope.speaker_id, source_kind="chat", source_id=context.conversation_id,
            )
            await db.commit()
        except DocumentReviewRefused as refused:
            return json.dumps({"error": str(refused)}, ensure_ascii=False)
    return json.dumps({"status": "recorded", "files": files}, ensure_ascii=False)


def get_tools() -> list[tuple[dict, Any]]:
    return [(REMEMBER_SCHEMA, _remember), (REVIEW_FILE_SCHEMA, _review_file)]
