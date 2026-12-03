"""Outlook Mail MCP server — in-process MCP for Microsoft Graph /me/messages.

Scopes used (request the subset your deployment needs):
  - Mail.Read         — read messages + folders
  - Mail.ReadWrite    — flag / move / mark read / labels
  - Mail.Send         — send / reply / forward

Auth: Microsoft Graph access_token (resolved + refreshed via
``_ms_auth.get_ms_access_token``).

Tool surface mirrors gmail.py so an agent can swap providers without
re-learning. Calling conventions stay close to Microsoft Graph
(``message_id`` is the Graph id, not the legacy MAPI Outlook id).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

from packages.core.ai.mcp import _email_message as readable

logger = logging.getLogger(__name__)

_API = "https://graph.microsoft.com/v1.0"
_MAX_CHARS = 12_000
_call_context = readable.CallContext("outlook_mcp_call_context")
set_call_context = _call_context.set
clear_call_context = _call_context.clear


def _path_segment(value: Any) -> str:
    """Encode an opaque Graph resource id as one URL path segment."""
    return quote(str(value), safe="")


# ── MCP Protocol ─────────────────────────────────────────────────────────────

_TOOLS: Dict[str, Dict[str, Any]] = {
    # ── Messages: read ────────────────────────────────────────────────────
    "list_messages": {
        "description": (
            "List Outlook mail messages. Use $filter for inbox-style "
            "queries: ``isRead eq false``, ``from/emailAddress/address eq 'x@y.com'``, "
            "``receivedDateTime ge 2026-04-01``."
        ),
        "required": [],
        "properties": {
            "filter": {"type": "string", "description": "OData $filter expression"},
            "search": {"type": "string", "description": "Microsoft Search KQL — alternative to filter for full-text"},
            "folder_id": {"type": "string", "description": "Restrict to a folder (default: inbox)"},
            "top": {"type": "integer", "description": "Max results (default 25, max 1000)"},
            "select": {"type": "string", "description": "Comma-separated fields to return (default: id,subject,from,receivedDateTime,isRead,bodyPreview)"},
        },
    },
    "get_message": {
        "description": (
            "Read one message by Graph id: sender, recipients, subject, date, the "
            "body as text and its attachments. A long body comes in pages; when "
            "next_offset is set, call again with that offset to read the rest."
        ),
        "required": ["message_id"],
        "properties": {
            "message_id": {"type": "string"},
            "select": {
                "type": "string",
                "description": "Comma-separated raw Graph fields to return instead of the readable message.",
            },
            "offset": {"type": "integer", "description": "Body character offset to continue from (default 0)."},
        },
    },
    # ── Messages: write ───────────────────────────────────────────────────
    "send_message": {
        "description": "Send a new email from the authenticated user.",
        "required": ["to", "subject", "body"],
        "properties": {
            "to": {"type": "string", "description": "Recipient email (or comma-separated)"},
            "subject": {"type": "string"},
            "body": {"type": "string", "description": "HTML or plain text body"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
            "body_type": {"type": "string", "enum": ["text", "html"], "description": "Default 'html'"},
        },
    },
    "reply_to_message": {
        "description": "Reply to a single message (Graph creates the threaded reply for you).",
        "required": ["message_id", "body"],
        "properties": {
            "message_id": {"type": "string"},
            "body": {"type": "string"},
            "reply_all": {"type": "boolean", "description": "Reply to all recipients (default: false)"},
        },
    },
    "forward_message": {
        "description": "Forward a message to one or more recipients.",
        "required": ["message_id", "to"],
        "properties": {
            "message_id": {"type": "string"},
            "to": {"type": "string", "description": "Comma-separated recipient emails"},
            "comment": {"type": "string", "description": "Optional note prepended to the forward"},
        },
    },
    # ── Drafts ────────────────────────────────────────────────────────────
    "create_draft": {
        "description": "Create an unsent draft for human review (use update_draft / send_draft to refine + send).",
        "required": ["to", "subject", "body"],
        "properties": {
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
            "body_type": {"type": "string", "enum": ["text", "html"]},
        },
    },
    "update_draft": {
        "description": "Replace draft fields (subject / body / recipients).",
        "required": ["draft_id"],
        "properties": {
            "draft_id": {"type": "string"},
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
            "body_type": {"type": "string", "enum": ["text", "html"]},
        },
    },
    "send_draft": {
        "description": "Send a previously-prepared draft.",
        "required": ["draft_id"],
        "properties": {"draft_id": {"type": "string"}},
    },
    "delete_draft": {
        "description": "Permanently delete a draft.",
        "required": ["draft_id"],
        "properties": {"draft_id": {"type": "string"}},
    },
    # ── Status ────────────────────────────────────────────────────────────
    "mark_read": {
        "description": "Mark a message as read.",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "mark_unread": {
        "description": "Mark a message as unread.",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "flag_message": {
        "description": "Flag (or unflag) a message for follow-up. ``status`` = flagged | complete | notFlagged.",
        "required": ["message_id"],
        "properties": {
            "message_id": {"type": "string"},
            "status": {"type": "string", "enum": ["flagged", "complete", "notFlagged"], "description": "Default 'flagged'"},
        },
    },
    "categorize": {
        "description": "Apply category labels to a message (Outlook's coloured-tag system).",
        "required": ["message_id", "categories"],
        "properties": {
            "message_id": {"type": "string"},
            "categories": {"type": "string", "description": "Comma-separated category names"},
        },
    },
    "move_message": {
        "description": "Move a message to a different folder. Use a folder id from list_folders or a well-known name (Inbox / Archive / DeletedItems / JunkEmail / SentItems / Drafts).",
        "required": ["message_id", "destination_folder_id"],
        "properties": {
            "message_id": {"type": "string"},
            "destination_folder_id": {"type": "string"},
        },
    },
    "delete_message": {
        "description": "Move a message to Deleted Items (recoverable for ~30 days from Outlook clients).",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    # ── Folders ───────────────────────────────────────────────────────────
    "list_folders": {
        "description": "List the user's mail folders (Inbox, Sent Items, Drafts, custom folders).",
        "required": [],
        "properties": {
            "top": {"type": "integer", "description": "Max results (default 50)"},
        },
    },
    "create_folder": {
        "description": "Create a new mail folder under the user's root (or under another folder if parent_folder_id is set).",
        "required": ["name"],
        "properties": {
            "name": {"type": "string"},
            "parent_folder_id": {"type": "string"},
        },
    },
    # ── Attachments ───────────────────────────────────────────────────────
    "list_attachments": {
        "description": "List attachments on a message (id, name, contentType, size, isInline).",
        "required": ["message_id"],
        "properties": {"message_id": {"type": "string"}},
    },
    "read_attachment": {
        "description": readable.READ_ATTACHMENT_DESCRIPTION,
        "required": ["message_id", "attachment_id"],
        "properties": {
            "message_id": {"type": "string"},
            "attachment_id": {"type": "string"},
        },
    },
    "save_attachment_to_workspace": {
        "description": readable.SAVE_ATTACHMENT_DESCRIPTION,
        "required": ["message_id", "attachment_id"],
        "properties": {
            "message_id": {"type": "string"},
            "attachment_id": {"type": "string"},
        },
    },
    "download_attachment": {
        "description": (
            readable.DOWNLOAD_ATTACHMENT_DESCRIPTION
            + " A forwarded email or calendar item comes back as a structured "
            "object instead of bytes."
        ),
        "required": ["message_id", "attachment_id"],
        "properties": {
            "message_id": {"type": "string"},
            "attachment_id": {"type": "string"},
        },
    },
    # ── User profile ──────────────────────────────────────────────────────
    "get_profile": {
        "description": "Get the authenticated user's mail profile (mail address, display name).",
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
            "Microsoft Graph access token is missing. Reconnect Microsoft on the Integration page."
        )

    handler = _HANDLERS.get(name)
    if not handler:
        return _error(f"Unknown tool: {name}")
    if not isinstance(arguments, dict):
        return _error("arguments must be an object")
    arguments = dict(arguments)

    spec = _TOOLS.get(name, {})
    missing = [p for p in spec.get("required", []) if _is_blank(arguments.get(p))]
    if missing:
        return _error(f"Missing required params: {', '.join(missing)}")

    for parameter in spec.get("required", []):
        value = arguments.get(parameter)
        if isinstance(value, str):
            arguments[parameter] = value.strip()

    try:
        text = await handler(token, arguments)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Outlook MCP tool %s failed", name)
        return _error(str(exc))


from packages.core.ai.mcp._http import mcp_err as _error  # noqa: E402, F401


# ── Microsoft Graph client ──────────────────────────────────────────────────

async def _api(
    token: str,
    method: str,
    path: str,
    body: Optional[Dict] = None,
    params: Optional[Dict] = None,
) -> str:
    data = await _request(token, method, path, body=body, params=params)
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
    """Call Graph and return the parsed JSON (or the raw text) uncut."""
    url = f"{_API}/{path.lstrip('/')}" if not path.startswith("http") else path
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.request(
            method, url, headers=headers, json=body, params=params or {},
        )

    if resp.status_code == 401:
        raise RuntimeError("Outlook auth failed. Reconnect Microsoft on the Integration page.")
    if resp.status_code == 403:
        raise RuntimeError(f"Outlook forbidden (scope or permissions): {resp.text[:300]}")
    if resp.status_code == 404:
        raise RuntimeError("Not found.")
    if resp.status_code in (202, 204):
        return {"success": True}
    if not resp.is_success:
        raise RuntimeError(f"Outlook API error ({resp.status_code}): {resp.text[:300]}")

    if not resp.text:
        return {"success": True}
    try:
        return resp.json()
    except Exception:
        return resp.text


def _to_recipients(value: Any) -> List[Dict[str, Dict[str, str]]]:
    """Normalise a `to/cc/bcc` value into Graph's ``[{emailAddress: {address}}]``
    list shape. Accepts a single email, comma-separated string, or list."""
    if not value:
        return []
    if isinstance(value, list):
        emails = [str(e).strip() for e in value if e]
    else:
        emails = [e.strip() for e in str(value).split(",") if e.strip()]
    return [{"emailAddress": {"address": e}} for e in emails]


def _build_message(args: Dict[str, Any]) -> Dict[str, Any]:
    msg: Dict[str, Any] = {
        "subject": args["subject"],
        "body": {
            "contentType": (args.get("body_type") or "html").lower(),
            "content": args["body"],
        },
        "toRecipients": _to_recipients(args["to"]),
    }
    if args.get("cc"):
        msg["ccRecipients"] = _to_recipients(args["cc"])
    if args.get("bcc"):
        msg["bccRecipients"] = _to_recipients(args["bcc"])
    return msg


def _top(value: Any, *, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("top must be an integer between 1 and 1000")
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("top must be an integer between 1 and 1000") from exc
    if count < 1:
        raise ValueError("top must be at least 1")
    return min(count, 1000)


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


# ── Tool handlers ───────────────────────────────────────────────────────────

# Messages: read

async def _list_messages(token: str, args: Dict) -> str:
    folder_id = args.get("folder_id") or "inbox"
    params: Dict[str, Any] = {
        "$top": _top(args.get("top"), default=25),
        "$select": args.get("select") or "id,subject,from,toRecipients,receivedDateTime,isRead,bodyPreview,hasAttachments",
        "$orderby": "receivedDateTime DESC",
    }
    if args.get("filter"):
        params["$filter"] = args["filter"]
    if args.get("search"):
        # $search is mutually exclusive with both $filter and $orderby on Graph.
        params.pop("$filter", None)
        params.pop("$orderby", None)
        params["$search"] = f'"{args["search"]}"'
    return await _api(
        token, "GET", f"me/mailFolders/{_path_segment(folder_id)}/messages", params=params,
    )


def _addresses(value: Any) -> str:
    items = value if isinstance(value, list) else [value] if value else []
    out = []
    for item in items:
        address = item.get("emailAddress") if isinstance(item, dict) else None
        address = address if isinstance(address, dict) else {}
        name, email = address.get("name") or "", address.get("address") or ""
        out.append(f"{name} <{email}>" if name and email and name != email else email or name)
    return ", ".join(part for part in out if part)


async def _get_message(token: str, args: Dict) -> str:
    message_path = f"me/messages/{_path_segment(args['message_id'])}"
    if args.get("select"):
        return await _api(token, "GET", message_path, params={"$select": args["select"]})
    offset = readable.page_offset(args.get("offset"))
    data = await _request(token, "GET", message_path)
    if not isinstance(data, dict):
        raise RuntimeError("Outlook returned an unreadable message.")
    attachments: List[Dict[str, Any]] = []
    if data.get("hasAttachments"):
        listed = await _request(
            token, "GET", f"{message_path}/attachments",
            params={"$select": "id,name,contentType,size,isInline"},
        )
        attachments = [
            {
                "attachment_id": item.get("id"),
                "filename": item.get("name") or "attachment",
                "content_type": item.get("contentType") or "application/octet-stream",
                "size": item.get("size") or 0,
                "inline": bool(item.get("isInline")),
            }
            for item in (listed.get("value") if isinstance(listed, dict) else None) or []
            if isinstance(item, dict)
        ]
    body = data.get("body") if isinstance(data.get("body"), dict) else {}
    content = str(body.get("content") or "")
    is_html = str(body.get("contentType") or "").lower() == "html"
    fields = {
        "message_id": data.get("id"),
        "conversation_id": data.get("conversationId"),
        "from": _addresses(data.get("from")),
        "to": _addresses(data.get("toRecipients")),
        "cc": _addresses(data.get("ccRecipients")),
        "subject": data.get("subject") or "",
        "date": data.get("receivedDateTime") or data.get("sentDateTime") or "",
        "is_read": data.get("isRead"),
        "attachments": attachments,
    }
    text = readable.body_text("" if is_html else content, content if is_html else "")
    return json.dumps(readable.paged_message(fields, text, offset=offset), ensure_ascii=False)


# Messages: write

async def _send_message(token: str, args: Dict) -> str:
    body = {"message": _build_message(args), "saveToSentItems": True}
    return await _api(token, "POST", "me/sendMail", body=body)


async def _reply_to_message(token: str, args: Dict) -> str:
    endpoint = "replyAll" if args.get("reply_all") else "reply"
    return await _api(
        token, "POST", f"me/messages/{_path_segment(args['message_id'])}/{endpoint}",
        body={"comment": args["body"]},
    )


async def _forward_message(token: str, args: Dict) -> str:
    body: Dict[str, Any] = {"toRecipients": _to_recipients(args["to"])}
    if args.get("comment"):
        body["comment"] = args["comment"]
    return await _api(
        token, "POST", f"me/messages/{_path_segment(args['message_id'])}/forward", body=body,
    )


# Drafts

async def _create_draft(token: str, args: Dict) -> str:
    return await _api(token, "POST", "me/messages", body=_build_message(args))


async def _update_draft(token: str, args: Dict) -> str:
    body: Dict[str, Any] = {}
    if args.get("subject"):
        body["subject"] = args["subject"]
    if args.get("body"):
        body["body"] = {
            "contentType": (args.get("body_type") or "html").lower(),
            "content": args["body"],
        }
    if args.get("to"):
        body["toRecipients"] = _to_recipients(args["to"])
    if args.get("cc"):
        body["ccRecipients"] = _to_recipients(args["cc"])
    if args.get("bcc"):
        body["bccRecipients"] = _to_recipients(args["bcc"])
    if not body:
        return "No fields to update — pass to / subject / body / cc / bcc"
    return await _api(
        token, "PATCH", f"me/messages/{_path_segment(args['draft_id'])}", body=body,
    )


async def _send_draft(token: str, args: Dict) -> str:
    return await _api(token, "POST", f"me/messages/{_path_segment(args['draft_id'])}/send")


async def _delete_draft(token: str, args: Dict) -> str:
    return await _api(token, "DELETE", f"me/messages/{_path_segment(args['draft_id'])}")


# Status

async def _mark_read(token: str, args: Dict) -> str:
    return await _api(
        token, "PATCH", f"me/messages/{_path_segment(args['message_id'])}",
        body={"isRead": True},
    )


async def _mark_unread(token: str, args: Dict) -> str:
    return await _api(
        token, "PATCH", f"me/messages/{_path_segment(args['message_id'])}",
        body={"isRead": False},
    )


async def _flag_message(token: str, args: Dict) -> str:
    status = (args.get("status") or "flagged").strip()
    if status not in ("flagged", "complete", "notFlagged"):
        return "status must be flagged | complete | notFlagged"
    return await _api(
        token, "PATCH", f"me/messages/{_path_segment(args['message_id'])}",
        body={"flag": {"flagStatus": status}},
    )


async def _categorize(token: str, args: Dict) -> str:
    raw = args["categories"]
    cats = raw if isinstance(raw, list) else [c.strip() for c in str(raw).split(",") if c.strip()]
    return await _api(
        token, "PATCH", f"me/messages/{_path_segment(args['message_id'])}",
        body={"categories": cats},
    )


async def _move_message(token: str, args: Dict) -> str:
    return await _api(
        token, "POST", f"me/messages/{_path_segment(args['message_id'])}/move",
        body={"destinationId": args["destination_folder_id"]},
    )


async def _delete_message(token: str, args: Dict) -> str:
    return await _api(token, "DELETE", f"me/messages/{_path_segment(args['message_id'])}")


# Folders

async def _list_folders(token: str, args: Dict) -> str:
    return await _api(
        token, "GET", "me/mailFolders",
        params={"$top": _top(args.get("top"), default=50)},
    )


async def _create_folder(token: str, args: Dict) -> str:
    body = {"displayName": args["name"]}
    parent = args.get("parent_folder_id")
    path = (
        f"me/mailFolders/{_path_segment(parent)}/childFolders" if parent
        else "me/mailFolders"
    )
    return await _api(token, "POST", path, body=body)


# Attachments

async def _list_attachments(token: str, args: Dict) -> str:
    return await _api(
        token, "GET", f"me/messages/{_path_segment(args['message_id'])}/attachments",
        params={"$select": "id,name,contentType,size,isInline"},
    )


async def _fetch_attachment(token: str, args: Dict) -> Any:
    return await _request(
        token, "GET",
        f"me/messages/{_path_segment(args['message_id'])}/attachments/{_path_segment(args['attachment_id'])}",
    )


async def _download_attachment(token: str, args: Dict) -> str:
    # Lossless: a cut contentBytes payload would be a corrupt file.
    data = await _fetch_attachment(token, args)
    return data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)


async def _fetch_file_attachment(token: str, args: Dict) -> tuple[Dict[str, Any], bytes]:
    data = await _fetch_attachment(token, args)
    encoded = data.get("contentBytes") if isinstance(data, dict) else None
    if not encoded:
        raise RuntimeError(
            "This attachment is a forwarded email or calendar item, not a file; "
            "read it with download_attachment."
        )
    try:
        content = base64.b64decode(str(encoded), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError("Downloaded attachment data is invalid.") from exc
    return data, content


async def _read_attachment(token: str, args: Dict) -> str:
    data, content = await _fetch_file_attachment(token, args)
    result = await readable.read_attachment(
        data=content,
        filename=str(data.get("name") or "attachment"),
        content_type=str(data.get("contentType") or "application/octet-stream"),
    )
    return json.dumps(
        {"message_id": args["message_id"], "attachment_id": args["attachment_id"], **result},
        ensure_ascii=False,
    )


async def _save_attachment_to_workspace(token: str, args: Dict) -> str:
    data, content = await _fetch_file_attachment(token, args)
    saved = await readable.save_attachment(
        _call_context.get(),
        data=content,
        filename=str(data.get("name") or "attachment"),
        content_type=str(data.get("contentType") or "application/octet-stream"),
        source={"message_id": args["message_id"], "attachment_id": args["attachment_id"]},
        tool_name="mcp__outlook__save_attachment_to_workspace",
    )
    return json.dumps(saved, ensure_ascii=False)


# User profile

async def _get_profile(token: str, args: Dict) -> str:
    return await _api(
        token, "GET", "me",
        params={"$select": "id,displayName,mail,userPrincipalName,jobTitle,preferredLanguage"},
    )


_HANDLERS = {
    "list_messages": _list_messages,
    "get_message": _get_message,
    "send_message": _send_message,
    "reply_to_message": _reply_to_message,
    "forward_message": _forward_message,
    "create_draft": _create_draft,
    "update_draft": _update_draft,
    "send_draft": _send_draft,
    "delete_draft": _delete_draft,
    "mark_read": _mark_read,
    "mark_unread": _mark_unread,
    "flag_message": _flag_message,
    "categorize": _categorize,
    "move_message": _move_message,
    "delete_message": _delete_message,
    "list_folders": _list_folders,
    "create_folder": _create_folder,
    "list_attachments": _list_attachments,
    "read_attachment": _read_attachment,
    "save_attachment_to_workspace": _save_attachment_to_workspace,
    "download_attachment": _download_attachment,
    "get_profile": _get_profile,
}


# ── Schema helpers ──────────────────────────────────────────────────────────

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
