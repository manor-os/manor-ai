from __future__ import annotations

import hashlib
import json
from typing import Any

from packages.core.ai.runtime.approval_classifier import bash_write_targets, is_chrome_basic_call
from packages.core.ai.runtime.approvals import RuntimeApprovalAction


__all__ = [
    "approval_args_hash",
    "approval_attachment_summary",
    "approval_retry_arguments",
    "approval_stable_target_payload",
    "approval_stable_target_hash",
    "approval_content_preview",
    "approval_paths",
    "approval_preview_arguments",
    "approval_public_content",
    "is_chrome_publication_call",
    "RuntimeApprovalContinuationError",
    "describe_runtime_approval_action",
    "runtime_approval_prompt",
    "runtime_approval_rejected_message",
    "runtime_approval_continuation",
    "runtime_approval_runtime_metadata",
    "runtime_approval_retry_args",
    "runtime_approval_resume_guidance",
    "runtime_file_approval_guidance",
    "runtime_approval_retry_message",
]


_RUNTIME_APPROVAL_CONTINUATION_MAX_CHARS = 64_000
CHROME_APPROVAL_CONTEXT_KEYS = frozenset({"control_epoch", "controlEpoch"})
_CHROME_PUBLICATION_LOCATOR_KEYS = frozenset({
    "ref", "node_id", "selector", "target", "snapshot_id", "snapshotId",
    "expect", "fallbackReason", "fallback_reason", "x", "y",
})


def is_chrome_publication_call(tool_name: str, arguments: dict[str, Any]) -> bool:
    intent = arguments.get("operation_intent")
    return (
        tool_name.startswith("mcp__chrome__") and isinstance(intent, dict)
        and intent.get("effect") == "publish" and isinstance(intent.get("publication"), dict)
    )


class RuntimeApprovalContinuationError(ValueError):
    """An approval payload cannot be preserved for deterministic replay."""


_CONTEXT_KEYS = {
    "approval_token",
    "active_user_message",
    "workspace_id",
    "conversation_id",
    "_agent_id_from_context",
    "_user_id_from_context",
    "_active_user_message_from_context",
    "_manual_skill_selected_from_context",
    # Snapshot versions do not describe consent, but remain useful execution
    # context. Keep them in the continuation even though the hash ignores them.
    "snapshot_id",
}
_BOOLEAN_CONTROL_KEYS = {"confirm"}
_MUTABLE_REVIEW_CONTENT_KEYS = {
    "body",
    "caption",
    "comment",
    "content",
    "description",
    "guidance",
    "html",
    "instruction",
    "instructions",
    "markdown",
    "message",
    "note",
    "prompt",
    "review",
    "subject",
    "task",
    "text",
    "user_prompt",
}
_FILE_MUTATION_TOOL_NAMES = {
    "write_file",
    "edit_file",
    "delete_file",
    "generate_document_file",
    "generate_file",
    "sandbox_save_result",
    "bash",
}


def _approval_operation_arguments(arguments: dict[str, Any], tool_name: str) -> dict[str, Any]:
    # Chrome control leases belong to the current execution, not human consent.
    # Strip only top-level Runtime fields; nested content keeps its exact meaning.
    if tool_name.startswith("mcp__chrome__") and isinstance(arguments, dict):
        return {key: value for key, value in arguments.items() if key not in CHROME_APPROVAL_CONTEXT_KEYS}
    return arguments


