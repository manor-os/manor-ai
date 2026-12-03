"""Gmail MCP server — in-process MCP for Gmail API v1.

Scope used:
  - https://www.googleapis.com/auth/gmail.modify

``gmail.modify`` covers every operation exposed here, including reading,
sending, drafts, labels, and reversible message/thread trash operations.  This
server deliberately does not expose the permanently destructive
``messages.delete`` or ``messages.batchDelete`` methods.

Auth: Google OAuth access_token (from oauth_accounts or Integration credentials,
auto-refreshed via _google_auth._refresh if needed).
"""
from __future__ import annotations

import base64
import json
import logging
import re
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from packages.core.ai.mcp import _email_attachments as outgoing_attachments
from packages.core.ai.mcp import _email_message as readable

logger = logging.getLogger(__name__)

_API = "https://gmail.googleapis.com/gmail/v1"
# Messages with attachments go through the media upload endpoint: the JSON
# ``raw`` body is meant for small messages.
_UPLOAD_API = "https://gmail.googleapis.com/upload/gmail/v1"
_MAX_CHARS = 12_000
_call_context = readable.CallContext("gmail_mcp_call_context")
set_call_context = _call_context.set
clear_call_context = _call_context.clear


def _path_segment(value: Any) -> str:
    """Encode an opaque Gmail resource id as one URL path segment."""
    return quote(str(value), safe="")


# ── MCP Protocol ─────────────────────────────────────────────────────────────

