"""Outgoing email attachments shared by the mail MCP servers.

Every mail server that sends accepts the same ``attachments`` argument: up to
10 files and 20 MiB in all, 10 MiB each, where each item is either inline
bytes (``filename`` + ``data_base64``) or an authorized Workspace
``document_id``. Document references are resolved as the calling user before
any provider request, so a send never attaches a file that user cannot read.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from email import encoders
from email.mime.base import MIMEBase
from typing import Any, Dict, List

from packages.core.services.email_attachments import (
    MAX_EMAIL_ATTACHMENT_BYTES,
    MAX_EMAIL_ATTACHMENTS,
    MAX_EMAIL_ATTACHMENTS_TOTAL_BYTES,
    EmailAttachmentError,
)

ATTACHMENTS_SCHEMA: Dict[str, Any] = {
    "type": "array",
    "description": (
        "Optional MIME attachments (max 10 files / 20 MiB total). Each item uses "
        "either data_base64 plus filename, or an authorized Workspace document_id."
    ),
    "maxItems": MAX_EMAIL_ATTACHMENTS,
    "items": {
        "type": "object",
        "properties": {
            "filename": {"type": "string", "minLength": 1},
            "content_type": {
                "type": "string",
                "description": "MIME type; defaults to application/octet-stream.",
            },
            "data_base64": {"type": "string", "minLength": 1},
            "document_id": {
                "type": "string",
                "minLength": 1,
                "description": "Authorized local Workspace/Knowledge document to attach.",
            },
        },
        "oneOf": [
            {
                "required": ["document_id"],
                "not": {"required": ["data_base64"]},
            },
            {
                "required": ["filename", "data_base64"],
                "not": {"required": ["document_id"]},
            },
        ],
    },
}


@dataclass(frozen=True)
class OutgoingAttachment:
    filename: str
    maintype: str
    subtype: str
    data: bytes


def _check_list(attachments: Any) -> List[Any]:
    if attachments is None:
        return []
    if not isinstance(attachments, list):
        raise EmailAttachmentError("attachments must be an array.")
    if len(attachments) > MAX_EMAIL_ATTACHMENTS:
        raise EmailAttachmentError(
            f"At most {MAX_EMAIL_ATTACHMENTS} attachments are allowed."
        )
    return attachments


async def hydrate(attachments: Any, context: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Replace each ``document_id`` item with the document's bytes.

    ``context`` is the server's call context (``entity_id``, ``user_id`` and
    optional ``workspace_id``); the document must be readable by that user in
    that Workspace.
    """
    from packages.core.services import email_attachments

    hydrated: List[Dict[str, Any]] = []
    for index, item in enumerate(_check_list(attachments)):
        if not isinstance(item, dict):
            raise EmailAttachmentError(f"Attachment {index + 1} must be an object.")
        document_id = str(item.get("document_id") or "").strip()
        if not document_id:
            hydrated.append(dict(item))
            continue
        if item.get("data_base64") not in (None, ""):
            raise EmailAttachmentError(
                f"Attachment {index + 1} must use document_id or data_base64, not both."
            )
        hydrated.append(
            await email_attachments.load_workspace_document_email_attachment(
                entity_id=str(context.get("entity_id") or ""),
                user_id=str(context.get("user_id") or ""),
                workspace_id=str(context.get("workspace_id") or "") or None,
                document_id=document_id,
                filename=str(item.get("filename") or "") or None,
            )
        )
    return hydrated


def decode(attachments: Any) -> List[OutgoingAttachment]:
    """Validate hydrated items and enforce the per-file and total limits."""
    out: List[OutgoingAttachment] = []
    total = 0
    for index, item in enumerate(_check_list(attachments)):
        if not isinstance(item, dict):
            raise EmailAttachmentError(f"Attachment {index + 1} must be an object.")
        filename = str(item.get("filename") or "").strip()
        encoded = item.get("data_base64")
        if not filename or not isinstance(encoded, str):
            raise EmailAttachmentError(
                f"Attachment {index + 1} needs filename and data_base64."
            )
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise EmailAttachmentError(f"Attachment '{filename}' has invalid base64 data.")
        if len(data) > MAX_EMAIL_ATTACHMENT_BYTES:
            raise EmailAttachmentError(f"Attachment '{filename}' exceeds the 10 MiB limit.")
        total += len(data)
        if total > MAX_EMAIL_ATTACHMENTS_TOTAL_BYTES:
            raise EmailAttachmentError("Attachments exceed the 20 MiB total limit.")

        content_type = str(item.get("content_type") or "application/octet-stream")
        maintype, sep, subtype = content_type.partition("/")
        if not sep or not maintype or not subtype:
            raise EmailAttachmentError(
                f"Attachment '{filename}' has an invalid content_type."
            )
        out.append(OutgoingAttachment(filename, maintype, subtype, data))
    return out


def mime_part(attachment: OutgoingAttachment) -> MIMEBase:
    """A base64 attachment part for ``email.mime`` (compat32) messages."""
    part = MIMEBase(attachment.maintype, attachment.subtype)
    part.set_payload(attachment.data)
    encoders.encode_base64(part)
    # A non-ASCII filename is written RFC 2231-encoded.
    part.add_header("Content-Disposition", "attachment", filename=attachment.filename)
    return part