def approval_args_hash(arguments: dict[str, Any], *, tool_name: str = "") -> str:
    operation = _approval_operation_arguments(arguments, tool_name)
    if is_chrome_publication_call(tool_name, arguments):
        operation = {key: value for key, value in operation.items() if key not in _CHROME_PUBLICATION_LOCATOR_KEYS}
    clean = _strip_context(operation)
    encoded = json.dumps(clean, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def approval_stable_target_hash(arguments: dict[str, Any]) -> str:
    """Hash the operation target while ignoring reviewable content.

    A requested revision is expected to change prompts, copy, captions, or
    document bodies. Those changes must not detach the replacement operation
    from its human-review boundary. Routing fields such as channel, recipient,
    path, integration, and resource ids remain in the hash.
    """

    clean = approval_stable_target_payload(arguments)
    encoded = json.dumps(clean, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def approval_stable_target_payload(arguments: dict[str, Any]) -> Any:
    """Return the operation target after removing reviewable content."""

    return _strip_mutable_review_content(_strip_context(arguments))


def _strip_context(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            if key in _CONTEXT_KEYS or (
                key.startswith("_") and key.endswith("_from_context")
            ):
                continue
            clean_value = _strip_context(v)
            out[key] = _coerce_control_bool(clean_value) if key in _BOOLEAN_CONTROL_KEYS else clean_value
        return out
    if isinstance(value, list):
        return [_strip_context(v) for v in value]
    return value


def _strip_runtime_context_exact(value: Any, *, preserve_snapshot: bool = False) -> Any:
    """Remove injected runtime fields without changing public value types."""

    if isinstance(value, dict):
        return {
            str(key): item
            for key, item in value.items()
            if (str(key) not in _CONTEXT_KEYS or preserve_snapshot and str(key) == "snapshot_id")
            and not (
                str(key).startswith("_")
                and str(key).endswith("_from_context")
            )
        }
    return value


def _strip_mutable_review_content(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _strip_mutable_review_content(item)
            for key, item in value.items()
            if str(key).strip().lower() not in _MUTABLE_REVIEW_CONTENT_KEYS
        }
    if isinstance(value, list):
        return [_strip_mutable_review_content(item) for item in value]
    return value


def _coerce_control_bool(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if value is None:
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "y", "on"}:
            return True
        if text in {"false", "0", "no", "n", "off"}:
            return False
    return value


_APPROVAL_PREVIEW_MAX_CHARS = 3000


def _inline_bytes_size(encoded: str) -> int:
    data = "".join(encoded.split())
    padding = len(data) - len(data.rstrip("="))
    return max(0, len(data) * 3 // 4 - padding)


def _summarize_inline_bytes(value: Any) -> tuple[Any, bool]:
    """Show inline base64 file data as its decoded size, for display only."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        summarized = False
        for key, item in value.items():
            if str(key).endswith("base64") and isinstance(item, str):
                size_key = "size_bytes" if "size_bytes" not in value else f"{key}_size_bytes"
                out[size_key] = _inline_bytes_size(item)
                summarized = True
                continue
            out[key], changed = _summarize_inline_bytes(item)
            summarized = summarized or changed
        return out, summarized
    if isinstance(value, list):
        items = [_summarize_inline_bytes(item) for item in value]
        return [item for item, _ in items], any(changed for _, changed in items)
    return value, False


_APPROVAL_PREVIEW_FIELD_LIMITS = (1500, 600, 200)


def _shorten_strings(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit].rstrip() + "…"
    if isinstance(value, dict):
        return {key: _shorten_strings(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_shorten_strings(item, limit) for item in value]
    return value


def approval_preview_arguments(arguments: dict[str, Any], *, tool_name: str = "") -> dict[str, Any]:
    """The reviewer's view of a call.

    Inline file bytes are replaced by their size, and an over-long call keeps
    its fields with each long text shortened, so the card still shows the
    recipient, the start of the body and every attachment. Such a preview is
    marked ``truncated``: it is never the exact call to replay.
    """
    clean = _strip_context(_approval_operation_arguments(arguments, tool_name))
    display, summarized = _summarize_inline_bytes(clean)
    encoded = json.dumps(display, ensure_ascii=False, default=str)
    if len(encoded) > _APPROVAL_PREVIEW_MAX_CHARS:
        for limit in _APPROVAL_PREVIEW_FIELD_LIMITS:
            shortened = _shorten_strings(display, limit)
            if len(json.dumps(shortened, ensure_ascii=False, default=str)) <= _APPROVAL_PREVIEW_MAX_CHARS:
                display, summarized = shortened, True
                break
        else:
            return {"preview": encoded[:_APPROVAL_PREVIEW_MAX_CHARS], "truncated": True}
    preview = display if isinstance(display, dict) else {"payload": display}
    return {**preview, "truncated": True} if summarized else preview


def approval_retry_arguments(arguments: dict[str, Any], *, tool_name: str = "") -> dict[str, Any] | None:
    """The exact arguments an approved retry may replay, when they fit a preview."""
    clean = _strip_context(_approval_operation_arguments(arguments, tool_name))
    if not isinstance(clean, dict):
        return None
    encoded = json.dumps(clean, ensure_ascii=False, default=str)
    return clean if len(encoded) <= _APPROVAL_PREVIEW_MAX_CHARS else None


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def approval_attachment_summary(arguments: dict[str, Any]) -> str:
    """List the files a call attaches: name, type and size, or document id."""
    items = arguments.get("attachments") if isinstance(arguments, dict) else None
    if not isinstance(items, list):
        return ""
    lines: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or "").strip()
        document_id = str(item.get("document_id") or "").strip()
        content_type = str(item.get("content_type") or "").strip()
        data = item.get("data_base64")
        details = [content_type] if content_type else []
        if isinstance(data, str) and data:
            details.append(_human_size(_inline_bytes_size(data)))
        if filename and document_id:
            details.append(f"document {document_id}")
        label = filename or (f"Workspace document {document_id}" if document_id else "Unnamed file")
        lines.append(f"- {label}" + (f" ({', '.join(details)})" if details else ""))
    return "Attachments:\n" + "\n".join(lines) if lines else ""


def approval_content_preview(value: Any, *, limit: int = 1800) -> str:
    if isinstance(value, str):
        text = value.strip()
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str, indent=2)
        except Exception:
            text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > limit:
        return text[:limit] + "\n..."
    return text


def runtime_approval_prompt(
    action: RuntimeApprovalAction,
    tool_name: str,
    arguments: dict[str, Any],
) -> str:
    """Build a human-readable approval prompt without JSON dumps."""
    described = describe_runtime_approval_action(tool_name, arguments)
    if described:
        return described
    payload = arguments if tool_name.startswith("mcp__chrome__") else approval_preview_arguments(arguments)
    content = approval_public_content(payload)
    if content:
        return f"{action.title.capitalize()}: {content[:300]}"
    return action.title.capitalize()


def runtime_approval_resume_guidance(text: str | None) -> str | None:
    from packages.core.ai.runtime.skill_routing import runtime_approval_resume_intent

    if not runtime_approval_resume_intent(text):
        return None
    if "[Chrome publication approved]" in str(text):
        return _chrome_publication_resume_guidance()
    if any(marker in str(text) for marker in (
        "[Chrome basic action approved]", "[Chrome browser action approved]",
    )):
        return _chrome_basic_resume_guidance()
    return (
        "## Runtime Approval Resume\n"
        "- The latest user message is an internal approval-resume instruction, "
        "not a new user request.\n"
        "- Your first tool call must retry the exact approved tool named in "
        "that message, with the exact approved arguments plus "
        "`approval_token`.\n"
        "- If the approved tool name starts with `mcp__`, call that MCP tool "
        "directly. Do not call `manor` with the MCP tool name as its "
        "`action`.\n"
        "- Do not call `search_tools`, `list_files`, `read_file`, "
        "`invoke_skill`, or recreate drafts before this retry.\n"
        "- `approval_token` is a Manor runtime control argument accepted by "
        "approved tool calls, even if it is not listed in the tool's public "
        "schema."
    )


def runtime_file_approval_guidance(tool_names: set[str] | list[str] | tuple[str, ...]) -> str | None:
    names = {str(name or "").strip() for name in (tool_names or ()) if str(name or "").strip()}
    if not names.intersection(_FILE_MUTATION_TOOL_NAMES):
        return None
    return (
        "## File Change Approvals\n"
        "- User-visible file writes, edits, deletes, and generated deliverables "
        "are protected by the tool layer.\n"
        "- Do NOT ask for approval in plain chat before changing a user-visible "
        "file. Instead, call the intended file mutation tool once without "
        "`approval_token`; if approval is required, the tool will return a "
        "HITL approval payload and the UI will show Approve / Always approve / Reject.\n"
        "- After approval, retry the exact blocked tool call with the returned "
        "`approval_token`. Do not change any other files.\n"
        "- If `read_file` returned `source_sha256`, pass it as "
        "`expected_sha256` when editing, overwriting, deleting, or continuing "
        "that file."
    )


def _bash_intent_verb(command: str) -> str:
    """Map the first significant token of a bash command to a user-facing verb.

    Returns a single capitalised English verb suitable as a prefix in the
    approval prompt (e.g. "Delete", "Move", "Modify", "Create"). Keeps the
    classification in sync with `_classify_bash_tool` in approval_classifier.
    """
    import shlex as _shlex

    try:
        parts = _shlex.split((command or "").strip())
    except ValueError:
        parts = (command or "").strip().split()
    if not parts:
        return "Modify"
    base = parts[0].rsplit("/", 1)[-1]
    if base == "rm":
        return "Delete"
    if base == "mv":
        return "Move"
    if base == "mkdir":
        return "Create directory"
    if base == "touch":
        return "Create"
    if base == "cp":
        return "Copy to"
    if base == "tee":
        return "Write"
    return "Modify"


def describe_runtime_approval_action(tool_name: str, arguments: dict[str, Any]) -> str:
    """Tool-specific one-line description of what is about to happen."""
    from packages.core.ai.runtime.composite_tools import (
        RuntimeCompositeToolCallFactory,
    )

    canonical_call = RuntimeCompositeToolCallFactory.create(tool_name, arguments)
    tool_name = canonical_call.tool_name
    args = canonical_call.arguments

    def _str(key: str, default: str = "") -> str:
        v = args.get(key)
        return str(v).strip() if v is not None else default

    def _trunc(text: str, n: int = 120) -> str:
        text = (text or "").strip().replace("\n", " ")
        return text if len(text) <= n else text[: n - 1] + "…"

    if tool_name == "bash":
        # The runtime classifier groups bash commands by destruction-risk
        # (workspace.file.create / .modify / .delete / cli.exec). We surface
        # the same intent here: a verb on what's being authorized, not the
        # raw command. The verb is inferred from the keyword present in the
        # command — `rm`/`delete` → Delete, `mv` (which both reads from and
        # writes to a target) → Move, everything else (touch/cp/sed -i/>
        # redirects/etc.) → Modify or Create.
        command = _str("command")
        targets = bash_write_targets(command)
        if targets:
            shown = ", ".join(targets[:3])
            suffix = f" (+{len(targets) - 3} more)" if len(targets) > 3 else ""
            verb = _bash_intent_verb(command)
            return f"{verb}: {shown}{suffix}"
        # Return empty so `runtime_approval_prompt` falls back to
        # `action.title.capitalize()` — e.g. "Modify files in this
        # workspace" / "Delete files from this workspace" / "Run a command".
        # We deliberately do NOT dump the raw command anymore: it scared
        # users with shell jargon (`2>&1`, redirection, full python flag
        # lists) when all they needed was "Manor is about to <do thing>".
        return ""


    if tool_name == "mcp__linkedin__create_post":
        text = _trunc(_str("text"))
        return f'Publish LinkedIn post: "{text}"'

    if tool_name in ("mcp__twitter_x__create_tweet", "mcp__twitter_x__post_tweet"):
        text = _trunc(_str("text"))
        return f'Post tweet on X: "{text}"'
    if tool_name == "mcp__twitter_x__comment_tweet":
        text = _trunc(_str("text"))
        target = _str("tweet_id") or "(unspecified)"
        return f'Comment on tweet {target}: "{text}"'
    if tool_name == "mcp__twitter_x__create_thread":
        texts = args.get("texts") if isinstance(args.get("texts"), list) else []
        count = len(texts)
        hook = _trunc(str(texts[0])) if texts else ""
        suffix = f': "{hook}"' if hook else ""
        return f"Publish X thread ({count} tweet{'s' if count != 1 else ''}){suffix}"
    if tool_name == "mcp__twitter_x__delete_tweet":
        return f'Delete tweet on X: {_str("tweet_id") or "(unspecified)"}'
    if tool_name == "mcp__twitter_x__like_tweet":
        return f'Like tweet on X: {_str("tweet_id") or "(unspecified)"}'
    if tool_name == "mcp__twitter_x__unlike_tweet":
        return f'Unlike tweet on X: {_str("tweet_id") or "(unspecified)"}'
    if tool_name == "mcp__twitter_x__retweet":
        return f'Retweet on X: {_str("tweet_id") or "(unspecified)"}'
    if tool_name == "mcp__twitter_x__unretweet":
        return f'Undo retweet on X: {_str("tweet_id") or "(unspecified)"}'
    if tool_name == "mcp__twitter_x__follow_user":
        target = _str("target_user_id") or _str("user_id") or _str("username") or "(unspecified)"
        return f"Follow X user: {target}"
    if tool_name == "mcp__twitter_x__unfollow_user":
        target = _str("target_user_id") or _str("user_id") or _str("username") or "(unspecified)"
        return f"Unfollow X user: {target}"

    if tool_name == "mcp__facebook__publish_post":
        msg = _trunc(_str("message"))
        return f'Publish Facebook post: "{msg}"'

    if tool_name in (
        "mcp__gmail__create_draft",
        "mcp__outlook__create_draft",
        "mcp__email__create_draft",
        "mcp__gmail__update_draft",
        "mcp__email__update_draft",
    ):
        # Who it goes to and its subject: the body is the card's own preview.
        to = _str("to") or _str("recipient") or "(unspecified)"
        subject = _trunc(_str("subject"), 80) or "(no subject)"
        return f'Prepare email to {to}: "{subject}"'
    if tool_name in ("mcp__gmail__send_draft", "mcp__email__send_draft"):
        draft_id = _str("draft_id") or _str("id") or "?"
        to = _str("to") or _str("recipient")
        subject = _trunc(_str("subject"), 80)
        if to and subject:
            return f'Send prepared draft to {to}: "{subject}"'
        if to:
            return f"Send prepared draft to {to}"
        return f"Send prepared draft ({draft_id})"
    if tool_name in (
        "mcp__gmail__send_email",
        "mcp__gmail__send_message",
        "mcp__outlook__send_email",
        "mcp__outlook__send_message",
        "mcp__email__send",
        "mcp__email__send_email",
        "mcp__email__send_message",
    ):
        to = _str("to") or _str("recipient") or "(unspecified)"
        subject = _trunc(_str("subject"), 80) or "(no subject)"
        return f'Send email to {to}: "{subject}"'
    if tool_name in (
        "mcp__email__reply_to_message",
        "mcp__email__reply_all",
    ):
        uid = _str("uid") or _str("message_id") or "?"
        mode = "Reply all" if tool_name.endswith("reply_all") else "Reply"
        return f"{mode} to email message ({uid})"
    if tool_name in (
        "mcp__gmail__delete_message",
        "mcp__outlook__delete_message",
        "mcp__email__delete",
        "mcp__email__delete_message",
    ):
        return f'Delete email message ({_str("message_id") or _str("id") or "?"})'

    if tool_name in (
        "mcp__telegram__send_message",
        "mcp__slack__send_message",
        "mcp__discord__send_message",
        "mcp__whatsapp__send_message",
        "mcp__wechat_official__send_message",
        "mcp__wechat_personal__send_message",
    ):
        chat = _str("chat") or _str("channel") or _str("recipient") or "(unspecified)"
        text = _trunc(_str("text") or _str("message"))
        platform = tool_name.split("__")[1].replace("_", " ").title()
        return f'Send {platform} message to {chat}: "{text}"'

    # ── Sandbox file writes: show destination path. The `content` arg is
    # typically a generated code blob and never belongs in the prompt. ────
    if tool_name == "sandbox_write_file":
        path = _str("path") or _str("name")
        if path:
            return f"Save sandbox file: {path}"

    # ── Direct workspace file tools: classifier already routes to
    # workspace.file.* so the frontend renders "Modify foo.tex in this
    # workspace" via the paths channel. We add a backend label too so
    # non-frontend consumers (logs, audit, CLI) still see something
    # readable. ──────────────────────────────────────────────────────────
    if tool_name in ("write_file", "edit_file", "patch_file", "replace_file", "delete_file"):
        path = _str("target_path") or _str("path") or _str("name") or _str("filename")
        verb = "Delete" if tool_name == "delete_file" else "Modify"
        if path:
            return f"{verb} workspace file: {path}"
    if tool_name == "generate_file":
        kind = _str("kind") or "file"
        params_raw = args.get("params")
        params = params_raw if isinstance(params_raw, dict) else {}
        name = (
            _str("name")
            or _str("output_name")
            or _str("filename")
            or str(params.get("name") or "").strip()
            or str(params.get("output_name") or "").strip()
            or str(params.get("filename") or "").strip()
        )
        return f"Generate {kind}: {name}" if name else f"Generate {kind}"
    if tool_name == "sandbox_save_result":
        name = _str("filename") or _str("name") or _str("path")
        if name:
            return f"Save to Knowledge: {name}"
        return "Save to Knowledge"

    # ── Workspace mutations via `manor` action / dedicated tool names.
    # Each one has a primary "label field" (title / name / id) we surface
    # directly so reviewers see "Create task: Review lease options" not
    # the bare "Create task". ────────────────────────────────────────────
    if tool_name == "manor":
        manor_payload_raw = args.get("params")
        manor_payload = manor_payload_raw if isinstance(manor_payload_raw, dict) else {}
        manor_action = _str("action")
    else:
        manor_payload = args
        manor_action = tool_name

    def _payload_str(*keys: str) -> str:
        for key in keys:
            val = manor_payload.get(key)
            text = str(val or "").strip()
            if text:
                return text
        return ""

    if manor_action in ("create_task", "workspace_create_task"):
        title = _trunc(_payload_str("title", "name", "subject"), 90)
        return f"Create task: {title}" if title else "Create task"
    if manor_action in ("assign_task",):
        target = _payload_str("assignee", "assignee_id", "user_id")
        tid = _payload_str("task_id", "id") or "(task)"
        return f"Assign task {tid} to {target}" if target else f"Assign task: {tid}"
    if manor_action in ("update_task_runtime", "workspace_update_task_runtime"):
        tid = _payload_str("task_id", "id") or "(task)"
        return f"Update task settings: {tid}"
    if manor_action in ("create_client",):
        name = _trunc(_payload_str("name", "title"), 80) or "(unnamed client)"
        return f"Create client: {name}"
    if manor_action in ("delete_client",):
        cid = _payload_str("client_id", "id") or "(client)"
        return f"Delete client: {cid}"
    if manor_action in ("create_order",):
        label = _trunc(_payload_str("name", "title", "description"), 80)
        return f"Create order: {label}" if label else "Create order"
    if manor_action in ("create_skill", "workspace_create_skill"):
        name = _trunc(_payload_str("name", "title"), 80) or "(unnamed skill)"
        return f"Create skill: {name}"
    if manor_action in ("delete_skill",):
        sid = _payload_str("skill_id", "name", "id") or "(skill)"
        return f"Delete skill: {sid}"
    if manor_action in ("update_skill",):
        sid = _payload_str("skill_id", "name", "id") or "(skill)"
        return f"Update skill: {sid}"
    if manor_action in ("create_scheduled_job",):
        name = _trunc(_payload_str("name", "description", "title"), 90) or "(automation)"
        return f"Create automation: {name}"
    if manor_action in ("cancel_scheduled_job",):
        job = _payload_str("job_id", "id") or "(automation)"
        return f"Cancel automation: {job}"
    if manor_action in ("toggle_scheduled_job",):
        job = _payload_str("job_id", "id") or "(automation)"
        return f"Toggle automation: {job}"
    if manor_action in ("update_scheduled_job",):
        job = _payload_str("job_id", "id") or "(automation)"
        return f"Change automation: {job}"
    if manor_action in ("run_scheduled_job_now",):
        job = _payload_str("job_id", "id") or "(automation)"
        return f"Run automation now: {job}"
    if manor_action in ("delete_document",):
        target = _payload_str("document_id", "name", "path") or "(document)"
        return f"Delete document: {target}"
    if manor_action in ("create_knowledge_folder", "workspace_create_knowledge_folder"):
        name = _trunc(_payload_str("name", "title"), 80) or "(folder)"
        return f"Create Knowledge folder: {name}"
    if manor_action in ("add_knowledge_documents", "workspace_add_knowledge_documents"):
        docs = manor_payload.get("document_ids")
        if isinstance(docs, list):
            n = len([d for d in docs if str(d or "").strip()])
            if n:
                noun = "document" if n == 1 else "documents"
                return f"Attach {n} {noun} to Knowledge"
        return "Attach documents to Knowledge"
    if manor_action in ("remove_knowledge_document", "workspace_remove_knowledge_document"):
        doc = _payload_str("document_id", "name", "path") or "(document)"
        return f"Remove from Knowledge: {doc}"

    return ""


def approval_paths(
    action: RuntimeApprovalAction,
    tool_name: str,
    arguments: dict[str, Any],
) -> list[str]:
    paths: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in paths:
            paths.append(text)

    if action.resource_kind == "file":
        add(action.resource_id)

    args = arguments or {}
    if tool_name == "bash":
        for path in bash_write_targets(str(args.get("command") or "")):
            add(path)

    if action.action_key.startswith("workspace.file."):
        for key in (
            "path",
            "file_path",
            "output_path",
            "output_name",
            "destination",
            "target_path",
            "source_path",
        ):
            val = args.get(key)
            if isinstance(val, list):
                for item in val:
                    add(item)
            else:
                add(val)
    return paths[:12]


def runtime_approval_retry_args(item: dict[str, Any], hitl_id: str) -> dict[str, Any]:
    continuation = item.get("continuation")
    args = (
        continuation.get("arguments")
        if isinstance(continuation, dict)
        and continuation.get("version") == 1
        and isinstance(continuation.get("arguments"), dict)
        else item.get("retry_args")
    )
    if not isinstance(args, dict):
        args = item.get("args_preview")
    retry_args = dict(args) if isinstance(args, dict) else {}
    retry_args["approval_token"] = hitl_id
    return retry_args


def runtime_approval_continuation(
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Freeze one exact, typed call for post-approval execution."""

    clean = _strip_runtime_context_exact(
        _approval_operation_arguments(arguments, tool_name),
        preserve_snapshot=tool_name.startswith("mcp__chrome__"),
    )
    if not isinstance(clean, dict):
        raise RuntimeApprovalContinuationError(
            "Runtime approval arguments must be a JSON object."
        )
    try:
        encoded = json.dumps(
            clean,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise RuntimeApprovalContinuationError(
            "Runtime approval arguments are not JSON serializable."
        ) from exc
    if len(encoded.encode("utf-8")) > _RUNTIME_APPROVAL_CONTINUATION_MAX_CHARS:
        raise RuntimeApprovalContinuationError(
            "Runtime approval arguments are too large to preserve exactly."
        )
    return {
        "version": 1,
        "tool": str(tool_name or "").strip(),
        "arguments": json.loads(encoded),
    }


def is_chrome_basic_approval_item(item: dict[str, Any]) -> bool:
    """Use the frozen host classification when a ref has no caller label."""
    tool_name = str(item.get("tool") or "").strip()
    arguments = runtime_approval_retry_args(item, "")
    if is_chrome_basic_call(tool_name, arguments):
        return True
    continuation = item.get("continuation")
    proof = item.get("chrome_basic_approval_policy_v1")
    from packages.core.ai.runtime.chrome_tool_catalog import CHROME_TARGET_ACTIONS, normalize_chrome_call

    if (
        normalize_chrome_call(tool_name, arguments)[0] not in CHROME_TARGET_ACTIONS
        or not isinstance(continuation, dict)
        or continuation.get("version") != 1
        or continuation.get("tool") != tool_name
        or not isinstance(continuation.get("arguments"), dict)
        or not isinstance(proof, dict)
        or proof.get("version") != 1
        or proof.get("tool_name") != tool_name
        or proof.get("action_key") != "chrome.browser.interact"
        or proof.get("operation") != "modify"
        or proof.get("resource_kind") != "browser"
        or proof.get("capability_id") != "manor.composite"
    ):
        return False
    tab_id = arguments.get("tabId")
    ref = str(arguments.get("ref") or arguments.get("node_id") or "").strip()
    snapshot_id = str(arguments.get("snapshot_id") or arguments.get("snapshotId") or "").strip()
    return (
        isinstance(tab_id, int) and not isinstance(tab_id, bool)
        and bool(ref) and bool(snapshot_id)
        and proof.get("tab_id") == tab_id
        and proof.get("ref") == ref
        and proof.get("snapshot_id") == snapshot_id
    )


def runtime_approval_runtime_metadata(
    item: dict[str, Any],
    hitl_id: str,
) -> dict[str, Any] | None:
    """Resume the exact approved action with its permitted follow-up surface."""

    tool_name = str(item.get("tool") or "").strip()
    if not tool_name:
        return None
    continuation = item.get("continuation")
    if isinstance(continuation, dict):
        if continuation.get("version") != 1:
            return None
        if str(continuation.get("tool") or "").strip() != tool_name:
            return None
        arguments = continuation.get("arguments")
    else:
        # Compatibility for approval rows created before structured
        # continuations were persisted. A truncated preview is never replayed.
        arguments = item.get("retry_args")
        if not isinstance(arguments, dict):
            preview = item.get("args_preview")
            arguments = (
                preview
                if isinstance(preview, dict) and preview.get("truncated") is not True
                else None
            )
    if not isinstance(arguments, dict):
        return None
    retry_args = json.loads(json.dumps(arguments, ensure_ascii=False))
    retry_args["approval_token"] = hitl_id
    if is_chrome_publication_call(tool_name, arguments):
        approved_call = {"name": tool_name, "arguments": retry_args}
        return {
            "extra_tool_names": list(dict.fromkeys([
                tool_name, "mcp__chrome__read_page", "mcp__chrome__wait", "mcp__chrome__finalize_tabs",
            ])),
            "approved_tool_call": approved_call,
            "approval_resume_guidance": (
                _chrome_publication_resume_guidance()
                + "\nApproved publication context:\n" + json.dumps(approved_call, ensure_ascii=False)
            ),
        }
    if is_chrome_basic_approval_item(item):
        from packages.core.ai.runtime.chrome_routing import CHROME_LOCAL_BROWSER_DEFAULT_TOOLS

        return {
            "extra_tool_names": list(dict.fromkeys([
                tool_name, *CHROME_LOCAL_BROWSER_DEFAULT_TOOLS, "mcp__chrome__resolve_target",
            ])),
            "forced_tool_calls": [{
                "name": tool_name,
                "arguments": retry_args,
                "disable_followup_tools": False,
            }],
            "approval_resume_guidance": _chrome_basic_resume_guidance(),
            **({"chrome_basic_approval_policy_v1": dict(item["chrome_basic_approval_policy_v1"])}
               if isinstance(item.get("chrome_basic_approval_policy_v1"), dict) else {}),
        }
    continues_turn = approved_call_continues_turn(tool_name)
    return {
        "extra_tool_names": [tool_name],
        **({"chrome_basic_approval_policy_v1": dict(item["chrome_basic_approval_policy_v1"])}
           if isinstance(item.get("chrome_basic_approval_policy_v1"), dict) else {}),
        "forced_tool_calls": [
            {
                "name": tool_name,
                "arguments": retry_args,
                # The approved action gets one deterministic attempt; the loop
                # refuses an exact repeat of it for the rest of the turn. An
                # ordinary action then lets the turn finish what the user
                # asked, each later action under its own approval. Browser
                # and tool-surface approvals grant that one call only.
                "disable_followup_tools": not continues_turn,
            }
        ],
        "approval_resume_guidance": (
            "Execute the supplied approved tool call exactly once. Do not "
            "rediscover, rewrite, or issue a second copy of the action. After "
            "the call returns, continue with the rest of the user's request "
            "from its actual result; later actions follow the usual approval "
            "rules. If nothing else was asked, report the result."
            if continues_turn else
            "Execute the supplied approved tool call exactly once. Do not "
            "rediscover, rewrite, or issue a second copy of the action. After "
            "the call returns, report its actual result without retrying it."
        ),
    }


# Approving one of these grants that single call: continuing would hand the
# model browser authority or a widened tool list the approval did not cover.
_SINGLE_CALL_APPROVAL_TOOLS = frozenset({"search_tools", "acquire_capabilities", "call_tool"})


def approved_call_continues_turn(tool_name: str) -> bool:
    """Whether the turn keeps its tools after this approved call succeeds."""
    name = str(tool_name or "").strip()
    return bool(name) and not name.startswith("mcp__chrome__") and name not in _SINGLE_CALL_APPROVAL_TOOLS


def _chrome_basic_resume_guidance() -> str:
    return (
        "[Chrome browser action approved]\n"
        "The supplied exact approved browser call runs once before you continue. "
        "Continue the original browser task from its actual result. Do not replay "
        "the approved action or reuse its approval_token on later actions. "
        "Read the live page and use fresh refs and snapshot_id to continue "
        "ordinary page interactions, verify the requested values, and finalize "
        "the original tabs for handoff. If execution is uncertain, inspect the "
        "page instead of repeating the action. Later calls still use current "
        "permissions and approval policy; final submission or publication needs "
        "its own approval. Preserve the user's instruction to leave a draft "
        "unsubmitted. Report completed, unverified and blocked work accurately."
    )


def _chrome_publication_resume_guidance() -> str:
    return (
        "[Chrome publication approved]\n"
        "Continue the original browser task. The user approved this publication. "
        "First read the live page on the approved tab; locate its current controls "
        "using fresh refs and snapshot_id. Keep the approved account, destination, "
        "content and attachments. Use the same approval_token on the publication call; "
        "locator or observation changes do not require another approval. "
        "If the action definitely did not execute, resolve the blocker and retry with "
        "the same approval. If it executed or execution is uncertain, inspect the "
        "result instead of repeating the publication. Continue ordinary page interactions, "
        "verification and tab finalization. Report the observed result; delayed "
        "verification alone does not mean publication failed."
    )


def runtime_approval_retry_message(item: dict[str, Any], hitl_id: str) -> str:
    tool_name = str(item.get("tool") or "").strip()
    action_key = str(item.get("action_key") or "").strip()
    retry_args = runtime_approval_retry_args(item, hitl_id)
    args_json = json.dumps(retry_args, ensure_ascii=False, indent=2, sort_keys=True)
    if is_chrome_publication_call(tool_name, retry_args):
        return (
            "[Runtime approval approved]\n" + _chrome_publication_resume_guidance()
            + f"\nApproved tool: `{tool_name}`\nApproved context:\n```json\n{args_json}\n```"
        )
    if is_chrome_basic_approval_item(item):
        return (
            "[Runtime approval approved]\n" + _chrome_basic_resume_guidance()
            + f"\nApproved tool: `{tool_name}`\nExact arguments:\n```json\n{args_json}\n```"
        )
    truncated_note = (
        "\nThe stored argument preview was truncated. Use the exact previous "
        "approved payload from the conversation and add the approval token."
        if retry_args.get("truncated") else ""
    )
    return (
        "[Runtime approval approved]\n"
        f"The user approved `{tool_name}` for `{action_key}`.\n"
        "Retry the exact same tool call with the approval token.\n"
        "First tool call now:\n"
        f"tool: `{tool_name}`\n"
        "arguments:\n"
        f"```json\n{args_json}\n```\n"
        "Do not call search_tools, list_files, read_file, invoke_skill, or "
        "create/rewrite drafts before this retry. Do not change the approved "
        "content or payload."
        f"{truncated_note}"
    )


def runtime_approval_rejected_message(item: dict[str, Any]) -> str:
    return (
        f"[Runtime approval rejected] The user rejected `{item.get('tool')}` for "
        f"`{item.get('action_key')}`. Do not retry the blocked tool call; offer a draft or revision instead."
    )


# What a person reviews, anywhere in the call (a generation's prompt sits in
# its params); a bare identifier only when the call carries no content at all.
_PUBLIC_CONTENT_KEYS = ("text", "message", "content", "body", "caption", "prompt", "subject", "title")
_PUBLIC_IDENTIFIER_KEYS = ("name", "job_id", "path", "id")


def approval_public_content(payload: Any) -> str:
    if isinstance(payload, dict):
        intent = payload.get("operation_intent")
        publication = intent.get("publication") if isinstance(intent, dict) else None
        if isinstance(publication, dict) and intent.get("effect") == "publish":
            # The declared publication is the reviewable content. In particular,
            # expect.state.text is an assertion, never a publication receipt.
            text = publication.get("text")
            return text.strip()[:1800] if isinstance(text, str) else ""
    return _public_value(payload, _PUBLIC_CONTENT_KEYS) or _public_value(payload, _PUBLIC_IDENTIFIER_KEYS)


def _public_value(payload: Any, keys: tuple[str, ...]) -> str:
    if isinstance(payload, dict):
        for key in keys:
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:1800]
        values = payload.values()
    elif isinstance(payload, list):
        values = payload
    else:
        return ""
    for val in values:
        nested = _public_value(val, keys)
        if nested:
            return nested
    return ""