_TOOLS: Dict[str, Dict[str, Any]] = {
    # ── Messages: read ─────────────────────────────────────────────────────
    "list_messages": {
        "description": "List Gmail messages matching a query (Gmail search syntax).",
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "description": "Gmail search query, e.g. 'from:tenant@example.com newer_than:7d'"},
            "max_results": {"type": "integer", "description": "Max messages to return (default 20, max 100)."},
            "page_token": {"type": "string", "description": "Pagination cursor returned by a prior list_messages call."},
            "include_details": {
                "type": "boolean",
                "description": (
                    "When true, enrich each listed message with read-only metadata "
                    "(from, subject, date, snippet, labels). Capped to the requested page."
                ),
            },
        },
    },
    "get_message": {
        "description": (
            "Read one Gmail message: sender, recipients, subject, date, the decoded "
            "body text and its attachments. A long body comes in pages; when "
            "next_offset is set, call again with that offset to read the rest."
        ),
        "required": ["message_id"],
        "properties": {
            "message_id": {"type": "string"},
            "format": {
                "type": "string",
                "enum": ["full", "metadata", "minimal"],
                "description": "Default 'full' (with body). 'metadata' returns headers only.",
            },
            "offset": {"type": "integer", "description": "Body character offset to continue from (default 0)."},
        },
    },
    # ── Messages: write ────────────────────────────────────────────────────
    "send_message": {
        "description": "Send an email from the authenticated user.",
        "required": ["to", "subject", "body"],
        "properties": {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
            "reply_to_message_id": {"type": "string", "description": "Optional — include to reply in thread."},
            "attachments": outgoing_attachments.ATTACHMENTS_SCHEMA,
        },
    },
    "reply_to_message": {
        "description": "Reply in an existing Gmail thread.",
        "required": ["message_id", "body"],
        "properties": {
            "message_id": {"type": "string"},
            "body": {"type": "string"},
            "attachments": outgoing_attachments.ATTACHMENTS_SCHEMA,
        },
    },
    # ── Messages: status ───────────────────────────────────────────────────
    "mark_read": {
        "description": "Mark a message as read (removes the UNREAD label).",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "mark_unread": {
        "description": "Mark a message as unread (adds the UNREAD label).",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "archive_message": {
        "description": "Archive a message — removes it from INBOX without deleting.",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "mark_spam": {
        "description": "Mark a message as spam (adds the SPAM label, removes INBOX).",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "trash_message": {
        "description": "Move a message to Trash. Reversible via untrash_message within ~30 days.",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "untrash_message": {
        "description": "Restore a message from Trash to its prior labels.",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "batch_modify": {
        "description": (
            "Apply the same label changes to up to 1000 messages in one request. "
            "Pass either add_labels, remove_labels, or both as comma-separated names "
            "(custom names auto-resolve; system labels like INBOX/UNREAD/STARRED work too)."
        ),
        "required": ["message_ids"],
        "properties": {
            "message_ids": {"type": "array", "items": {"type": "string"}, "description": "Up to 1000 IDs"},
            "add_labels": {"type": "string", "description": "Comma-separated labels to add"},
            "remove_labels": {"type": "string", "description": "Comma-separated labels to remove"},
        },
    },
    # ── Drafts ─────────────────────────────────────────────────────────────
    "list_drafts": {
        "description": "List the authenticated user's drafts.",
        "required": [],
        "properties": {
            "query": {"type": "string", "description": "Optional Gmail search syntax filter."},
            "max_results": {"type": "integer", "description": "Default 20, max 100."},
        },
    },
    "get_draft": {
        "description": "Fetch a draft (including the embedded message body).",
        "required": ["draft_id"],
        "properties": {
            "draft_id": {"type": "string"},
            "format": {"type": "string", "enum": ["full", "metadata", "minimal"]},
            "offset": {"type": "integer", "description": "Body character offset to continue from (default 0)."},
        },
    },
    "create_draft": {
        "description": (
            "Create an unsent draft for human review. Use update_draft / "
            "send_draft afterwards to refine or send."
        ),
        "required": ["to", "subject", "body"],
        "properties": {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
            "thread_message_id": {"type": "string", "description": "If set, creates a reply draft in that thread."},
            "attachments": outgoing_attachments.ATTACHMENTS_SCHEMA,
        },
    },
    "update_draft": {
        "description": "Replace the contents of an existing draft.",
        "required": ["draft_id", "to", "subject", "body"],
        "properties": {
            "draft_id": {"type": "string"},
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
            "attachments": {
                **outgoing_attachments.ATTACHMENTS_SCHEMA,
                "description": (
                    "Attachments of the updated draft; the draft is replaced, so "
                    "repeat any attachment it should keep. "
                    + outgoing_attachments.ATTACHMENTS_SCHEMA["description"]
                ),
            },
        },
    },
    "send_draft": {
        "description": "Send a previously-prepared draft. Returns the resulting message id.",
        "required": ["draft_id"],
        "properties": {"draft_id": {"type": "string"}},
    },
    "delete_draft": {
        "description": "Permanently delete a draft.",
        "required": ["draft_id"],
        "properties": {"draft_id": {"type": "string"}},
    },
    # ── Threads ────────────────────────────────────────────────────────────
    "list_threads": {
        "description": "List threads matching a Gmail query (returns thread ids + snippets).",
        "required": ["query"],
        "properties": {
            "query": {"type": "string"},
            "max_results": {"type": "integer", "description": "Default 20, max 100."},
        },
    },
    "get_thread": {
        "description": (
            "Read a whole conversation: every message with its own text (quoted "
            "earlier replies removed) and attachments, oldest first."
        ),
        "required": ["thread_id"],
        "properties": {
            "thread_id": {"type": "string"},
            "format": {"type": "string", "enum": ["full", "metadata", "minimal"]},
        },
    },
    "trash_thread": {
        "description": "Move an entire thread to Trash.",
        "required": ["thread_id"],
        "properties": {"thread_id": {"type": "string"}},
    },
    # ── Attachments ────────────────────────────────────────────────────────
    "read_attachment": {
        "description": readable.READ_ATTACHMENT_DESCRIPTION,
        "required": ["message_id", "attachment_id"],
        "properties": {
            "message_id": {"type": "string"},
            "attachment_id": {
                "type": "string",
                "description": "attachment_id from get_message / get_thread attachments.",
            },
        },
    },
    "save_attachment_to_workspace": {
        "description": readable.SAVE_ATTACHMENT_DESCRIPTION,
        "required": ["message_id", "attachment_id"],
        "properties": {
            "message_id": {"type": "string"},
            "attachment_id": {
                "type": "string",
                "description": "attachment_id from get_message / get_thread attachments.",
            },
        },
    },
    "download_attachment": {
        "description": readable.DOWNLOAD_ATTACHMENT_DESCRIPTION,
        "required": ["message_id", "attachment_id"],
        "properties": {
            "message_id": {"type": "string"},
            "attachment_id": {
                "type": "string",
                "description": "attachment_id from get_message / get_thread attachments.",
            },
        },
    },
    # ── Labels ─────────────────────────────────────────────────────────────
    "list_labels": {
        "description": "List all labels in the user's mailbox (system + custom).",
        "required": [],
        "properties": {},
    },
    "create_label": {
        "description": "Create a new custom label.",
        "required": ["name"],
        "properties": {
            "name": {"type": "string"},
            "label_list_visibility": {"type": "string", "enum": ["labelShow", "labelHide", "labelShowIfUnread"]},
            "message_list_visibility": {"type": "string", "enum": ["show", "hide"]},
        },
    },
    "delete_label": {
        "description": "Delete a custom label (cannot delete system labels).",
        "required": ["label_id"],
        "properties": {"label_id": {"type": "string"}},
    },
    "add_label": {
        "description": "Apply a label (e.g. INBOX, STARRED, or a custom label name) to a message.",
        "required": ["message_id", "label"],
        "properties": {
            "message_id": {"type": "string"},
            "label": {"type": "string"},
        },
    },
    "remove_label": {
        "description": "Remove a label from a message.",
        "required": ["message_id", "label"],
        "properties": {
            "message_id": {"type": "string"},
            "label": {"type": "string"},
        },
    },
    # ── Profile ────────────────────────────────────────────────────────────
    "get_profile": {
        "description": "Get the authenticated user's Gmail profile (email address, message totals).",
        "required": [],
        "properties": {},
    },
}


def list_tools() -> List[Dict[str, Any]]:
    return [_tool_def(name, spec) for name, spec in _TOOLS.items()]


async def call_tool(
    name: str,
    arguments: Dict[str, Any],
    bearer_token: str,
) -> Dict[str, Any]:
    token = bearer_token.strip() if isinstance(bearer_token, str) else ""
    if not token:
        return _error(
            "Gmail access token is missing. Reconnect Google under Settings → Integrations."
        )

    handler = _HANDLERS.get(name)
    if not handler:
        return _error(f"Unknown tool: {name}")
    if not isinstance(arguments, dict):
        return _error("arguments must be an object")
    arguments = dict(arguments)

    spec = _TOOLS.get(name, {})
    missing = [
        p
        for p in spec.get("required", [])
        if _is_blank(arguments.get(p))
    ]
    if missing:
        return _error(f"Missing required params: {', '.join(missing)}")
    for field, property_spec in (spec.get("properties") or {}).items():
        value = arguments.get(field)
        if value is None:
            continue
        property_type = property_spec.get("type")
        if property_type == "string" and not isinstance(value, str):
            return _error(f"{field} must be a string")
        if property_type == "boolean" and not isinstance(value, bool):
            return _error(f"{field} must be a boolean")
        if property_type == "array":
            # message_ids historically accepts a comma-separated string too.
            if field == "message_ids":
                if not isinstance(value, (list, str)):
                    return _error(f"{field} must be an array or comma-separated string")
                if isinstance(value, list) and any(not isinstance(item, str) for item in value):
                    return _error(f"{field} items must be strings")
            elif not isinstance(value, list):
                return _error(f"{field} must be an array")

    try:
        text = await handler(token, arguments)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except Exception as e:
        logger.exception("Gmail MCP tool %s failed", name)
        return _error(str(e))


def _error(msg: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": msg}], "isError": True}


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


# ── Simulation (dry_run / sandbox plans) ────────────────────────────────────

async def simulate_tool(
    name: str,
    arguments: Dict[str, Any],
) -> Dict[str, Any]:
    """Schema-realistic fake response for sandbox / dry_run plans.

    Mirrors the same envelope shape ``call_tool`` returns. Used by the
    InternalWorker's ``_simulate`` path when the plan's execution_mode
    is ``dry_run`` or ``sandbox`` — operator can preview the briefing
    pipeline end-to-end without burning real Gmail quota.
    """
    handler = _SIMULATORS.get(name)
    if handler is None:
        text = json.dumps({"_simulated": True, "tool": name, "input": arguments})
        return {"content": [{"type": "text", "text": text}], "isError": False}
    try:
        text = handler(arguments)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except Exception as e:
        logger.exception("Gmail simulator %s failed", name)
        return _error(str(e))


def _sim_list_messages(args: Dict) -> str:
    """Return a believable handful of unread messages so a sandbox
    briefing has signal to triage."""
    n = min(int(args.get("max_results") or 10), 10)
    fixtures = _DEMO_INBOX[:n]
    if args.get("include_details"):
        return json.dumps({
            "messages": [
                {
                    "id": m["id"],
                    "threadId": m["thread_id"],
                    "from": m["from"],
                    "subject": m["subject"],
                    "date": m["date"],
                    "snippet": m["snippet"],
                    "labelIds": ["INBOX", "UNREAD"],
                    "internalDate": "1776183262000",
                }
                for m in fixtures
            ],
            "resultSizeEstimate": len(fixtures),
            "detailsIncluded": True,
            "_simulated": True,
        })
    return json.dumps({
        "messages": [{"id": m["id"], "threadId": m["thread_id"]} for m in fixtures],
        "resultSizeEstimate": len(fixtures),
        "_simulated": True,
    })


def _sim_get_message(args: Dict) -> str:
    msg_id = args.get("message_id") or args.get("id") or _DEMO_INBOX[0]["id"]
    msg = next(
        (m for m in _DEMO_INBOX if m["id"] == msg_id),
        _DEMO_INBOX[0],
    )
    # Same readable shape get_message returns for a real Gmail message.
    projected = _readable_message({
        "id": msg["id"],
        "threadId": msg["thread_id"],
        "snippet": msg["snippet"],
        "labelIds": ["INBOX", "UNREAD"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": msg["from"]},
                {"name": "Subject", "value": msg["subject"]},
                {"name": "Date", "value": msg["date"]},
            ],
            "body": {"data": msg["body_b64"]},
        },
    })
    projected["_simulated"] = True
    return json.dumps(projected, ensure_ascii=False)


def _sim_send_message(args: Dict) -> str:
    return json.dumps({
        "id": "msg_" + (args.get("subject", "x")[:8]).replace(" ", "_"),
        "threadId": "thr_simulated",
        "labelIds": ["SENT"],
        "_simulated": True,
    })


def _sim_reply_to_message(args: Dict) -> str:
    return json.dumps({
        "id": "msg_reply_simulated",
        "threadId": args.get("thread_id", "thr_simulated"),
        "labelIds": ["SENT"],
        "_simulated": True,
    })


# Realistic-looking mixed inbox: one urgent, one routine question, one
# transactional, one promotional. Briefing should triage these into
# different action buckets.
def _b64body(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


_DEMO_INBOX: List[Dict[str, Any]] = [
    {
        "id": "sim_msg_001", "thread_id": "sim_thr_001",
        "from": "Acme Inc <billing@acme.com>",
        "subject": "Invoice #4218 — payment due tomorrow",
        "date": "Mon, 14 Apr 2026 09:14:22 -0700",
        "snippet": "Hi — your monthly subscription invoice for $1,200 is due 2026-04-15. Pay now to avoid suspension.",
        "body_b64": _b64body(
            "Hi,\n\nYour monthly Acme subscription invoice for $1,200 is due "
            "tomorrow (2026-04-15). Pay before midnight PT to avoid service "
            "suspension.\n\nView invoice: https://acme.com/inv/4218\n\nThanks!"
        ),
    },
    {
        "id": "sim_msg_002", "thread_id": "sim_thr_002",
        "from": "Sarah Chen <sarah.chen@example.com>",
        "subject": "Quick question on the proposal",
        "date": "Mon, 14 Apr 2026 11:02:05 -0700",
        "snippet": "Hey — re: the proposal you sent Friday, can we move the kickoff to the 21st instead?",
        "body_b64": _b64body(
            "Hi there,\n\nThanks again for the proposal on Friday — it looks "
            "great. Quick scheduling question: can we move the project "
            "kickoff to Tuesday April 21st instead of the 17th? I'm flying "
            "back from a conference and the 17th is tight.\n\nLet me know "
            "what works.\n\nSarah"
        ),
    },
    {
        "id": "sim_msg_003", "thread_id": "sim_thr_003",
        "from": "Stripe <receipts@stripe.com>",
        "subject": "Payment received — $89.00",
        "date": "Sun, 13 Apr 2026 22:11:00 -0700",
        "snippet": "Customer paid $89.00 — receipt #ch_3OXYZ.",
        "body_b64": _b64body(
            "You received a payment of $89.00 USD from a customer.\n"
            "Receipt: ch_3OXYZ\nView in Stripe: https://stripe.com/payments/3OXYZ"
        ),
    },
    {
        "id": "sim_msg_004", "thread_id": "sim_thr_004",
        "from": "TechCrunch Daily <newsletter@techcrunch.com>",
        "subject": "🚀 Today's top 5 AI startups",
        "date": "Mon, 14 Apr 2026 06:00:01 -0700",
        "snippet": "Your daily digest of AI funding news + product launches.",
        "body_b64": _b64body("Daily AI digest content..."),
    },
    {
        "id": "sim_msg_005", "thread_id": "sim_thr_005",
        "from": "Jordan Lee <jordan@vendorco.com>",
        "subject": "Following up on our call",
        "date": "Fri, 11 Apr 2026 16:48:33 -0700",
        "snippet": "Hi — just bumping this back up. Ready to start whenever you give the green light.",
        "body_b64": _b64body(
            "Hey,\n\nJust bumping our chat from last Thursday back up. "
            "Quoting from notes: you mentioned wanting to kick off in mid-April. "
            "We're ready whenever you give the green light. Should I send "
            "the standard contract draft over today?\n\nJordan"
        ),
    },
]


_SIMULATORS = {
    "list_messages": _sim_list_messages,
    "get_message": _sim_get_message,
    "send_message": _sim_send_message,
    "reply_to_message": _sim_reply_to_message,
}


# ── HTTP client ──────────────────────────────────────────────────────────────

async def _api(
    token: str,
    method: str,
    path: str,
    body: Optional[Dict] = None,
    params: Optional[Dict] = None,
) -> str:
    return _as_text(await _request(token, method, path, body=body, params=params))


def _as_text(data: Any) -> str:
    if isinstance(data, str):
        return data[:_MAX_CHARS]
    out = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    if len(out) > _MAX_CHARS:
        return out[:_MAX_CHARS] + "\n… (truncated)"
    return out


async def _request(
    token: str,
    method: str,
    path: str,
    body: Optional[Dict] = None,
    params: Optional[Dict] = None,
) -> Any:
    """Call Gmail and return the parsed JSON (or the raw text) uncut."""
    url = f"{_API}/{path.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.request(
            method, url, headers=headers, json=body, params=params or {},
        )
    return _response_data(resp)


async def _upload(
    token: str,
    method: str,
    path: str,
    raw: bytes,
    metadata: Optional[Dict[str, Any]] = None,
) -> str:
    """Send a whole RFC 822 message through Gmail's media upload endpoint.

    ``metadata`` is the resource around the message (``threadId`` for a
    message, ``{"message": {"threadId": ...}}`` for a draft); without it the
    message is uploaded on its own.
    """
    url = f"{_UPLOAD_API}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if metadata:
        boundary = f"manor-{uuid.uuid4().hex}"
        headers["Content-Type"] = f'multipart/related; boundary="{boundary}"'
        content = b"".join([
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
            json.dumps(metadata).encode(),
            f"\r\n--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n".encode(),
            raw,
            f"\r\n--{boundary}--\r\n".encode(),
        ])
        params = {"uploadType": "multipart"}
    else:
        headers["Content-Type"] = "message/rfc822"
        content = raw
        params = {"uploadType": "media"}
    # Up to 20 MiB of attachments is a large upload; give it time.
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.request(
            method, url, headers=headers, content=content, params=params,
        )
    return _as_text(_response_data(resp))


def _response_data(resp: Any) -> Any:
    if resp.status_code == 401:
        raise RuntimeError("Gmail auth failed. Reconnect Google under Settings → Integrations.")
    if resp.status_code == 403:
        raise RuntimeError(f"Gmail forbidden (scope or permissions): {resp.text[:300]}")
    if resp.status_code == 404:
        raise RuntimeError("Not found.")
    if resp.status_code == 204:
        return {"success": True}
    if not resp.is_success:
        raise RuntimeError(f"Gmail API error ({resp.status_code}): {resp.text[:300]}")

    try:
        return resp.json()
    except Exception:
        return resp.text


# ── Readable messages ────────────────────────────────────────────────────────

def _decode_part_data(data: Any) -> bytes:
    text = str(data or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)) if text else b""


def _part_text(part: Dict[str, Any]) -> str:
    raw = _decode_part_data((part.get("body") or {}).get("data"))
    charset = "utf-8"
    for header in part.get("headers") or []:
        if str(header.get("name") or "").lower() == "content-type":
            found = re.search(r'charset="?([\w.-]+)', str(header.get("value") or ""), re.IGNORECASE)
            if found:
                charset = found.group(1)
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _walk_parts(part: Dict[str, Any]):
    yield part
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            yield from _walk_parts(child)


def _part_disposition(part: Dict[str, Any]) -> str:
    for header in part.get("headers") or []:
        if str(header.get("name") or "").lower() == "content-disposition":
            return str(header.get("value") or "").split(";")[0].strip().lower()
    return ""


def _is_attachment(part: Dict[str, Any]) -> bool:
    # Gmail can store the message's own text in an attachmentId as well.
    return (
        bool(part.get("filename"))
        or _part_disposition(part) == "attachment"
        or (
            bool((part.get("body") or {}).get("attachmentId"))
            and str(part.get("mimeType") or "").lower() not in {"text/plain", "text/html"}
        )
    )


def _attachment_ref(part: Dict[str, Any]) -> str:
    """Short, stable id for an attachment: its MIME part id."""
    return str(part.get("partId") or (part.get("body") or {}).get("attachmentId") or "")


def _attachments(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for part in _walk_parts(payload):
        if part.get("parts") or not _is_attachment(part):
            continue
        out.append({
            "attachment_id": _attachment_ref(part),
            "filename": part.get("filename") or f"attachment-{_attachment_ref(part)}",
            "content_type": part.get("mimeType") or "application/octet-stream",
            "size": (part.get("body") or {}).get("size") or 0,
            "inline": _part_disposition(part) == "inline",
        })
    return out


def _message_body(payload: Dict[str, Any]) -> str:
    plain = html = ""
    for part in _walk_parts(payload):
        if part.get("parts") or _is_attachment(part):
            continue
        mime = str(part.get("mimeType") or "").lower()
        if mime == "text/plain" and not plain:
            plain = _part_text(part)
        elif mime == "text/html" and not html:
            html = _part_text(part)
    return readable.body_text(plain, html)


async def _load_message_body(token: str, data: Dict[str, Any]) -> None:
    """Load externally stored text parts without downloading user files."""
    for part in _walk_parts(data.get("payload") or {}):
        if part.get("parts") or _is_attachment(part):
            continue
        if str(part.get("mimeType") or "").lower() not in {"text/plain", "text/html"}:
            continue
        body = part.get("body") or {}
        if not body.get("attachmentId") or body.get("data"):
            continue
        fetched = await _request(
            token, "GET",
            f"users/me/messages/{_path_segment(data['id'])}"
            f"/attachments/{_path_segment(body['attachmentId'])}",
        )
        encoded = fetched.get("data") if isinstance(fetched, dict) else None
        if not isinstance(encoded, str):
            raise RuntimeError("Gmail returned an unreadable message body.")
        body["data"] = encoded
        part["body"] = body


def _message_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    headers = {
        str(h.get("name") or "").lower(): str(h.get("value") or "")
        for h in payload.get("headers") or []
        if isinstance(h, dict)
    }
    return {
        "message_id": data.get("id"),
        "thread_id": data.get("threadId"),
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "cc": headers.get("cc", ""),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "labels": list(data.get("labelIds") or []),
        "snippet": data.get("snippet") or "",
        "attachments": _attachments(payload),
    }


def _readable_message(data: Dict[str, Any], *, offset: int = 0) -> Dict[str, Any]:
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    return readable.paged_message(_message_fields(data), _message_body(payload), offset=offset)


# ── Tool handlers ────────────────────────────────────────────────────────────

async def _list_messages(token: str, args: Dict) -> str:
    max_results = _max_results(args.get("max_results"))
    params = {
        "q": args["query"],
        "maxResults": max_results,
    }
    if args.get("page_token"):
        params["pageToken"] = args["page_token"]
    raw = await _api(token, "GET", "users/me/messages", params=params)
    if not args.get("include_details"):
        return raw

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        payload["messages"] = []
        payload["detailsIncluded"] = True
        return json.dumps(payload)

    enriched: List[Dict[str, Any]] = []
    for item in messages[:max_results]:
        if not isinstance(item, dict):
            continue
        message_id = item.get("id")
        if not message_id:
            continue
        detail_text = await _api(
            token,
            "GET",
            f"users/me/messages/{_path_segment(message_id)}",
            params={
                "format": "metadata",
                "metadataHeaders": ["From", "Subject", "Date"],
            },
        )
        detail = json.loads(detail_text)
        headers = (
            detail.get("payload", {}).get("headers", [])
            if isinstance(detail.get("payload"), dict)
            else []
        )
        header_map = {
            str(header.get("name") or "").lower(): str(header.get("value") or "")
            for header in headers
            if isinstance(header, dict)
        }
        enriched.append(
            {
                "id": detail.get("id") or item.get("id"),
                "threadId": detail.get("threadId") or item.get("threadId"),
                "snippet": detail.get("snippet") or "",
                "labelIds": detail.get("labelIds") or [],
                "internalDate": detail.get("internalDate"),
                "from": header_map.get("from", ""),
                "subject": header_map.get("subject", ""),
                "date": header_map.get("date", ""),
                "headers": headers,
            }
        )
    payload["messages"] = enriched
    payload["detailsIncluded"] = True
    return json.dumps(payload)


async def _get_message(token: str, args: Dict) -> str:
    fmt = args.get("format") or "full"
    offset = readable.page_offset(args.get("offset"))
    data = await _request(
        token, "GET",
        f"users/me/messages/{_path_segment(args['message_id'])}",
        params={"format": fmt},
    )
    if not isinstance(data, dict):
        raise RuntimeError("Gmail returned an unreadable message.")
    if fmt != "full":
        return json.dumps(_message_fields(data), ensure_ascii=False)
    await _load_message_body(token, data)
    return json.dumps(_readable_message(data, offset=offset), ensure_ascii=False)


async def _attachments_to_send(args: Dict) -> List[outgoing_attachments.OutgoingAttachment]:
    """Resolve and check ``attachments`` before any request to Gmail."""
    return outgoing_attachments.decode(
        await outgoing_attachments.hydrate(args.get("attachments"), _call_context.get())
    )


def _mime_message(
    body: str,
    attachments: List[outgoing_attachments.OutgoingAttachment],
    headers: List[tuple[str, Optional[str]]],
) -> Any:
    """A single text/plain part, or multipart/mixed when there are attachments.

    Headers whose value is None are left out. Without attachments the bytes
    are the same as before attachments were supported.
    """
    msg: Any = MIMEText(body)
    if attachments:
        text, msg = msg, MIMEMultipart()
        msg.attach(text)
        for item in attachments:
            msg.attach(outgoing_attachments.mime_part(item))
    for name, value in headers:
        if value is not None:
            msg[name] = value
    return msg


def _raw(msg: Any) -> str:
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


async def _thread_id_of(token: str, message_id: str) -> Optional[str]:
    meta = await _api(
        token, "GET", f"users/me/messages/{_path_segment(message_id)}",
        params={"format": "metadata"},
    )
    try:
        return json.loads(meta).get("threadId")
    except Exception:
        return None


async def _submit(
    token: str,
    method: str,
    path: str,
    msg: Any,
    *,
    has_attachments: bool,
    thread_id: Optional[str] = None,
    draft: bool = False,
) -> str:
    """messages.send or drafts.create/update with one MIME message.

    Plain text goes as the JSON ``raw`` field, as it always has; a message
    with attachments goes through the media upload endpoint.
    """
    message: Dict[str, Any] = {} if has_attachments else {"raw": _raw(msg)}
    if thread_id:
        message["threadId"] = thread_id
    resource = {"message": message} if draft else message
    if has_attachments:
        return await _upload(token, method, path, msg.as_bytes(), resource if thread_id else None)
    return await _api(token, method, path, body=resource)


async def _send_message(token: str, args: Dict) -> str:
    attachments = await _attachments_to_send(args)
    msg = _mime_message(args["body"], attachments, [
        ("to", args["to"]),
        ("subject", args["subject"]),
        ("cc", args.get("cc") or None),
        ("bcc", args.get("bcc") or None),
    ])
    thread_id = None
    if args.get("reply_to_message_id"):
        thread_id = await _thread_id_of(token, args["reply_to_message_id"])
    return await _submit(
        token, "POST", "users/me/messages/send", msg,
        has_attachments=bool(attachments), thread_id=thread_id,
    )


async def _reply_to_message(token: str, args: Dict) -> str:
    attachments = await _attachments_to_send(args)
    # Look up thread id + original headers so the reply threads properly
    meta = await _api(
        token, "GET", f"users/me/messages/{_path_segment(args['message_id'])}",
        params={"format": "metadata",
                "metadataHeaders": ["Subject", "From", "Message-ID", "References"]},
    )
    try:
        data = json.loads(meta)
    except Exception:
        return "Failed to look up original message headers."

    thread_id = data.get("threadId")
    headers_list = (data.get("payload") or {}).get("headers") or []
    hmap = {h.get("name", "").lower(): h.get("value", "") for h in headers_list}
    subject = hmap.get("subject", "")
    if subject and not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"

    orig_msgid = hmap.get("message-id", "")
    refs = hmap.get("references", "")
    references = None
    if orig_msgid:
        references = (refs + " " + orig_msgid).strip() if refs else orig_msgid
    msg = _mime_message(args["body"], attachments, [
        ("to", hmap.get("from", "")),
        ("subject", subject),
        ("In-Reply-To", orig_msgid or None),
        ("References", references),
    ])
    return await _submit(
        token, "POST", "users/me/messages/send", msg,
        has_attachments=bool(attachments), thread_id=thread_id,
    )


async def _resolve_label_ids(
    token: str, names_or_ids: List[str],
) -> List[str]:
    """Map a list of label names or IDs into Gmail label IDs.
    System labels (INBOX, UNREAD, STARRED, …) are accepted in any case.
    Custom labels are looked up by name; unknown ones are silently
    dropped — caller should pre-validate when correctness matters."""
    if not names_or_ids:
        return []
    labels_resp = await _api(token, "GET", "users/me/labels")
    try:
        labels = json.loads(labels_resp).get("labels", [])
    except Exception:
        labels = []
    by_id = {label.get("id"): label for label in labels}
    by_name = {
        (label.get("name") or "").lower(): label
        for label in labels
    }
    out: List[str] = []
    for tok in names_or_ids:
        if not tok:
            continue
        if tok in by_id:
            out.append(tok)
        elif tok.lower() in by_name:
            out.append(by_name[tok.lower()].get("id"))
        elif tok.upper() in by_id:
            out.append(tok.upper())
        # else: silently drop — Gmail returns 400 if any id is invalid,
        # which is worse for batch ops than a quiet skip.
    return [x for x in out if x]


def _csv_list(v: Any) -> List[str]:
    if not v:
        return []
    if isinstance(v, list):
        return [str(x) for x in v if x]
    return [s.strip() for s in str(v).split(",") if s.strip()]


def _max_results(value: Any, *, default: int = 20) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError("max_results must be an integer between 1 and 100")
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("max_results must be an integer between 1 and 100") from exc
    if isinstance(value, float) and value != count:
        raise ValueError("max_results must be an integer between 1 and 100")
    if count < 1:
        raise ValueError("max_results must be at least 1")
    return min(count, 100)


async def _add_label(token: str, args: Dict) -> str:
    ids = await _resolve_label_ids(token, [args["label"]])
    if not ids:
        return f"Label not found: {args['label']}"
    return await _api(
        token, "POST",
        f"users/me/messages/{_path_segment(args['message_id'])}/modify",
        body={"addLabelIds": ids},
    )


async def _remove_label(token: str, args: Dict) -> str:
    ids = await _resolve_label_ids(token, [args["label"]])
    if not ids:
        return f"Label not found: {args['label']}"
    return await _api(
        token, "POST",
        f"users/me/messages/{_path_segment(args['message_id'])}/modify",
        body={"removeLabelIds": ids},
    )


# ── Status changes (label-tweak shortcuts) ──────────────────────────────────

async def _modify_message(
    token: str, message_id: str,
    *, add: Optional[List[str]] = None, remove: Optional[List[str]] = None,
) -> str:
    body: Dict[str, Any] = {}
    if add:
        body["addLabelIds"] = add
    if remove:
        body["removeLabelIds"] = remove
    return await _api(token, "POST", f"users/me/messages/{_path_segment(message_id)}/modify", body=body)


async def _mark_read(token: str, args: Dict) -> str:
    return await _modify_message(token, args["message_id"], remove=["UNREAD"])


async def _mark_unread(token: str, args: Dict) -> str:
    return await _modify_message(token, args["message_id"], add=["UNREAD"])


async def _archive_message(token: str, args: Dict) -> str:
    return await _modify_message(token, args["message_id"], remove=["INBOX"])


async def _mark_spam(token: str, args: Dict) -> str:
    return await _modify_message(
        token, args["message_id"], add=["SPAM"], remove=["INBOX"],
    )


async def _trash_message(token: str, args: Dict) -> str:
    return await _api(token, "POST", f"users/me/messages/{_path_segment(args['message_id'])}/trash")


async def _untrash_message(token: str, args: Dict) -> str:
    return await _api(token, "POST", f"users/me/messages/{_path_segment(args['message_id'])}/untrash")


async def _batch_modify(token: str, args: Dict) -> str:
    ids = list(args["message_ids"]) if isinstance(args["message_ids"], list) else _csv_list(args["message_ids"])
    if not ids:
        return "message_ids cannot be empty"
    if len(ids) > 1000:
        return "batch_modify accepts at most 1000 message_ids per call"
    add_label_ids = await _resolve_label_ids(token, _csv_list(args.get("add_labels")))
    remove_label_ids = await _resolve_label_ids(token, _csv_list(args.get("remove_labels")))
    body: Dict[str, Any] = {"ids": ids}
    if add_label_ids:
        body["addLabelIds"] = add_label_ids
    if remove_label_ids:
        body["removeLabelIds"] = remove_label_ids
    return await _api(token, "POST", "users/me/messages/batchModify", body=body)


# ── Drafts ──────────────────────────────────────────────────────────────────

async def _draft_message(args: Dict) -> tuple[Any, bool]:
    attachments = await _attachments_to_send(args)
    return _mime_message(args["body"], attachments, [
        ("to", args["to"]),
        ("subject", args["subject"]),
        ("cc", args.get("cc") or None),
        ("bcc", args.get("bcc") or None),
    ]), bool(attachments)


async def _list_drafts(token: str, args: Dict) -> str:
    params: Dict[str, Any] = {
        "maxResults": _max_results(args.get("max_results")),
    }
    if args.get("query"):
        params["q"] = args["query"]
    return await _api(token, "GET", "users/me/drafts", params=params)


async def _get_draft(token: str, args: Dict) -> str:
    offset = readable.page_offset(args.get("offset"))
    data = await _request(
        token, "GET", f"users/me/drafts/{_path_segment(args['draft_id'])}",
        params={"format": args.get("format") or "full"},
    )
    message = data.get("message") if isinstance(data, dict) else None
    if not isinstance(message, dict):
        raise RuntimeError("Gmail returned an unreadable draft.")
    if (args.get("format") or "full") == "full":
        await _load_message_body(token, message)
    out = _readable_message(message, offset=offset)
    out["draft_id"] = data.get("id")
    return json.dumps(out, ensure_ascii=False)


async def _create_draft(token: str, args: Dict) -> str:
    msg, has_attachments = await _draft_message(args)
    thread_id = None
    if args.get("thread_message_id"):
        thread_id = await _thread_id_of(token, args["thread_message_id"])
    return await _submit(
        token, "POST", "users/me/drafts", msg,
        has_attachments=has_attachments, thread_id=thread_id, draft=True,
    )


async def _update_draft(token: str, args: Dict) -> str:
    msg, has_attachments = await _draft_message(args)
    return await _submit(
        token, "PUT", f"users/me/drafts/{_path_segment(args['draft_id'])}", msg,
        has_attachments=has_attachments, draft=True,
    )


async def _send_draft(token: str, args: Dict) -> str:
    return await _api(
        token, "POST", "users/me/drafts/send", body={"id": args["draft_id"]},
    )


async def _delete_draft(token: str, args: Dict) -> str:
    return await _api(token, "DELETE", f"users/me/drafts/{_path_segment(args['draft_id'])}")


# ── Threads ─────────────────────────────────────────────────────────────────

async def _list_threads(token: str, args: Dict) -> str:
    return await _api(
        token, "GET", "users/me/threads",
        params={
            "q": args["query"],
            "maxResults": _max_results(args.get("max_results")),
        },
    )


async def _get_thread(token: str, args: Dict) -> str:
    fmt = args.get("format") or "full"
    data = await _request(
        token, "GET", f"users/me/threads/{_path_segment(args['thread_id'])}",
        params={"format": fmt},
    )
    if not isinstance(data, dict):
        raise RuntimeError("Gmail returned an unreadable thread.")
    messages = [m for m in data.get("messages") or [] if isinstance(m, dict)]
    if fmt == "full":
        for message in messages:
            await _load_message_body(token, message)
        items = [
            (_message_fields(m), _message_body(m.get("payload") or {}))
            for m in messages
        ]
        projected = readable.thread_messages(items)
    else:
        projected = [_message_fields(m) for m in messages]
    return json.dumps({
        "thread_id": data.get("id"),
        "message_count": len(projected),
        "messages": projected,
    }, ensure_ascii=False)


async def _trash_thread(token: str, args: Dict) -> str:
    return await _api(
        token, "POST", f"users/me/threads/{_path_segment(args['thread_id'])}/trash",
    )


# ── Attachments ─────────────────────────────────────────────────────────────

async def _fetch_attachment(token: str, args: Dict) -> tuple[Dict[str, Any], bytes]:
    """Find an attachment by part id (or Gmail attachmentId) and fetch its bytes."""
    message_id = args["message_id"]
    wanted = str(args["attachment_id"]).strip()
    data = await _request(
        token, "GET", f"users/me/messages/{_path_segment(message_id)}",
        params={"format": "full"},
    )
    payload = data.get("payload") if isinstance(data, dict) else None
    part = next(
        (
            p for p in _walk_parts(payload or {})
            if not p.get("parts") and _is_attachment(p) and wanted in {
                str(p.get("partId") or ""),
                str((p.get("body") or {}).get("attachmentId") or ""),
            }
        ),
        None,
    )
    if part is None:
        raise RuntimeError(f"Attachment {wanted} not found on message {message_id}.")
    body = part.get("body") or {}
    if body.get("attachmentId"):
        fetched = await _request(
            token, "GET",
            f"users/me/messages/{_path_segment(message_id)}"
            f"/attachments/{_path_segment(body['attachmentId'])}",
        )
        encoded = fetched.get("data") if isinstance(fetched, dict) else None
    else:
        encoded = body.get("data")
    meta = {
        "message_id": message_id,
        "attachment_id": _attachment_ref(part),
        "filename": part.get("filename") or f"attachment-{_attachment_ref(part)}",
        "content_type": part.get("mimeType") or "application/octet-stream",
    }
    return meta, _decode_part_data(encoded)


async def _download_attachment(token: str, args: Dict) -> str:
    # Lossless: a cut base64 payload would be a corrupt file.
    meta, content = await _fetch_attachment(token, args)
    meta["size"] = len(content)
    meta["data"] = base64.urlsafe_b64encode(content).decode("ascii").rstrip("=")
    return json.dumps(meta, ensure_ascii=False)


async def _read_attachment(token: str, args: Dict) -> str:
    meta, content = await _fetch_attachment(token, args)
    result = await readable.read_attachment(
        data=content, filename=meta["filename"], content_type=meta["content_type"],
    )
    return json.dumps(
        {"message_id": meta["message_id"], "attachment_id": meta["attachment_id"], **result},
        ensure_ascii=False,
    )


async def _save_attachment_to_workspace(token: str, args: Dict) -> str:
    meta, content = await _fetch_attachment(token, args)
    saved = await readable.save_attachment(
        _call_context.get(),
        data=content,
        filename=meta["filename"],
        content_type=meta["content_type"],
        source={"message_id": meta["message_id"], "attachment_id": meta["attachment_id"]},
        tool_name="mcp__gmail__save_attachment_to_workspace",
    )
    return json.dumps(saved, ensure_ascii=False)


# ── Labels CRUD ─────────────────────────────────────────────────────────────

async def _list_labels(token: str, args: Dict) -> str:
    return await _api(token, "GET", "users/me/labels")


async def _create_label(token: str, args: Dict) -> str:
    body: Dict[str, Any] = {"name": args["name"]}
    if args.get("label_list_visibility"):
        body["labelListVisibility"] = args["label_list_visibility"]
    if args.get("message_list_visibility"):
        body["messageListVisibility"] = args["message_list_visibility"]
    return await _api(token, "POST", "users/me/labels", body=body)


async def _delete_label(token: str, args: Dict) -> str:
    return await _api(token, "DELETE", f"users/me/labels/{_path_segment(args['label_id'])}")


# ── Profile ─────────────────────────────────────────────────────────────────

async def _get_profile(token: str, args: Dict) -> str:
    return await _api(token, "GET", "users/me/profile")


_HANDLERS = {
    # Messages: read
    "list_messages": _list_messages,
    "get_message": _get_message,
    # Messages: write
    "send_message": _send_message,
    "reply_to_message": _reply_to_message,
    # Messages: status
    "mark_read": _mark_read,
    "mark_unread": _mark_unread,
    "archive_message": _archive_message,
    "mark_spam": _mark_spam,
    "trash_message": _trash_message,
    "untrash_message": _untrash_message,
    "batch_modify": _batch_modify,
    # Drafts
    "list_drafts": _list_drafts,
    "get_draft": _get_draft,
    "create_draft": _create_draft,
    "update_draft": _update_draft,
    "send_draft": _send_draft,
    "delete_draft": _delete_draft,
    # Threads
    "list_threads": _list_threads,
    "get_thread": _get_thread,
    "trash_thread": _trash_thread,
    # Attachments
    "read_attachment": _read_attachment,
    "save_attachment_to_workspace": _save_attachment_to_workspace,
    "download_attachment": _download_attachment,
    # Labels
    "list_labels": _list_labels,
    "create_label": _create_label,
    "delete_label": _delete_label,
    "add_label": _add_label,
    "remove_label": _remove_label,
    # Profile
    "get_profile": _get_profile,
}


# ── Schema helpers ───────────────────────────────────────────────────────────

def _tool_def(name: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": name,
        "description": spec["description"],
        "inputSchema": {
            "type": "object",
            "required": spec.get("required", []),
            "properties": spec.get("properties", {}),
        },
    }
