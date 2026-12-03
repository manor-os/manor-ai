"""Document endpoints — CRUD, groups, file upload/download."""
from __future__ import annotations

import asyncio
import base64
import binascii
import heapq
import hashlib
import io
import json
import logging
import os
import re
import shutil
import struct
import tempfile
import time
import urllib.parse
import zipfile
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, UploadFile, File, Form
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database_runtime import release_read_transaction
from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.models.document import Document, DocumentFolder, DocumentGroup, VectorStatus
from packages.core.config import get_settings
from packages.core.services.document_service import (
    DocumentMutationConflictError,
    create_document, delete_document,
    rename_document, list_documents,
    list_groups, create_group, add_document_to_group, add_documents_to_group,
    create_workspace_knowledge_group, mark_workspace_knowledge_changed,
    trigger_reindex,
    get_document_content, get_document_for_read, get_document_for_update,
    save_document_content, save_document_file,
    upsert_document_by_fs_path,
)
from packages.core.services.document_access import (
    DocumentAccessContext,
    ResourcePolicyMutationConflictError,
    document_entity_is_unavailable,
    knowledge_entity_is_unavailable,
    effective_document_capabilities_for_user,
    folder_grant_capabilities_for_user,
    get_visible_document,
    _filter_readable_local_documents,
    list_visible_documents,
    lock_folder_policy_boundaries,
    partition_documents_by_capability,
    user_has_document_capability,
    user_has_folder_capability,
    user_owns_workspace_document,
    user_owns_workspace_folder,
    workspace_folder_capabilities_for_user,
    user_can_read_folder,
    visible_document_counts_by_folder,
    visible_storage_usage,
)
from packages.core.services.workspace_access import (
    lock_workspace_access_boundary,
    readable_workspace_ids_for_user,
    user_can_manage_workspace,
)
from packages.core.services.version_service import (
    create_version, list_versions,
    DocumentRestoreConflict,
    trash_document, restore_document, list_trash, empty_trash,
)
from packages.core.services.document_metadata import merge_document_metadata
from packages.core.services.document_review import review_badge
from packages.core.services.media_urls import MediaUrlSigner, signer_for_request
from packages.core.services.entity_fs import (
    EntityFilesystemBusyError,
    EntityFilesystemError,
    EntityFilesystemStaleWriteError,
)
from packages.core.services.document_ai_draft import generate_document_ai_draft_content
from packages.core.services.knowledge_hot_cache import (
    cache_document_blob,
    cache_document_blob_from_path,
    cache_document_text,
    document_hot_cache_key,
    get_cached_document_blob,
    get_cached_document_text,
)
from packages.core.services.actor_authorization import AuthenticatedUserCredential
from packages.core.services.permission_gate import (
    DocumentDownloadNotAllowed,
    ResourcePermissionGate,
)
from packages.core.ai.runtime import runtime_text_completion_platform_configured
from apps.api.deps import enforce_plan_resource, get_current_user, require_plan
from apps.api.errors import CodedError
from apps.api.file_responses import EntitySnapshotFileResponse, entity_filesystem_read_boundary
from packages.core.models.permission import Capability
from packages.core.services.resource_grant_policy import ResourceGrantPolicyFactory
from packages.core.permissions import (
    Permission,
    check_effective_user_permission,
    effective_user_has_permission,
)

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])
settings = get_settings()
logger = logging.getLogger(__name__)

PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
STALE_FILE_INTEGRITY_STATUSES = {"missing", "invalid_path", "unavailable", "error"}
USER_ROOT_DOCUMENT_DEFAULT_VISIBILITY = "private"
AI_DRAFT_CANCELLED_BY_TRASH = "ai_draft_generation_cancelled_by_trash"


def _is_unrecoverable_ai_draft(doc: Document) -> bool:
    metadata = doc.metadata_ if isinstance(doc.metadata_, dict) else {}
    return (
        doc.source == "ai-draft"
        and not doc.fs_path
        and not metadata.get("content_text")
    )


class DocumentResponse(BaseModel):
    id: str
    entity_id: str
    name: str
    fs_path: str | None = None
    display_path: str | None = None
    file_size: int | None = None
    file_type: str | None = None
    mime_type: str | None = None
    source: str = "upload"
    vector_status: str = VectorStatus.PENDING
    indexing_progress: dict | None = None
    created_by: str | None = None
    folder_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    # ── Permission-v1 fields (see docs/PERMISSIONS_DESIGN_ZH.md §13) ─────
    visibility: str | None = None
    classification: str | None = None
    owner_id: str | None = None
    client_visible: bool | None = None
    pii_detected: bool | None = None
    quarantine_status: str | None = None
    editor_recipe_document_id: str | None = None
    editor_recipe_path: str | None = None
    editor_recipe_name: str | None = None
    # What the file is, in one line, when its name may not say: the prompt that made it or what
    # media analysis heard or saw in it.
    hint: str | None = None
    # A person's verdict on the file and what replaced it, in one line (services/document_review).
    review: str | None = None
    # Signed manor-media URL of the ``thumb`` variant; only on browser-session
    # list responses (services/media_urls). Absent means use /thumbnail.
    thumbnail_url: str | None = None
    current_user_capabilities: list[str] = Field(default_factory=list)
    # Set while browsing a home several owners have (``_home_owner``).
    home_owner: dict[str, str] | None = None


class DocumentListResponse(BaseModel):
    items: list[DocumentResponse]
    total: int
    # Recursive totals for the current location — include files nested in
    # subfolders, not just the direct children on this page.
    total_files: int = 0
    total_size: int = 0
    # Entity-wide plan storage status, so the UI can warn/disable "add" actions
    # before the user hits a 402. ``storage_limit_mb`` is null when unlimited.
    storage_used_mb: float | None = None
    storage_limit_mb: float | None = None


class DocumentContentMatch(BaseModel):
    document: DocumentResponse
    score: float
    snippet: str


class DocumentContentSearchResponse(BaseModel):
    items: list[DocumentContentMatch]
    # Documents read for this query; ``partial`` means the scan stopped at its
    # document or time bound before covering every visible document.
    scanned: int
    partial: bool


class DocumentIndexingStatusResponse(BaseModel):
    """Small polling payload for Knowledge indexing progress."""

    id: str
    vector_status: str
    indexing_progress: dict | None = None


class DocumentGroupResponse(BaseModel):
    id: str
    entity_id: str
    name: str
    workspace_id: str | None = None


class DocumentVersionResponse(BaseModel):
    id: str
    document_id: str
    version_number: int
    name: str
    fs_path: str | None = None
    file_size: int | None = None
    content_sha256: str | None = None
    change_summary: str | None = None
    created_by: str | None = None
    created_at: str | None = None


class CreateVersionRequest(BaseModel):
    change_summary: str | None = None


class CreateGroupRequest(BaseModel):
    name: str
    workspace_id: str | None = None


class SaveContentRequest(BaseModel):
    content: str
    save_session_id: str | None = Field(default=None, min_length=1, max_length=128)
    save_sequence: int | None = Field(default=None, ge=1, le=9_007_199_254_740_991)

    @model_validator(mode="after")
    def validate_save_intent(self):
        if (self.save_session_id is None) != (self.save_sequence is None):
            raise ValueError("save_session_id and save_sequence must be provided together")
        return self


class RenameDocumentRequest(BaseModel):
    name: str


_DOCUMENT_CAPABILITY_ORDER = [
    Capability.VIEW,
    Capability.VIEW_REDACTED,
    Capability.COMMENT,
    Capability.EDIT,
    Capability.UPLOAD_TO,
    Capability.DOWNLOAD,
    Capability.PRINT,
    Capability.MANAGE_METADATA,
    Capability.SHARE_INTERNAL,
    Capability.SHARE_EXTERNAL,
    Capability.RECLASSIFY,
    Capability.DELETE,
    Capability.GRANT_ACCESS,
]
_DOCUMENT_OWNER_CAPABILITIES = set(_DOCUMENT_CAPABILITY_ORDER) - {Capability.UPLOAD_TO}
_FOLDER_OWNER_CAPABILITIES = set(_DOCUMENT_CAPABILITY_ORDER)


_ORDERED_CAPABILITIES = frozenset(_DOCUMENT_CAPABILITY_ORDER)


def _ordered_capabilities(capabilities: set[str]) -> list[str]:
    ordered = [capability for capability in _DOCUMENT_CAPABILITY_ORDER if capability in capabilities]
    ordered.extend(sorted(capability for capability in capabilities if capability not in _ORDERED_CAPABILITIES))
    return ordered


def _doc_resp(
    d,
    *,
    current_user_capabilities: set[str] | None = None,
    display_path: str | None = None,
    media_signer: MediaUrlSigner | None = None,
) -> DocumentResponse:
    meta = d.metadata_ if hasattr(d, "metadata_") else None
    # Mutation handlers may return an ORM instance after a commit, where
    # ``updated_at`` is expired. Reading through ``__dict__`` avoids triggering
    # async lazy-loading while still exposing the value for fully loaded rows.
    loaded_updated_at = getattr(d, "__dict__", {}).get("updated_at")
    indexing = meta.get("indexing") if isinstance(meta, dict) else None
    artifact_meta = meta.get("artifact") if isinstance(meta, dict) else None
    generation_meta = meta.get("generation") if isinstance(meta, dict) else None
    artifact_meta = artifact_meta if isinstance(artifact_meta, dict) else {}
    generation_meta = generation_meta if isinstance(generation_meta, dict) else {}
    return DocumentResponse(
        id=d.id, entity_id=d.entity_id, name=d.name,
        fs_path=d.fs_path, display_path=display_path or d.fs_path, file_size=d.file_size,
        file_type=d.file_type, mime_type=d.mime_type,
        source=d.source, vector_status=d.vector_status,
        indexing_progress=indexing,
        created_by=d.created_by, folder_id=d.folder_id,
        created_at=d.created_at.isoformat() if d.created_at else None,
        updated_at=loaded_updated_at.isoformat() if loaded_updated_at else None,
        # ── Permission-v1 fields ─────────────────────────────────────────
        visibility=getattr(d, "visibility", None),
        classification=getattr(d, "classification", None),
        owner_id=getattr(d, "owner_id", None),
        client_visible=getattr(d, "client_visible", None),
        pii_detected=getattr(d, "pii_detected", None),
        quarantine_status=getattr(d, "quarantine_status", None),
        editor_recipe_document_id=artifact_meta.get("editor_recipe_document_id") or generation_meta.get("editor_recipe_document_id"),
        editor_recipe_path=artifact_meta.get("editor_recipe_path") or generation_meta.get("editor_recipe_path"),
        editor_recipe_name=artifact_meta.get("editor_recipe_name") or generation_meta.get("editor_recipe_name"),
        hint=_document_hint(meta),
        review=review_badge(meta, getattr(d, "__dict__", {}).get("content_sha256")),
        thumbnail_url=media_signer.thumbnail_url(d) if media_signer is not None else None,
        current_user_capabilities=_ordered_capabilities(current_user_capabilities or set()),
    )


def _document_hint(meta: Any) -> str | None:
    """One short line saying what a file is: its generation prompt, else what media analysis found."""
    if not isinstance(meta, dict):
        return None
    generation = meta.get("generation") if isinstance(meta.get("generation"), dict) else {}
    text = str(generation.get("prompt") or "").strip()
    if not text:
        analysis = meta.get("media_analysis") if isinstance(meta.get("media_analysis"), dict) else {}
        text = str(analysis.get("summary_en") or analysis.get("summary_zh") or "").strip()
    # A prompt often opens with "Title: …."; the words after it say what was made.
    text = re.sub(r"^title:\s*[^.\n]*[.\n]\s*", "", text, flags=re.IGNORECASE)
    line = re.split(r"(?<=[.!?。！？])\s|\n", text, maxsplit=1)[0].strip()
    return (line[:117].rstrip() + "…") if len(line) > 120 else (line or None)


async def _doc_resp_for_user(
    db: AsyncSession,
    d,
    user: User,
    access_ctx: DocumentAccessContext | None = None,
    *,
    media_signer: MediaUrlSigner | None = None,
    artifact_folder_names: dict[str, str] | None = None,
) -> DocumentResponse:
    if access_ctx is not None:
        capabilities = await access_ctx.effective_document_capabilities(db, d)
        can_manage = (
            access_ctx.is_admin
            or getattr(d, "owner_id", None) == user.id
            or getattr(d, "created_by", None) == user.id
            or access_ctx.owns_workspace_document(d)
        )
    else:
        capabilities = await effective_document_capabilities_for_user(
            db,
            document=d,
            user_id=user.id,
            role=user.role,
        )
        can_manage = await _can_manage_document(db, user, d)
    if can_manage:
        capabilities.update(_DOCUMENT_OWNER_CAPABILITIES)
    display_path = None
    from packages.core.services.workspace_artifacts import (
        artifact_folder_id_from_entity_storage_path,
        workspace_artifact_display_path,
    )
    artifact_folder_id = artifact_folder_id_from_entity_storage_path(
        getattr(d, "fs_path", None)
    )
    if artifact_folder_id:
        from packages.core.models.document import DocumentFolder

        folder_name = (
            artifact_folder_names.get(artifact_folder_id)
            if artifact_folder_names is not None
            else (await db.execute(
                select(DocumentFolder.name).where(
                    DocumentFolder.id == artifact_folder_id,
                    DocumentFolder.entity_id == d.entity_id,
                ).limit(1)
            )).scalar_one_or_none()
        )
        display_path = workspace_artifact_display_path(
            d.fs_path,
            artifact_folder_id=artifact_folder_id,
            display_folder_name=folder_name,
        )
    return _doc_resp(
        d,
        current_user_capabilities=capabilities,
        display_path=display_path,
        media_signer=media_signer,
    )


async def _artifact_folder_names(db: AsyncSession, entity_id: str, documents) -> dict[str, str]:
    """Names of the Workspace artifact folders these Documents live in, read at once."""
    from packages.core.models.document import DocumentFolder
    from packages.core.services.workspace_artifacts import artifact_folder_id_from_entity_storage_path

    folder_ids = {
        folder_id
        for document in documents
        if (folder_id := artifact_folder_id_from_entity_storage_path(getattr(document, "fs_path", None)))
    }
    if not folder_ids:
        return {}
    rows = await db.execute(
        select(DocumentFolder.id, DocumentFolder.name).where(
            DocumentFolder.id.in_(folder_ids),
            DocumentFolder.entity_id == entity_id,
        )
    )
    return {str(folder_id): name for folder_id, name in rows.all()}


async def _can_manage_document(db: AsyncSession, user: User, doc) -> bool:
    if await effective_user_has_permission(db, user, Permission.DOCS_MANAGE_ALL):
        return True
    if getattr(doc, "owner_id", None) == user.id:
        return True
    if await user_owns_workspace_document(db, document=doc, user_id=user.id):
        return True
    # Historical rows may store the immutable user id in created_by. Mutable
    # email/display-name audit labels must never grant authorization.
    return getattr(doc, "created_by", None) == user.id


async def _can_use_document_capability(
    db: AsyncSession,
    user: User,
    doc,
    capabilities: set[str],
) -> bool:
    if await document_entity_is_unavailable(db, doc):
        return False
    if await _can_manage_document(db, user, doc):
        return True
    return await user_has_document_capability(
        db,
        document=doc,
        user_id=user.id,
        capabilities=capabilities,
    )


async def _can_use_document_capability_from_context(
    db: AsyncSession,
    user: User,
    doc,
    capabilities: set[str],
    access_ctx: DocumentAccessContext,
) -> bool:
    """Batched equivalent of ``_can_use_document_capability`` for lists."""
    if access_ctx.document_entity_is_unavailable(doc):
        return False
    if (
        access_ctx.is_admin
        or getattr(doc, "owner_id", None) == user.id
        or getattr(doc, "created_by", None) == user.id
    ):
        return True
    granted = await access_ctx.effective_document_capabilities(db, doc)
    return bool(granted.intersection(capabilities))


async def _require_document_capability(
    db: AsyncSession,
    user: User,
    doc,
    capabilities: set[str],
    message: str,
) -> None:
    if await document_entity_is_unavailable(db, doc, for_update=True):
        raise HTTPException(404, "Document not found")
    if not await _can_use_document_capability(db, user, doc, capabilities):
        raise HTTPException(403, message)


def _document_mutation_authorizer(
    user: User,
    capabilities: set[str],
    message: str,
):
    """Build the final authorization check run under document mutation locks."""

    async def authorize(db: AsyncSession, document) -> None:
        await _require_document_capability(
            db,
            user,
            document,
            capabilities,
            message,
        )

    return authorize


async def _can_delete_document(
    db: AsyncSession,
    user: User,
    doc,
) -> bool:
    if await effective_user_has_permission(db, user, Permission.DOCS_MANAGE_ALL):
        return True
    if (
        getattr(doc, "owner_id", None) == user.id
        or getattr(doc, "created_by", None) == user.id
    ) and await effective_user_has_permission(db, user, Permission.DOCS_DELETE):
        return True
    return await _can_use_document_capability(
        db,
        user,
        doc,
        {Capability.DELETE},
    )


async def _require_document_delete(
    db: AsyncSession,
    user: User,
    doc,
    message: str,
) -> None:
    if await document_entity_is_unavailable(db, doc, for_update=True):
        raise HTTPException(404, "Document not found")
    if not await _can_delete_document(db, user, doc):
        raise HTTPException(403, message)


async def _require_document_upload(
    db: AsyncSession,
    user: User,
) -> None:
    await check_effective_user_permission(db, user, Permission.DOCS_UPLOAD)


async def _can_manage_folder(
    db: AsyncSession,
    user: User,
    folder,
) -> bool:
    if await effective_user_has_permission(db, user, Permission.DOCS_MANAGE_ALL):
        return True
    if await user_owns_workspace_folder(db, folder=folder, user_id=user.id):
        return True
    if getattr(folder, "owner_id", None) == user.id:
        return True
    capabilities = await folder_grant_capabilities_for_user(
        db, entity_id=user.entity_id, folder_id=folder.id, user_id=user.id,
    )
    return ResourceGrantPolicyFactory.create("document_folder").allowed_capabilities.issubset(capabilities)


async def _require_folder_manager(
    db: AsyncSession,
    user: User,
    folder,
) -> None:
    try:
        locked_folders, _workspaces = await lock_folder_policy_boundaries(
            db,
            entity_id=user.entity_id,
            folder_ids={folder.id},
        )
    except ResourcePolicyMutationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    if await knowledge_entity_is_unavailable(db, user.entity_id):
        raise HTTPException(404, "Folder not found")
    if not await _can_manage_folder(db, user, locked_folders[folder.id]):
        raise HTTPException(
            403,
            "Only the folder owner, a Co-owner, or a user with global document management permission can modify this folder",
        )


async def _require_folder_managers(
    db: AsyncSession,
    user: User,
    folders: list,
) -> dict[str, object]:
    try:
        locked_folders, _workspaces = await lock_folder_policy_boundaries(
            db,
            entity_id=user.entity_id,
            folder_ids={folder.id for folder in folders},
        )
    except ResourcePolicyMutationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    if await knowledge_entity_is_unavailable(db, user.entity_id):
        raise HTTPException(404, "Folder not found")
    for folder in locked_folders.values():
        if not await _can_manage_folder(db, user, folder):
            raise HTTPException(
                403,
                "Only the folder owner, a Co-owner, or a user with global document management permission can modify this folder",
            )
    return locked_folders


async def _can_use_folder_capability(
    db: AsyncSession,
    user: User,
    folder,
    capabilities: set[str],
) -> bool:
    workspace_binding = await _workspace_storage_for_folder(
        db, entity_id=user.entity_id, folder_id=getattr(folder, "id", None),
    )
    if workspace_binding:
        from packages.core.services.workspace_access import user_can_write_workspace_artifacts

        return await user_can_write_workspace_artifacts(
            db,
            workspace_id=workspace_binding.workspace_id,
            user_id=user.id,
            entity_role=user.role,
        )
    if await _can_manage_folder(db, user, folder):
        return True
    return await user_has_folder_capability(
        db,
        entity_id=user.entity_id,
        folder_id=getattr(folder, "id", None),
        user_id=user.id,
        capabilities=capabilities,
    )


async def _require_folder_capability(
    db: AsyncSession,
    user: User,
    folder,
    capabilities: set[str],
    message: str,
) -> None:
    try:
        locked_folders, _workspaces = await lock_folder_policy_boundaries(
            db,
            entity_id=user.entity_id,
            folder_ids={folder.id},
        )
    except ResourcePolicyMutationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    if await knowledge_entity_is_unavailable(db, user.entity_id):
        raise HTTPException(404, "Folder not found")
    if not await _can_use_folder_capability(
        db,
        user,
        locked_folders[folder.id],
        capabilities,
    ):
        raise HTTPException(403, message)


async def _require_document_group_manager(
    db: AsyncSession,
    user: User,
    group_id: str,
) -> DocumentGroup:
    """Lock a Group and its active Workspace before changing membership."""
    group = (await db.execute(
        select(DocumentGroup).where(
            DocumentGroup.id == group_id,
            DocumentGroup.entity_id == user.entity_id,
        ).limit(1)
    )).scalar_one_or_none()
    if group is None:
        raise HTTPException(404, "Document group not found")
    workspace_id = str(group.workspace_id or "").strip()
    if workspace_id:
        workspace = await lock_workspace_access_boundary(
            db,
            workspace_id=workspace_id,
            entity_id=user.entity_id,
        )
        if workspace is None or workspace.deleted_at is not None:
            raise HTTPException(404, "Document group not found")
        if not await user_can_manage_workspace(
            db,
            workspace_id=workspace_id,
            user_id=user.id,
            entity_role=user.role,
        ):
            raise HTTPException(403, "Only Workspace owners/admins can modify this group")
    locked_group = (await db.execute(
        select(DocumentGroup).where(
            DocumentGroup.id == group_id,
            DocumentGroup.entity_id == user.entity_id,
        ).with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if locked_group is None or str(locked_group.workspace_id or "").strip() != workspace_id:
        raise HTTPException(409, "Document group changed during the request; please retry")
    return locked_group


def _mark_document_file_available(doc, *, source: str) -> bool:
    meta = doc.metadata_ if isinstance(getattr(doc, "metadata_", None), dict) else {}
    integrity = meta.get("file_integrity")
    if not isinstance(integrity, dict):
        return False

    status = str(integrity.get("status") or "").lower()
    if status not in STALE_FILE_INTEGRITY_STATUSES and integrity.get("recoverable") is not False:
        return False

    updated_meta = dict(meta)
    updated_integrity = dict(integrity)
    updated_integrity.update(
        {
            "status": "ok",
            "resolved_from": source,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    updated_integrity.pop("recoverable", None)
    updated_integrity.pop("error", None)
    updated_meta["file_integrity"] = updated_integrity
    doc.metadata_ = updated_meta
    if doc.vector_status == VectorStatus.FAILED:
        doc.vector_status = VectorStatus.PENDING
    return True


def _safe_visible_filename(raw_name: str | None, default: str = "upload") -> str:
    """Return a basename that is safe to expose as a Knowledge document."""
    from packages.core.services.knowledge_visibility import is_user_visible_path, normalize_rel_path

    raw = normalize_rel_path(raw_name or default)
    if not raw or raw.startswith("../") or "/../" in f"/{raw}/":
        raise HTTPException(400, "Invalid filename")
    filename = os.path.basename(raw) or default
    if not is_user_visible_path(filename):
        raise HTTPException(400, "Cannot use hidden/system filename")
    return filename


def _safe_file_extension(raw_ext: str | None, default: str = "md") -> str:
    ext = (raw_ext or default).strip().lstrip(".").lower() or default
    if "/" in ext or "\\" in ext:
        raise HTTPException(400, "Invalid file type")
    return ext


_VIDEO_THUMB_EXTENSIONS = {"mp4", "webm", "ogg", "mov", "avi", "mkv"}
_VIDEO_THUMB_MIME_PREFIXES = ("video/",)
_IMAGE_THUMB_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff"}
_AUDIO_STREAM_EXTENSIONS = {"mp3", "wav", "ogg", "aac", "flac", "m4a", "wma"}


def _is_video_document(doc) -> bool:
    ext = (getattr(doc, "file_type", None) or os.path.splitext(getattr(doc, "name", "") or "")[1].lstrip(".")).lower()
    mime = (getattr(doc, "mime_type", None) or "").lower()
    return ext in _VIDEO_THUMB_EXTENSIONS or any(mime.startswith(prefix) for prefix in _VIDEO_THUMB_MIME_PREFIXES)


def _is_image_document(doc) -> bool:
    ext = (getattr(doc, "file_type", None) or os.path.splitext(getattr(doc, "name", "") or "")[1].lstrip(".")).lower()
    mime = (getattr(doc, "mime_type", None) or "").lower()
    return ext in _IMAGE_THUMB_EXTENSIONS or mime.startswith("image/") and mime != "image/svg+xml"


def _download_is_hot_cacheable(doc) -> bool:
    """Keep byte-range media on FileResponse/streaming paths."""
    ext = (getattr(doc, "file_type", None) or os.path.splitext(getattr(doc, "name", "") or "")[1].lstrip(".")).lower()
    mime = (getattr(doc, "mime_type", None) or "").lower()
    return not (
        ext in _VIDEO_THUMB_EXTENSIONS
        or ext in _AUDIO_STREAM_EXTENSIONS
        or mime.startswith("video/")
        or mime.startswith("audio/")
    )


_GENERIC_DOCUMENT_FILE_TYPES = {"file", "document", "spreadsheet", "presentation"}


def _document_ext(doc) -> str:
    name_ext = os.path.splitext(getattr(doc, "name", "") or "")[1].lstrip(".").lower()
    file_type = (getattr(doc, "file_type", None) or "").lstrip(".").lower()
    if file_type and file_type not in _GENERIC_DOCUMENT_FILE_TYPES:
        return file_type
    return name_ext or file_type


def _is_pptx_document(doc) -> bool:
    ext = _document_ext(doc)
    mime = (getattr(doc, "mime_type", None) or "").lower()
    return ext in {"pptx", "ppt", "dps"} or mime in {
        PPTX_MIME,
        "application/vnd.ms-powerpoint",
    }


def _presentation_source_format(doc) -> str:
    """Prefer durable format metadata over a later display-name extension."""
    file_type = (getattr(doc, "file_type", None) or "").strip().lstrip(".").lower()
    if file_type in {"pptx", "ppt", "dps"}:
        return file_type
    name_ext = os.path.splitext(getattr(doc, "name", "") or "")[1].lstrip(".").lower()
    if name_ext in {"pptx", "ppt", "dps"}:
        return name_ext
    mime = (getattr(doc, "mime_type", None) or "").lower()
    if mime == PPTX_MIME:
        return "pptx"
    if mime == "application/vnd.ms-powerpoint":
        return "ppt"
    return file_type or name_ext


def _stream_open_file(handle):
    """Stream an already-open cache file and always release its descriptor."""
    try:
        while chunk := handle.read(64 * 1024):
            yield chunk
    finally:
        handle.close()


@dataclass(frozen=True)
class _DocumentSourceSnapshot:
    path: str
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


def _capture_document_source_snapshot(source_path: str) -> _DocumentSourceSnapshot:
    resolved_path = os.path.realpath(source_path)
    metadata = os.stat(resolved_path)
    return _DocumentSourceSnapshot(
        path=resolved_path,
        device=metadata.st_dev,
        inode=metadata.st_ino,
        size=metadata.st_size,
        modified_ns=metadata.st_mtime_ns,
        changed_ns=metadata.st_ctime_ns,
    )


def _document_source_sha256(source_path: str) -> str:
    digest = hashlib.sha256()
    with open(source_path, "rb") as source_file:
        while chunk := source_file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _document_source_matches(
    snapshot: _DocumentSourceSnapshot,
    current_source_path: str | None,
) -> bool:
    if not current_source_path or os.path.realpath(current_source_path) != snapshot.path:
        return False
    try:
        return _capture_document_source_snapshot(current_source_path) == snapshot
    except OSError:
        return False


async def _run_thread_to_completion(function, *args):
    """Do not tear down temporary inputs while their worker still uses them."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            pass
        raise


def _copy_open_file_to_path(source, target_path: str) -> None:
    source.seek(0)
    with open(target_path, "xb") as target:
        shutil.copyfileobj(source, target, length=64 * 1024)


def _publish_rendered_preview_version(
    cache_dir: str,
    paths: list[str],
    source_path: str,
) -> None:
    if not paths:
        raise RuntimeError("Office preview produced no pages")
    version = Path(paths[0]).parent.name
    from packages.core.services.slide_renderer import publish_current_preview_version

    publish_current_preview_version(cache_dir, version, source_path)


def _is_docx_document(doc) -> bool:
    ext = _document_ext(doc)
    mime = (getattr(doc, "mime_type", None) or "").lower()
    return ext in {"docx", "doc", "wps"} or mime in {
        DOCX_MIME,
        "application/msword",
    }


def _entity_root(entity_id: str) -> str:
    from packages.core.services.entity_fs import get_entity_root

    return os.path.realpath(get_entity_root(entity_id))


@asynccontextmanager
async def _document_filesystem_mutation(entity_id: str):
    """Keep file bytes and their committed Document ACL behind one boundary."""
    from packages.core.services.entity_fs import entity_filesystem_mutation_lock

    try:
        async with entity_filesystem_mutation_lock(_entity_root(entity_id)):
            yield
    except EntityFilesystemBusyError as exc:
        raise HTTPException(
            status_code=423,
            detail="Entity filesystem is busy with another mutation; retry shortly",
        ) from exc


async def _finish_document_filesystem_mutation(operation, *, release_result=None):
    from packages.core.services.entity_fs import finish_entity_filesystem_mutation

    return await finish_entity_filesystem_mutation(
        operation,
        release_result=release_result,
    )


def _release_document_preview_result(result, release_result) -> None:
    if result is None or release_result is None:
        return
    try:
        release_result(result)
    except Exception:
        logger.exception("Document preview result could not be released")


async def _document_preview_is_still_visible(
    db: AsyncSession,
    *,
    doc_id: str,
    entity_id: str,
    user_id: str,
    user_role: str,
) -> bool:
    """Recheck access and durably remove a cache recreated after deletion."""
    await db.rollback()
    current_doc = await get_visible_document(
        db,
        doc_id,
        entity_id,
        user_id=user_id,
        role=user_role,
    )
    if current_doc is not None:
        await db.rollback()
        return True

    document_exists = (await db.execute(
        select(Document.id).where(
            Document.id == doc_id,
            Document.entity_id == entity_id,
        )
    )).scalar_one_or_none()
    if document_exists is not None:
        # The document still exists but is now trashed or inaccessible. Do not
        # delete caches that remain valid for another authorized user.
        await db.rollback()
        return False

    from packages.core.services.workspace_artifact_purge import (
        document_derived_tree_cleanup_bases,
        drain_workspace_artifact_purge_jobs,
        enqueue_artifact_cleanup_jobs,
    )

    cleanup_bases = document_derived_tree_cleanup_bases({doc_id})
    await enqueue_artifact_cleanup_jobs(db, entity_id, cleanup_bases)
    await db.commit()
    await drain_workspace_artifact_purge_jobs(
        db,
        limit=len(cleanup_bases),
        entity_id=entity_id,
        storage_bases=cleanup_bases,
    )
    return False


async def _finish_document_preview(
    operation,
    *,
    db: AsyncSession,
    doc_id: str,
    entity_id: str,
    user_id: str,
    user_role: str,
    release_result=None,
    source_snapshot: _DocumentSourceSnapshot | None = None,
    accept_result=None,
):
    """Finish a renderer without an entity lock, then close its deletion race."""

    async def render_and_revalidate():
        result = None
        error: BaseException | None = None
        try:
            result = await operation
        except BaseException as exc:
            error = exc

        if error is None and source_snapshot is not None:
            try:
                async with _document_filesystem_mutation(entity_id):
                    current_doc = await get_visible_document(
                        db,
                        doc_id,
                        entity_id,
                        user_id=user_id,
                        role=user_role,
                    )
                    if current_doc is not None:
                        current_source_path = _document_full_path(current_doc, entity_id)
                        if not await asyncio.to_thread(
                            _document_source_matches,
                            source_snapshot,
                            current_source_path,
                        ):
                            raise HTTPException(
                                409,
                                {
                                    "code": "document_source_changed",
                                    "message": "Document changed while its preview was being prepared",
                                },
                            )
                        if accept_result is not None:
                            await asyncio.to_thread(accept_result, result)
                    await db.rollback()
            except BaseException:
                _release_document_preview_result(result, release_result)
                await _rollback_database_best_effort(db)
                raise

        try:
            still_visible = await _document_preview_is_still_visible(
                db,
                doc_id=doc_id,
                entity_id=entity_id,
                user_id=user_id,
                user_role=user_role,
            )
        except BaseException:
            _release_document_preview_result(result, release_result)
            raise

        if not still_visible:
            _release_document_preview_result(result, release_result)
            raise HTTPException(404, "Document not found")
        if error is not None:
            raise error
        return result

    # A renderer publishes content-addressed cache files. If the request is
    # cancelled, finish the render and post-check so a concurrent permanent
    # deletion cannot leave a newly recreated derived cache behind.
    return await _finish_document_filesystem_mutation(
        render_and_revalidate(),
        release_result=(
            (lambda result: _release_document_preview_result(result, release_result))
            if release_result is not None
            else None
        ),
    )


async def _rollback_database_best_effort(db: AsyncSession) -> None:
    try:
        await db.rollback()
    except Exception:
        logger.exception("Document database rollback failed")


_DOCUMENT_CACHE_INVALIDATION_TIMEOUT_SECONDS = 2.0
_DOCUMENT_CACHE_INVALIDATION_BACKGROUND_TIMEOUT_SECONDS = 30.0
_DOCUMENT_CACHE_INVALIDATION_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _consume_cache_invalidation_result(task: asyncio.Task) -> None:
    _DOCUMENT_CACHE_INVALIDATION_BACKGROUND_TASKS.discard(task)
    try:
        task.result()
    except BaseException:
        pass


async def _finish_detached_cache_invalidation(task: asyncio.Task) -> None:
    try:
        await asyncio.wait_for(
            asyncio.shield(task),
            timeout=_DOCUMENT_CACHE_INVALIDATION_BACKGROUND_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        task.cancel()
        try:
            await task
        except BaseException:
            pass
    except asyncio.CancelledError:
        task.cancel()
        try:
            await task
        except BaseException:
            pass
        raise
    except Exception:
        pass


def _detach_cache_invalidation(task: asyncio.Task) -> None:
    if task.done():
        _consume_cache_invalidation_result(task)
        return
    waiter = asyncio.create_task(_finish_detached_cache_invalidation(task))
    _DOCUMENT_CACHE_INVALIDATION_BACKGROUND_TASKS.add(waiter)
    waiter.add_done_callback(_consume_cache_invalidation_result)


async def _invalidate_committed_document_cache(entity_id: str) -> None:
    from packages.core.services.tool_cache_version import bump_tool_cache_version

    task = asyncio.create_task(bump_tool_cache_version(entity_id, "documents"))
    try:
        await asyncio.wait_for(
            asyncio.shield(task),
            timeout=_DOCUMENT_CACHE_INVALIDATION_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        _detach_cache_invalidation(task)
        logger.warning(
            "Committed document cache invalidation timed out for entity %s",
            entity_id,
        )
    except asyncio.CancelledError:
        _detach_cache_invalidation(task)
        raise
    except Exception:
        logger.warning(
            "Committed document cache invalidation failed for entity %s",
            entity_id,
            exc_info=True,
        )


async def _dispatch_document_embeddings_and_invalidate_cache(
    document_id: str,
    entity_id: str,
) -> None:
    """Dispatch committed embedding work before publishing the cache change."""
    try:
        from packages.core.tasks.ai_tasks import process_document_embeddings

        process_document_embeddings.delay(document_id)
    except Exception:
        logger.warning(
            "Failed to dispatch document embedding task for %s",
            document_id,
            exc_info=True,
        )
    await _invalidate_committed_document_cache(entity_id)


async def _commit_document_and_dispatch_embeddings(
    db: AsyncSession,
    document_id: str,
    entity_id: str,
) -> None:
    """Commit a document before dispatching its embedding work."""
    await db.commit()
    await _run_committed_document_side_effects(document_id, entity_id)


async def _run_committed_document_side_effects(
    document_id: str,
    entity_id: str,
) -> None:
    """Run post-commit work without turning a durable write into a failure."""
    try:
        from packages.core.services.slide_renderer import invalidate_document_preview_versions

        await asyncio.to_thread(
            invalidate_document_preview_versions,
            _entity_root(entity_id),
            document_id,
        )
    except Exception:
        logger.warning(
            "Committed document preview invalidation failed for %s",
            document_id,
            exc_info=True,
        )
    try:
        await _dispatch_document_embeddings_and_invalidate_cache(
            document_id,
            entity_id,
        )
    except Exception:
        logger.warning(
            "Committed document post-processing failed for %s",
            document_id,
            exc_info=True,
        )


async def _load_committed_document_upload(
    *,
    document_id: str,
    entity_id: str,
    owner_id: str,
    idempotency_key: str | None,
    request_fingerprint: str,
    require_source_file: bool,
) -> Document | None:
    """Use a fresh transaction to resolve an ambiguous upload commit."""
    from packages.core import database as database_module

    async with database_module.async_session() as receipt_db:
        if idempotency_key is not None:
            document = await _find_idempotent_document_upload(
                receipt_db,
                entity_id=entity_id,
                owner_id=owner_id,
                idempotency_key=idempotency_key,
            )
        else:
            document = await receipt_db.scalar(
                select(Document).where(
                    Document.id == document_id,
                    Document.entity_id == entity_id,
                    Document.owner_id == owner_id,
                )
            )
        if document is None:
            return None
        if idempotency_key is not None:
            await _validate_idempotent_document_upload(
                receipt_db,
                document,
                request_fingerprint=request_fingerprint,
            )
        if require_source_file:
            source_path = _document_full_path(document, entity_id)
            if source_path is None or not await asyncio.to_thread(os.path.isfile, source_path):
                logger.error(
                    "Committed upload %s has no readable source file",
                    document.id,
                )
                return None
        receipt_db.expunge(document)
        return document


class _DocumentUploadCommitUncertain(HTTPException):
    def __init__(self):
        super().__init__(
            status_code=503,
            detail={
                "code": "document_upload_commit_uncertain",
                "message": "Upload completion is still being reconciled; retry with the same Idempotency-Key",
            },
        )


async def _commit_document_upload_with_reconciliation(
    db: AsyncSession,
    document: Document,
    *,
    entity_id: str,
    owner_id: str,
    idempotency_key: str | None,
    request_fingerprint: str,
    require_source_file: bool,
) -> Document:
    """Commit once, proving durable success before any upload cleanup."""
    committed_document = document
    document_id = document.id
    try:
        await db.commit()
    except IntegrityError:
        # Constraint failures are a definite database rejection. The caller
        # owns the normal idempotency-race lookup and source-file cleanup.
        await _rollback_database_best_effort(db)
        raise
    except Exception as commit_error:
        await _rollback_database_best_effort(db)
        reconciled = None
        # A successful COMMIT can become visible to a fresh connection shortly
        # after its acknowledgement is lost. A single negative read is not
        # proof of rollback, so use a small bounded visibility window before
        # reporting the outcome as ambiguous.
        for delay_seconds in (0.0, 0.05, 0.1, 0.2, 0.4):
            if delay_seconds:
                await asyncio.sleep(delay_seconds)
            try:
                reconciled = await _load_committed_document_upload(
                    document_id=document_id,
                    entity_id=entity_id,
                    owner_id=owner_id,
                    idempotency_key=idempotency_key,
                    request_fingerprint=request_fingerprint,
                    require_source_file=require_source_file,
                )
            except Exception as reconciliation_error:
                logger.error(
                    "Could not reconcile document upload %s after commit failure",
                    document_id,
                    exc_info=True,
                )
                raise _DocumentUploadCommitUncertain() from ExceptionGroup(
                    "Upload commit and reconciliation both failed",
                    [commit_error, reconciliation_error],
                )
            if reconciled is not None:
                break
        if reconciled is None:
            logger.warning(
                "Document upload %s remained ambiguous after bounded commit reconciliation",
                document_id,
            )
            raise _DocumentUploadCommitUncertain() from commit_error
        committed_document = reconciled
        logger.warning(
            "Recovered committed document upload %s after commit acknowledgement failure",
            committed_document.id,
        )

    await _run_committed_document_side_effects(
        committed_document.id,
        entity_id,
    )
    return committed_document


async def _remove_or_quarantine_document_file(
    entity_id: str,
    fs_path: str | None,
) -> None:
    if not fs_path:
        return
    root = _entity_root(entity_id)
    target = os.path.realpath(os.path.join(root, fs_path))
    if os.path.commonpath([root, target]) != root:
        raise EntityFilesystemError("Document rollback path escaped the entity root")

    def _remove() -> None:
        try:
            os.remove(target)
            return
        except FileNotFoundError:
            return
        except OSError:
            quarantine_dir = os.path.join(
                root,
                ".ai",
                "document-rollbacks",
            )
            quarantine_path = os.path.join(
                quarantine_dir,
                f"{time.time_ns()}-{os.getpid()}.rollback",
            )
            try:
                os.makedirs(quarantine_dir, exist_ok=True)
                os.replace(target, quarantine_path)
            except OSError as exc:
                raise EntityFilesystemError(
                    "Could not remove or quarantine a rolled-back document file",
                ) from exc
            logger.warning(
                "Quarantined document file after rollback: %s",
                fs_path,
                exc_info=True,
            )

    await asyncio.to_thread(_remove)


async def _read_document_file_for_rollback(
    entity_id: str,
    fs_path: str,
) -> bytes | None:
    from packages.core.services.entity_fs import resolve_path

    full_path = resolve_path(entity_id, fs_path)
    if not full_path:
        raise EntityFilesystemError("Document rollback path is invalid")

    def _read() -> bytes | None:
        try:
            with open(full_path, "rb") as file:
                return file.read()
        except FileNotFoundError:
            return None

    return await asyncio.to_thread(_read)


async def _restore_document_file_after_failure(
    entity_id: str,
    fs_path: str,
    previous_content: bytes | None,
) -> None:
    if previous_content is None:
        await _remove_or_quarantine_document_file(entity_id, fs_path)
        return
    await _write_document_bytes_atomic(
        entity_id,
        fs_path,
        previous_content,
        allow_empty=True,
    )


async def _restore_trashed_document_file_after_failure(
    entity_id: str,
    *,
    original_fs_path: str | None,
    trashed_fs_path: str | None,
) -> None:
    """Move a file back when its matching soft-delete transaction fails."""
    if not original_fs_path or not trashed_fs_path:
        return

    from packages.core.services.entity_fs import resolve_path

    original = resolve_path(entity_id, original_fs_path)
    trashed = resolve_path(entity_id, trashed_fs_path)
    if not original or not trashed:
        raise EntityFilesystemError("Document trash rollback path is invalid")

    def _restore() -> None:
        if not os.path.isfile(trashed):
            return
        os.makedirs(os.path.dirname(original), exist_ok=True)
        os.replace(trashed, original)

    await asyncio.to_thread(_restore)


async def _retrash_restored_document_file_after_failure(
    entity_id: str,
    *,
    restored_fs_path: str | None,
    trashed_fs_path: str | None,
) -> None:
    """Move a restored file back when its database transaction fails."""
    if not restored_fs_path or not trashed_fs_path or restored_fs_path == trashed_fs_path:
        return

    from packages.core.services.entity_fs import resolve_path

    restored = resolve_path(entity_id, restored_fs_path)
    trashed = resolve_path(entity_id, trashed_fs_path)
    if not restored or not trashed:
        raise EntityFilesystemError("Document restore rollback path is invalid")

    def _retrash() -> None:
        if not os.path.isfile(restored):
            return
        os.makedirs(os.path.dirname(trashed), exist_ok=True)
        os.replace(restored, trashed)

    await asyncio.to_thread(_retrash)


def _document_full_path(doc, entity_id: str) -> str | None:
    if not getattr(doc, "fs_path", None):
        return None
    from packages.core.services.entity_fs import resolve_path

    return resolve_path(entity_id, str(doc.fs_path))


def _require_document_filesystem_ready() -> None:
    if not settings.MANOR_FS_ENABLED:
        return
    from packages.core.services.entity_fs import (
        EntityFilesystemError,
        assert_entity_filesystem_ready,
    )

    try:
        assert_entity_filesystem_ready()
    except EntityFilesystemError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Document storage is temporarily unavailable: {exc}",
        ) from exc


def _unique_document_rel_path(entity_id: str, filename: str, *, rel_dir: str | None = None) -> str:
    entity_root = _entity_root(entity_id)
    os.makedirs(entity_root, exist_ok=True)
    root_norm = os.path.normpath(entity_root)
    candidate = _safe_visible_filename(filename, "document")
    target_dir = os.path.normpath(os.path.join(entity_root, rel_dir or ""))
    if os.path.commonpath([root_norm, target_dir]) != root_norm:
        raise HTTPException(400, "Invalid folder path")
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.normpath(os.path.join(target_dir, candidate))
    if os.path.commonpath([root_norm, target]) != root_norm:
        raise HTTPException(400, "Invalid filename")
    if os.path.exists(target):
        if candidate.lower().endswith(".diagram.json"):
            base, ext = candidate[:-len(".diagram.json")], ".diagram.json"
        else:
            base, ext = os.path.splitext(candidate)
        stamp = int(time.time())
        candidate = f"{base}_{stamp}{ext}"
        target = os.path.normpath(os.path.join(target_dir, candidate))
        suffix = 1
        while os.path.exists(target):
            candidate = f"{base}_{stamp}_{suffix}{ext}"
            target = os.path.normpath(os.path.join(target_dir, candidate))
            suffix += 1
    return os.path.relpath(target, entity_root)


async def _workspace_storage_for_folder(
    db: AsyncSession,
    *,
    entity_id: str,
    folder_id: str | None,
):
    if not folder_id:
        return None
    from packages.core.services.workspace_artifacts import resolve_workspace_folder_binding

    return await resolve_workspace_folder_binding(
        db,
        entity_id=entity_id,
        folder_id=folder_id,
    )


async def _write_document_bytes_atomic(
    entity_id: str,
    rel_path: str,
    content: bytes,
    *,
    allow_empty: bool = True,
) -> str:
    from packages.core.services.entity_fs import EntityFilesystemError, write_entity_file_atomic

    try:
        abs_path = await asyncio.to_thread(
            write_entity_file_atomic,
            entity_id,
            rel_path,
            content,
            expected_size=len(content),
            allow_empty=allow_empty,
        )
    except EntityFilesystemError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Document storage is temporarily unavailable: {exc}",
        ) from exc
    return os.path.relpath(abs_path, _entity_root(entity_id))


async def _copy_document_file_atomic(
    entity_id: str,
    rel_path: str,
    source_path: str,
    *,
    expected_size: int,
    allow_empty: bool = True,
) -> str:
    from packages.core.services.entity_fs import EntityFilesystemError, copy_entity_file_atomic

    try:
        abs_path = await asyncio.to_thread(
            copy_entity_file_atomic,
            entity_id,
            rel_path,
            source_path,
            expected_size=expected_size,
            allow_empty=allow_empty,
        )
    except EntityFilesystemError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Document storage is temporarily unavailable: {exc}",
        ) from exc
    return os.path.relpath(abs_path, _entity_root(entity_id))


def _thumbnail_cache_path(entity_id: str, doc_id: str) -> str:
    root = _entity_root(entity_id)
    cache_dir = os.path.join(root, ".manor-cache", "document-thumbnails")
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, f"{doc_id}.jpg")


# A list of new media asks for many thumbnails at once; each decodes a whole image or runs ffmpeg
# inside the API's memory limit. Two at a time per process keeps that bounded (the rest wait).
_THUMBNAIL_SLOTS = asyncio.Semaphore(2)


async def _generate_video_thumbnail(source_path: str, target_path: str) -> None:
    async with _THUMBNAIL_SLOTS:
        await _render_video_thumbnail(source_path, target_path)


async def _render_video_thumbnail(source_path: str, target_path: str) -> None:
    temp_path = f"{os.path.splitext(target_path)[0]}.tmp.jpg"
    if os.path.exists(temp_path):
        try:
            os.remove(temp_path)
        except OSError:
            pass

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        "0.5",
        "-i",
        source_path,
        "-frames:v",
        "1",
        "-vf",
        "scale=640:-2:force_original_aspect_ratio=decrease",
        "-q:v",
        "4",
        temp_path,
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise HTTPException(503, "Video thumbnail generation is not available") from exc

    try:
        _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.communicate()
        raise HTTPException(504, "Video thumbnail generation timed out") from exc

    if proc.returncode != 0 or not os.path.exists(temp_path) or os.path.getsize(temp_path) == 0:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        detail = stderr.decode("utf-8", errors="ignore").strip()[:240] or "Could not generate video thumbnail"
        raise HTTPException(422, detail)

    os.replace(temp_path, target_path)


async def _download_remote_thumbnail_source(file_url: str, target_path: str) -> None:
    import aiofiles
    import httpx
    from packages.core.services.web_fetch import FetchSizeError, stream_url

    if not file_url.startswith(("http://", "https://")):
        raise HTTPException(404, "Remote file URL is not fetchable for thumbnail generation")

    max_bytes = settings.MANOR_MAX_UPLOAD_MB * 1024 * 1024
    total = 0
    opened_output = False
    completed = False
    try:
        async with stream_url(file_url, timeout=60, max_bytes=max_bytes) as response:
            async with aiofiles.open(target_path, "wb") as fh:
                opened_output = True
                async for chunk in response.chunks:
                    total += len(chunk)
                    await fh.write(chunk)
        if total <= 0 or not os.path.exists(target_path) or os.path.getsize(target_path) == 0:
            raise HTTPException(404, "Remote file is empty")
        completed = True
    except FetchSizeError as exc:
        raise HTTPException(413, f"Remote file too large. Max {settings.MANOR_MAX_UPLOAD_MB}MB") from exc
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, "Remote file is not fetchable for thumbnail generation") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, "Remote file is not fetchable for thumbnail generation") from exc
    finally:
        if opened_output and not completed:
            try:
                os.unlink(target_path)
            except FileNotFoundError:
                pass


async def _remote_document_stream_response(file_url: str, *, filename: str, media_type: str | None) -> StreamingResponse:
    import anyio
    import httpx
    from packages.core.services.web_fetch import FetchSizeError, stream_url

    if not file_url.startswith(("http://", "https://")):
        raise HTTPException(404, "Remote file URL is not fetchable")

    upstream = stream_url(file_url, timeout=60, max_bytes=settings.MANOR_MAX_UPLOAD_MB * 1024 * 1024)
    try:
        response = await upstream.__aenter__()
    except FetchSizeError as exc:
        raise HTTPException(413, f"Remote file too large. Max {settings.MANOR_MAX_UPLOAD_MB}MB") from exc
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, "Remote file is not fetchable") from exc
    except Exception as exc:
        raise HTTPException(502, "Remote file is not fetchable") from exc

    safe_name = filename or "download"
    encoded_name = urllib.parse.quote(safe_name)
    closed = False

    async def close_upstream():
        nonlocal closed
        if not closed:
            # Starlette's older ASGI disconnect path cancels a task group;
            # cleanup must survive that scope before marking upstream closed.
            with anyio.CancelScope(shield=True):
                await upstream.__aexit__(None, None, None)
                closed = True

    async def iterator():
        try:
            async for chunk in response.chunks:
                yield chunk
        finally:
            await close_upstream()

    class RemoteDocumentStreamingResponse(StreamingResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                # A failed response.start occurs before iterator() starts, and
                # send failures bypass Starlette's background task execution.
                await close_upstream()

    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
        "Cache-Control": "private, max-age=300",
    }
    content_length = response.headers.get("content-length")
    if content_length:
        headers["Content-Length"] = content_length
    try:
        return RemoteDocumentStreamingResponse(
            iterator(),
            media_type=media_type or response.headers.get("content-type") or "application/octet-stream",
            headers=headers,
        )
    except BaseException:
        await close_upstream()
        raise


# ── List + search (no path param — must be before /{doc_id}) ──

@router.get("", response_model=DocumentListResponse)
async def list_my_documents(
    search: str | None = Query(None),
    folder_id: str | None = Query(None),
    workspace_id: str | None = Query(None),
    include_generated_assets: bool = Query(True),
    kind: list[Literal["audio", "video", "image", "document"]] | None = Query(
        None, description="Only these media kinds; repeat for several.",
    ),
    results_only: bool = Query(False, description="Leave out files made on the way to a result (QA frames, recipes)."),
    include_usage: bool = Query(True, description="Compute total_files/total_size; pickers skip it."),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    search_text = (search or "").strip()
    search_query = search_text or None
    # Folder ids whose documents count toward the current location's storage:
    # the folder itself plus every descendant (None → the whole scope, e.g. the
    # root of the knowledge base or a workspace).
    storage_folder_ids = await _readable_folder_subtree_ids(db, user, folder_id)
    list_folder_id = folder_id
    list_folder_ids: set[str] | None = None
    if search_query:
        if folder_id in ("", "root"):
            list_folder_id = None
        elif storage_folder_ids is not None:
            list_folder_id = None
            list_folder_ids = storage_folder_ids
    docs, total = await list_visible_documents(
        db, user.entity_id, name_search=search_query, folder_id=list_folder_id,
        folder_ids=list_folder_ids,
        workspace_id=workspace_id,
        user_id=user.id,
        role=user.role,
        include_generated_assets=include_generated_assets,
        media_kinds=kind,
        exclude_work_artifacts=results_only,
        limit=limit, offset=offset,
    )
    total_size, total_files = await visible_storage_usage(
        db, user.entity_id,
        user_id=user.id,
        role=user.role,
        name_search=search_query,
        folder_ids=storage_folder_ids,
        workspace_id=workspace_id,
        include_generated_assets=include_generated_assets,
    ) if include_usage else (0, 0)
    # Entity-wide storage status (plan limit) for the "add" UI guard.
    from packages.core.services.plan_gate import check as _plan_check
    gate = await _plan_check(db, user.entity_id, "storage_mb")

    access_ctx = await DocumentAccessContext.load(
        db, entity_id=user.entity_id, user_id=user.id, role=user.role,
    )
    await access_ctx.preload_documents(db, docs)
    items = [await _doc_resp_for_user(db, d, user, access_ctx) for d in docs]
    return DocumentListResponse(
        items=items, total=total, total_files=total_files, total_size=total_size,
        storage_used_mb=gate.current, storage_limit_mb=gate.limit,
    )


async def _readable_folder_subtree_ids(
    db: AsyncSession, user: User, folder_id: str | None,
) -> set[str] | None:
    """The folder and its descendants, or None for the root; 404 if unreadable."""
    if folder_id in (None, "", "root"):
        return None
    from packages.core.services.knowledge_visibility import is_user_visible_folder_path

    folders, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id.get(folder_id)
    if (
        not folder
        or not is_user_visible_folder_path(_folder_rel_path(folder, folder_by_id))
        or not await _user_can_read_folder_path(db, folder, folder_by_id, user)
    ):
        raise HTTPException(404, "Folder not found")
    return _folder_subtree_ids(folders, folder_id)


@router.get("/content-search", response_model=DocumentContentSearchResponse)
async def search_document_content(
    q: str = Query(..., min_length=1, max_length=500),
    folder_id: str | None = Query(None),
    workspace_id: str | None = Query(None),
    limit: int = Query(10, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Documents this user can read whose text matches ``q``, best first.

    The same query-time text search the in-product agents use
    (``knowledge_content_search``), run as the signed-in user under the
    Document ACL that ``GET /documents`` applies.
    """
    from packages.core.services.knowledge_content_search import search_knowledge_content

    folder_ids = await _readable_folder_subtree_ids(db, user, folder_id)
    result = await search_knowledge_content(
        db, entity_id=user.entity_id, user_id=user.id, role=user.role,
        actor_type="user", query=q, limit=limit,
        filters={"workspace_id": workspace_id, "folder_ids": folder_ids},
    )
    matches = result["matches"]
    access_ctx = await DocumentAccessContext.load(
        db, entity_id=user.entity_id, user_id=user.id, role=user.role,
    )
    await access_ctx.preload_documents(db, [match["doc"] for match in matches])
    return DocumentContentSearchResponse(
        items=[
            DocumentContentMatch(
                document=await _doc_resp_for_user(db, match["doc"], user, access_ctx),
                score=match["score"], snippet=match["snippet"],
            )
            for match in matches
        ],
        scanned=result["scanned"], partial=result["partial"],
    )


# ── Upload (fixed path — before /{doc_id}) ──

_UPLOAD_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


@dataclass(frozen=True)
class _DocumentUploadRecoveryIntent:
    rel_path: str
    fs_path: str
    owner_id: str = ""
    idempotency_key: str | None = None
    request_fingerprint: str = ""
    expires_at: float = 0.0


class _DocumentUploadRecoveryConflict(HTTPException):
    def __init__(self, message: str):
        super().__init__(409, message)


def _document_upload_recovery_intent_rel_path(
    owner_id: str,
    recovery_token: str,
) -> str:
    digest = hashlib.sha256(
        f"document-upload-v1\0{owner_id}\0{recovery_token}".encode("utf-8"),
    ).hexdigest()
    return os.path.join(
        ".ai",
        "document-upload-intents",
        digest[:2],
        f"{digest}.json",
    )


def _document_upload_recovery_ttl_seconds() -> int:
    raw = os.getenv("DOCUMENT_UPLOAD_RECOVERY_TTL_SECONDS", "86400")
    try:
        value = int(raw)
    except ValueError:
        value = 86400
    return max(3600, min(value, 7 * 86400))


def _document_upload_recovery_expiry(
    payload: dict[str, object],
    marker_mtime: float,
) -> float:
    expires_at = payload.get("expires_at")
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        return float(expires_at)
    return marker_mtime + _document_upload_recovery_ttl_seconds()


async def _read_document_upload_recovery_payload(
    *,
    entity_id: str,
    intent_rel_path: str,
) -> tuple[dict[str, object], float] | None:
    from packages.core.services.entity_fs import open_entity_file_snapshot, resolve_path

    resolved = resolve_path(entity_id, intent_rel_path)
    if resolved is None:
        raise EntityFilesystemError("Upload recovery intent path is invalid")

    def _read() -> tuple[dict[str, object], float] | None:
        try:
            with open_entity_file_snapshot(entity_id, intent_rel_path) as snapshot:
                with open(snapshot.descriptor_path, "rb") as intent_file:
                    payload = json.load(intent_file)
                if not isinstance(payload, dict):
                    raise EntityFilesystemError("Upload recovery intent is malformed")
                return payload, float(snapshot.stat.st_mtime)
        except EntityFilesystemError:
            if not os.path.lexists(resolved):
                return None
            raise

    return await asyncio.to_thread(_read)


def _parse_document_upload_recovery_intent(
    *,
    entity_id: str,
    intent_rel_path: str,
    payload: dict[str, object],
    marker_mtime: float,
) -> _DocumentUploadRecoveryIntent:
    from packages.core.services.entity_fs import resolve_path

    version = payload.get("version")
    owner_id = payload.get("owner_id")
    idempotency_key = payload.get("idempotency_key")
    request_fingerprint = payload.get("request_fingerprint")
    fs_path = payload.get("fs_path")
    recovery_token = payload.get("recovery_token")
    if version == 1 and isinstance(idempotency_key, str):
        recovery_token = idempotency_key
    if (
        version not in {1, 2}
        or not isinstance(owner_id, str)
        or not owner_id
        or not (idempotency_key is None or isinstance(idempotency_key, str))
        or not isinstance(recovery_token, str)
        or not recovery_token
        or not isinstance(request_fingerprint, str)
        or not request_fingerprint
        or not isinstance(fs_path, str)
        or not fs_path
        or _document_upload_recovery_intent_rel_path(owner_id, recovery_token) != intent_rel_path
    ):
        raise EntityFilesystemError("Upload recovery intent is malformed")
    normalized_fs_path = fs_path.replace("\\", "/").lstrip("/")
    resolved_source = resolve_path(entity_id, normalized_fs_path)
    if resolved_source is None or normalized_fs_path.startswith(".ai/"):
        raise EntityFilesystemError("Upload recovery source path is invalid")
    return _DocumentUploadRecoveryIntent(
        rel_path=intent_rel_path,
        fs_path=normalized_fs_path,
        owner_id=owner_id,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        expires_at=_document_upload_recovery_expiry(payload, marker_mtime),
    )


async def _has_active_document_upload_recovery_intent(
    *,
    entity_id: str,
    owner_id: str,
    idempotency_key: str | None,
) -> bool:
    if idempotency_key is None:
        return False
    intent_rel_path = _document_upload_recovery_intent_rel_path(owner_id, idempotency_key)
    try:
        loaded = await _read_document_upload_recovery_payload(
            entity_id=entity_id,
            intent_rel_path=intent_rel_path,
        )
        if loaded is None:
            return False
        payload, marker_mtime = loaded
        intent = _parse_document_upload_recovery_intent(
            entity_id=entity_id,
            intent_rel_path=intent_rel_path,
            payload=payload,
            marker_mtime=marker_mtime,
        )
    except (EntityFilesystemError, OSError, ValueError, json.JSONDecodeError):
        logger.warning(
            "Ignoring invalid document upload recovery intent %s",
            intent_rel_path,
            exc_info=True,
        )
        return False
    return (
        intent.owner_id == owner_id
        and intent.idempotency_key == idempotency_key
        and intent.expires_at > time.time()
    )


async def _load_document_upload_recovery_intent(
    *,
    entity_id: str,
    owner_id: str,
    idempotency_key: str | None,
    request_fingerprint: str,
) -> _DocumentUploadRecoveryIntent | None:
    if idempotency_key is None:
        return None
    intent_rel_path = _document_upload_recovery_intent_rel_path(
        owner_id,
        idempotency_key,
    )
    loaded = await _read_document_upload_recovery_payload(
        entity_id=entity_id,
        intent_rel_path=intent_rel_path,
    )
    if loaded is None:
        return None
    payload, marker_mtime = loaded
    try:
        intent = _parse_document_upload_recovery_intent(
            entity_id=entity_id,
            intent_rel_path=intent_rel_path,
            payload=payload,
            marker_mtime=marker_mtime,
        )
    except EntityFilesystemError as exc:
        raise _DocumentUploadRecoveryConflict(
            "Idempotency-Key conflicts with an incomplete document upload",
        ) from exc
    if (
        intent.owner_id != owner_id
        or intent.idempotency_key != idempotency_key
        or intent.request_fingerprint != request_fingerprint
    ):
        raise _DocumentUploadRecoveryConflict(
            "Idempotency-Key conflicts with an incomplete document upload",
        )
    if intent.expires_at <= time.time():
        raise _DocumentUploadRecoveryConflict(
            "This incomplete document upload has expired; start a new upload",
        )
    return intent


async def _create_document_upload_recovery_intent(
    *,
    entity_id: str,
    owner_id: str,
    idempotency_key: str | None,
    request_fingerprint: str,
    fs_path: str,
) -> _DocumentUploadRecoveryIntent | None:
    recovery_token = idempotency_key or (
        f"anonymous-{time.time_ns()}-{os.urandom(16).hex()}"
    )
    intent_rel_path = _document_upload_recovery_intent_rel_path(
        owner_id,
        recovery_token,
    )
    created_at = time.time()
    expires_at = created_at + _document_upload_recovery_ttl_seconds()
    payload = json.dumps(
        {
            "version": 2,
            "owner_id": owner_id,
            "idempotency_key": idempotency_key,
            "recovery_token": recovery_token,
            "request_fingerprint": request_fingerprint,
            "fs_path": fs_path,
            "created_at": created_at,
            "expires_at": expires_at,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    await _write_document_bytes_atomic(
        entity_id,
        intent_rel_path,
        payload,
        allow_empty=False,
    )
    return _DocumentUploadRecoveryIntent(
        rel_path=intent_rel_path,
        fs_path=fs_path,
        owner_id=owner_id,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        expires_at=expires_at,
    )


async def _document_upload_source_matches(
    *,
    entity_id: str,
    fs_path: str,
    content_sha256: str,
    file_size: int,
) -> bool:
    from packages.core.services.entity_fs import open_entity_file_snapshot, resolve_path

    resolved = resolve_path(entity_id, fs_path)
    if resolved is None:
        raise EntityFilesystemError("Upload recovery source path is invalid")

    def _matches() -> bool:
        if not os.path.lexists(resolved):
            return False
        try:
            with open_entity_file_snapshot(
                entity_id,
                fs_path,
                expected_content_sha256=content_sha256,
            ) as snapshot:
                return snapshot.stat.st_size == file_size
        except EntityFilesystemError as exc:
            raise _DocumentUploadRecoveryConflict(
                "Stored bytes conflict with this incomplete document upload",
            ) from exc

    return await asyncio.to_thread(_matches)


async def _cleanup_document_upload_recovery_intent(
    entity_id: str,
    intent: _DocumentUploadRecoveryIntent | None,
) -> None:
    if intent is None:
        return
    try:
        from packages.core.services.entity_fs import unlink_entity_file_entry

        await asyncio.to_thread(
            unlink_entity_file_entry,
            entity_id,
            intent.rel_path,
            allow_symlink=True,
        )
    except Exception:
        logger.warning(
            "Could not remove completed document upload recovery intent %s",
            intent.rel_path,
            exc_info=True,
        )


def _iter_stale_document_upload_recovery_markers(
    *,
    now: float,
) -> Iterator[tuple[float, str, str]]:
    root = os.path.realpath(settings.MANOR_FS_ROOT)
    cutoff = now - _document_upload_recovery_ttl_seconds()

    def _entries(path: str) -> Iterator[os.DirEntry[str]]:
        try:
            scanner = os.scandir(path)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return
        with scanner:
            yield from scanner

    for entity_entry in _entries(root):
        if not entity_entry.is_dir(follow_symlinks=False):
            continue
        intents_root = os.path.join(
            entity_entry.path,
            ".ai",
            "document-upload-intents",
        )
        for shard_entry in _entries(intents_root):
            if not shard_entry.is_dir(follow_symlinks=False):
                continue
            for marker_entry in _entries(shard_entry.path):
                try:
                    marker_stat = marker_entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (
                    not marker_entry.is_file(follow_symlinks=False)
                    or not marker_entry.name.endswith(".json")
                    or marker_stat.st_mtime > cutoff
                ):
                    continue
                rel_path = os.path.relpath(marker_entry.path, entity_entry.path)
                yield marker_stat.st_mtime, entity_entry.name, rel_path


async def cleanup_expired_document_upload_recovery_intents(
    *,
    now: float | None = None,
    limit: int = 200,
) -> dict[str, int]:
    """Remove bounded, expired upload intents and unreferenced source bytes."""
    if not settings.MANOR_FS_ENABLED or limit <= 0:
        return {"examined": 0, "cleaned": 0, "sources_removed": 0, "failed": 0}
    cleanup_now = time.time() if now is None else float(now)
    candidates = heapq.nsmallest(
        limit,
        _iter_stale_document_upload_recovery_markers(now=cleanup_now),
    )
    report = {"examined": 0, "cleaned": 0, "sources_removed": 0, "failed": 0}
    from packages.core import database as database_module
    from packages.core.services.entity_fs import unlink_entity_file_entry

    async with database_module.async_session() as cleanup_db:
        for _marker_mtime, entity_id, intent_rel_path in candidates:
            report["examined"] += 1
            try:
                async with _document_filesystem_mutation(entity_id):
                    try:
                        loaded = await _read_document_upload_recovery_payload(
                            entity_id=entity_id,
                            intent_rel_path=intent_rel_path,
                        )
                    except (EntityFilesystemError, OSError, ValueError, json.JSONDecodeError):
                        await asyncio.to_thread(
                            unlink_entity_file_entry,
                            entity_id,
                            intent_rel_path,
                            allow_symlink=True,
                        )
                        report["cleaned"] += 1
                        continue
                    if loaded is None:
                        continue
                    payload, current_mtime = loaded
                    try:
                        intent = _parse_document_upload_recovery_intent(
                            entity_id=entity_id,
                            intent_rel_path=intent_rel_path,
                            payload=payload,
                            marker_mtime=current_mtime,
                        )
                    except EntityFilesystemError:
                        await asyncio.to_thread(
                            unlink_entity_file_entry,
                            entity_id,
                            intent_rel_path,
                            allow_symlink=True,
                        )
                        report["cleaned"] += 1
                        continue
                    if intent.expires_at > cleanup_now:
                        continue
                    document_id = await cleanup_db.scalar(
                        select(Document.id).where(
                            Document.entity_id == entity_id,
                            Document.fs_path == intent.fs_path,
                        ).limit(1)
                    )
                    if document_id is None:
                        removed = await asyncio.to_thread(
                            unlink_entity_file_entry,
                            entity_id,
                            intent.fs_path,
                            allow_symlink=True,
                        )
                        if removed:
                            report["sources_removed"] += 1
                    await asyncio.to_thread(
                        unlink_entity_file_entry,
                        entity_id,
                        intent.rel_path,
                        allow_symlink=True,
                    )
                    report["cleaned"] += 1
            except Exception:
                report["failed"] += 1
                await cleanup_db.rollback()
                logger.warning(
                    "Could not clean expired document upload recovery intent %s/%s",
                    entity_id,
                    intent_rel_path,
                    exc_info=True,
                )
    return report


def _normalize_upload_idempotency_key(raw_key: str | None) -> str | None:
    key = (raw_key or "").strip()
    if not key:
        return None
    if not _UPLOAD_IDEMPOTENCY_KEY_RE.fullmatch(key):
        raise HTTPException(
            400,
            "Idempotency-Key must be 8-128 URL-safe characters",
        )
    return key


def _document_upload_request_fingerprint(
    *,
    content_sha256: str,
    filename: str,
    file_size: int,
    folder_id: str | None,
    visibility: str | None,
    classification: str | None,
    client_visible: bool | None,
) -> str:
    payload = {
        "classification": classification,
        "client_visible": client_visible,
        "content_sha256": content_sha256,
        "file_size": file_size,
        "filename": filename,
        "folder_id": folder_id,
        "visibility": visibility,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def _find_idempotent_document_upload(
    db: AsyncSession,
    *,
    entity_id: str,
    owner_id: str,
    idempotency_key: str | None,
) -> Document | None:
    if idempotency_key is None:
        return None
    return await db.scalar(
        select(Document).where(
            Document.entity_id == entity_id,
            Document.owner_id == owner_id,
            Document.upload_idempotency_key == idempotency_key,
        )
    )


async def _require_idempotent_document_upload_visible(
    db: AsyncSession,
    document: Document,
) -> None:
    if await document_entity_is_unavailable(
        db,
        document,
        lock_for_read=True,
    ):
        raise HTTPException(404, "Document not found")
    if document.is_trashed:
        raise HTTPException(
            409,
            "This upload already completed, but its document is now in trash",
        )


async def _validate_idempotent_document_upload(
    db: AsyncSession,
    document: Document,
    *,
    request_fingerprint: str,
) -> Document:
    await _require_idempotent_document_upload_visible(db, document)
    if document.upload_request_fingerprint != request_fingerprint:
        raise HTTPException(
            409,
            "Idempotency-Key was already used for a different document upload",
        )
    return document


class DocumentMediaUrlsRequest(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=100)


@router.post("/media-urls")
async def document_media_urls(
    body: DocumentMediaUrlsRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Batch display-only thumbnail grants for first-party web/mobile components.

    Deliberately not an MCP tool: bearer-free display grants must not enter
    agent results. Unreadable and unavailable IDs have the same response.
    """
    ids = list(dict.fromkeys(body.document_ids))
    signer = signer_for_request(request, user)
    if signer is None:
        return {"items": [], "unavailable": ids}
    documents = list((await db.scalars(select(Document).where(
        Document.entity_id == user.entity_id, Document.id.in_(ids), Document.is_trashed.is_(False),
    ))).all())
    authorized = await ResourcePermissionGate.authorize_document_batch_read(
        db, credential=AuthenticatedUserCredential.from_user(user), documents=documents,
        allow_redacted=False,
    )
    if authorized is None:
        raise HTTPException(404, "Documents not available")
    items = []
    for document in authorized.documents:
        scope = authorized.access_context.collaborator_scope
        if scope is not None and not authorized.access_context.document_workspace_ids(document) & scope:
            continue
        if authorized.access_context.effective_document_policy(document)[0] == "restricted":
            continue
        url = signer.thumbnail_url(document)
        if url:
            items.append({"document_id": document.id, "url": url, "expires_at": signer.expires})
    issued = {item["document_id"] for item in items}
    return {"items": items, "unavailable": [ident for ident in ids if ident not in issued]}


@router.get("/upload-receipts/{idempotency_key}", response_model=DocumentResponse)
async def get_document_upload_receipt(
    idempotency_key: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Resolve an ambiguously completed browser upload without resending bytes."""
    normalized_key = _normalize_upload_idempotency_key(idempotency_key)
    # This is a read-side reconciliation endpoint, not a new upload attempt.
    # The durable receipt is scoped to the authenticated uploader and entity;
    # requiring DOCS_UPLOAD again would make an already accepted upload
    # impossible to reconcile if that permission changed while it processed.
    document = await _find_idempotent_document_upload(
        db,
        entity_id=user.entity_id,
        owner_id=user.id,
        idempotency_key=normalized_key,
    )
    if document is None:
        raise HTTPException(404, "Upload receipt not found")
    await _require_idempotent_document_upload_visible(db, document)
    return await _doc_resp_for_user(db, document, user)


async def _require_upload_folder_access(
    db: AsyncSession,
    user: User,
    folder_id: str | None,
) -> None:
    if not folder_id:
        return
    _, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id.get(folder_id)
    if not folder:
        raise HTTPException(404, "Folder not found")
    await _require_folder_capability(
        db,
        user,
        folder,
        {Capability.UPLOAD_TO, Capability.EDIT},
        "Only the folder owner or a user with global management or upload/edit access can upload to this folder",
    )


@router.post("/upload", response_model=DocumentResponse, status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    folder_id: str | None = Query(None, description="Folder to upload into"),
    visibility: str | None = Query(None, description="private | workspace | entity | public"),
    classification: str | None = Query(None, description="public | internal | confidential | restricted"),
    client_visible: bool | None = Query(None, description="Show in client portal"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    import aiofiles
    from packages.core.services.knowledge_sync import sync_file_to_knowledge
    from packages.core.services.document_service import get_document

    await _require_document_upload(db, user)
    idempotency_key = _normalize_upload_idempotency_key(idempotency_key)
    existing_receipt = await _find_idempotent_document_upload(
        db,
        entity_id=user.entity_id,
        owner_id=user.id,
        idempotency_key=idempotency_key,
    )
    active_recovery_intent = (
        existing_receipt is None
        and settings.MANOR_FS_ENABLED
        and await _has_active_document_upload_recovery_intent(
            entity_id=user.entity_id,
            owner_id=user.id,
            idempotency_key=idempotency_key,
        )
    )
    # A committed replay does not consume storage again and must remain
    # recoverable even when the first upload brought the entity to its limit.
    # A validated pending intent is the same already-admitted logical attempt,
    # not a new upload. New attempts retain the route's early plan gate;
    # create_document also rechecks at the persistence boundary to close races.
    if existing_receipt is None and not active_recovery_intent:
        await enforce_plan_resource("storage_mb", user=user, db=db)

    # Validate enum-style params; reject unknown values rather than silently
    # accept (avoids "Confidentail" typos surviving into the DB).
    _ALLOWED_VISIBILITY = {"private", "workspace", "entity", "public"}
    _ALLOWED_CLASSIFICATION = {"public", "internal", "confidential", "restricted"}
    if visibility is not None and visibility not in _ALLOWED_VISIBILITY:
        raise HTTPException(400, f"Invalid visibility: {visibility}")
    if classification is not None and classification not in _ALLOWED_CLASSIFICATION:
        raise HTTPException(400, f"Invalid classification: {classification}")
    # Cross-field invariant 1 (RFC §13.14): restricted cannot be public.
    if classification == "restricted" and visibility == "public":
        raise HTTPException(400, "Restricted documents cannot have public visibility")
    # Cross-field: confidential+ cannot be client_visible
    if client_visible and classification in {"confidential", "restricted"}:
        raise HTTPException(400, "Confidential/Restricted documents cannot be client_visible")
    requested_visibility = visibility
    requested_classification = classification
    requested_client_visible = client_visible
    await _require_upload_folder_access(db, user, folder_id)

    # RFC §13.3: when uploading into a folder, the folder's classification
    # is a floor and its visibility is a ceiling for the new document.
    # Auto-adjust rather than reject; UI surfaces ``folder_adjustments``
    # in the response so the user sees why their picks changed.
    visibility, classification, client_visible, folder_adjustments = await _enforce_folder_invariants(
        db,
        entity_id=user.entity_id,
        folder_id=folder_id,
        visibility=visibility,
        classification=classification,
        client_visible=client_visible,
    )

    # Browser/drop uploads can include client-side directory prefixes such as
    # "upload/photo.png". Knowledge folders should only be created explicitly
    # by the user or by an AI file-writing action, so plain uploads use basename.
    filename = _safe_visible_filename(file.filename, "upload")
    mime_type = file.content_type
    max_bytes = settings.MANOR_MAX_UPLOAD_MB * 1024 * 1024
    # The filesystem mutation is drained in its own asyncio task. Snapshot
    # request-scoped ORM values before that boundary so a rollback cannot
    # expire ``user`` and mask the original persistence error with
    # MissingGreenlet. The canonical root also matters on platforms where the
    # configured path has an alias (for example /var -> /private/var on macOS).
    entity_id = user.entity_id
    owner_id = user.id
    created_by = user.display_name or user.email
    entity_root = _entity_root(entity_id)
    fs_path = None
    file_size = 0
    content_hasher = hashlib.sha256()
    resolved_folder_id = folder_id
    workspace_binding = await _workspace_storage_for_folder(
        db,
        entity_id=entity_id,
        folder_id=folder_id,
    )

    ext = os.path.splitext(filename)[1].lstrip(".") if "." in filename else None
    if settings.MANOR_FS_ENABLED:
        _require_document_filesystem_ready()
        fd, tmp_path = tempfile.mkstemp(prefix="manor-doc-upload-", suffix=".tmp")
        os.close(fd)
        # Stream to disk in chunks — avoids loading entire file into memory
        try:
            async with aiofiles.open(tmp_path, "wb") as f:
                while chunk := await file.read(1024 * 256):  # 256KB chunks
                    file_size += len(chunk)
                    if file_size > max_bytes:
                        raise CodedError(
                            413,
                            code="page.knowledge.file_too_large_max_mb",
                            message=f"File too large. Max {settings.MANOR_MAX_UPLOAD_MB}MB",
                            vars={"max": settings.MANOR_MAX_UPLOAD_MB},
                        )
                    content_hasher.update(chunk)
                    await f.write(chunk)
            from packages.core.services.image_metadata import (
                ImageMetadataStripError,
                strip_image_metadata_path,
            )
            from packages.core.services.upload_security import (
                UploadSecurityError,
                inspect_upload_path,
            )

            try:
                mime_type = await inspect_upload_path(
                    tmp_path,
                    filename=filename,
                    declared_content_type=file.content_type,
                )
                # Photos lose their location and camera metadata here, so the
                # size and digest below describe the bytes that are stored.
                rewritten = await asyncio.to_thread(
                    strip_image_metadata_path, tmp_path, media_type=mime_type,
                )
            except ImageMetadataStripError as exc:
                raise CodedError(exc.status_code, code=exc.code, message=str(exc)) from exc
            except UploadSecurityError as exc:
                raise HTTPException(exc.status_code, str(exc)) from exc
            content_sha256 = content_hasher.hexdigest()
            if rewritten is not None:
                file_size, content_sha256 = rewritten
            request_fingerprint = _document_upload_request_fingerprint(
                content_sha256=content_sha256,
                filename=filename,
                file_size=file_size,
                folder_id=resolved_folder_id,
                visibility=requested_visibility,
                classification=requested_classification,
                client_visible=requested_client_visible,
            )
            async with _document_filesystem_mutation(entity_id):

                async def persist_upload():
                    nonlocal fs_path
                    recovery_intent: _DocumentUploadRecoveryIntent | None = None
                    is_recovery_retry = False
                    try:
                        existing = await _find_idempotent_document_upload(
                            db,
                            entity_id=entity_id,
                            owner_id=owner_id,
                            idempotency_key=idempotency_key,
                        )
                        if existing is not None:
                            existing = await _validate_idempotent_document_upload(
                                db,
                                existing,
                                request_fingerprint=request_fingerprint,
                            )
                            stale_intent = (
                                _DocumentUploadRecoveryIntent(
                                    rel_path=_document_upload_recovery_intent_rel_path(
                                        owner_id,
                                        idempotency_key,
                                    ),
                                    fs_path="",
                                )
                                if idempotency_key is not None
                                else None
                            )
                            await _cleanup_document_upload_recovery_intent(
                                entity_id,
                                stale_intent,
                            )
                            return existing
                        recovery_intent = await _load_document_upload_recovery_intent(
                            entity_id=entity_id,
                            owner_id=owner_id,
                            idempotency_key=idempotency_key,
                            request_fingerprint=request_fingerprint,
                        )
                        if recovery_intent is None:
                            rel_target = _unique_document_rel_path(
                                entity_id,
                                filename,
                                rel_dir=workspace_binding.storage_dir if workspace_binding else None,
                            )
                            recovery_intent = await _create_document_upload_recovery_intent(
                                entity_id=entity_id,
                                owner_id=owner_id,
                                idempotency_key=idempotency_key,
                                request_fingerprint=request_fingerprint,
                                fs_path=rel_target,
                            )
                        else:
                            is_recovery_retry = True
                            rel_target = recovery_intent.fs_path
                        fs_path = rel_target
                        if not await _document_upload_source_matches(
                            entity_id=entity_id,
                            fs_path=rel_target,
                            content_sha256=content_sha256,
                            file_size=file_size,
                        ):
                            fs_path = await _copy_document_file_atomic(
                                entity_id,
                                rel_target,
                                tmp_path,
                                expected_size=file_size,
                                allow_empty=True,
                            )
                        sync = await sync_file_to_knowledge(
                            entity_id=entity_id,
                            abs_path=os.path.join(entity_root, fs_path),
                            entity_root=entity_root,
                            source="upload",
                            created_by=created_by,
                            force=True,
                            folder_id=resolved_folder_id,
                            workspace_id=workspace_binding.workspace_id if workspace_binding else None,
                            user_id=owner_id,
                            visibility=visibility,
                            classification=classification,
                            client_visible=client_visible,
                            storage_admission_prevalidated=is_recovery_retry,
                            db=db,
                        )
                        doc = await get_document(db, sync.document_id, entity_id) if sync.document_id else None
                        if not doc:
                            raise HTTPException(500, "Upload saved but document sync failed")
                        # Knowledge sync may infer a normalized display name from content.
                        # Upload/download UX should preserve the user's original filename.
                        doc.name = filename
                        doc.file_type = ext
                        doc.mime_type = mime_type
                        doc.upload_idempotency_key = idempotency_key
                        doc.upload_request_fingerprint = (
                            request_fingerprint if idempotency_key is not None else None
                        )
                        _apply_permission_overrides(
                            doc,
                            owner_id,
                            visibility,
                            classification,
                            client_visible,
                        )
                        await db.flush()
                        doc = await _commit_document_upload_with_reconciliation(
                            db,
                            doc,
                            entity_id=entity_id,
                            owner_id=owner_id,
                            idempotency_key=idempotency_key,
                            request_fingerprint=request_fingerprint,
                            require_source_file=True,
                        )
                        await _cleanup_document_upload_recovery_intent(
                            entity_id,
                            recovery_intent,
                        )
                        return doc
                    except IntegrityError:
                        await _rollback_database_best_effort(db)
                        existing = await _find_idempotent_document_upload(
                            db,
                            entity_id=entity_id,
                            owner_id=owner_id,
                            idempotency_key=idempotency_key,
                        )
                        if existing is not None:
                            existing = await _validate_idempotent_document_upload(
                                db,
                                existing,
                                request_fingerprint=request_fingerprint,
                            )
                            await _cleanup_document_upload_recovery_intent(
                                entity_id,
                                recovery_intent,
                            )
                            return existing
                        await _remove_or_quarantine_document_file(entity_id, fs_path)
                        await _cleanup_document_upload_recovery_intent(
                            entity_id,
                            recovery_intent,
                        )
                        raise
                    except _DocumentUploadCommitUncertain:
                        # The commit outcome could not be proven. Preserve the
                        # source path so a durable receipt can never point at
                        # bytes this request deleted while the DB recovered.
                        await _rollback_database_best_effort(db)
                        raise
                    except _DocumentUploadRecoveryConflict:
                        # This key belongs to an earlier incomplete request.
                        # Never delete that request's recovery bytes.
                        await _rollback_database_best_effort(db)
                        raise
                    except Exception:
                        await _rollback_database_best_effort(db)
                        await _remove_or_quarantine_document_file(entity_id, fs_path)
                        await _cleanup_document_upload_recovery_intent(
                            entity_id,
                            recovery_intent,
                        )
                        raise

                doc = await _finish_document_filesystem_mutation(persist_upload())
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    else:
        # Metadata-only deployments still accept large files. Stream through a
        # bounded temporary file so validation, hashing, and the size gate do
        # not allocate the complete request body a second time.
        fd, tmp_path = tempfile.mkstemp(prefix="manor-doc-upload-", suffix=".tmp")
        os.close(fd)
        try:
            async with aiofiles.open(tmp_path, "wb") as target:
                while chunk := await file.read(1024 * 256):
                    file_size += len(chunk)
                    if file_size > max_bytes:
                        raise CodedError(
                            413,
                            code="page.knowledge.file_too_large_max_mb",
                            message=f"File too large. Max {settings.MANOR_MAX_UPLOAD_MB}MB",
                            vars={"max": settings.MANOR_MAX_UPLOAD_MB},
                        )
                    content_hasher.update(chunk)
                    await target.write(chunk)
            from packages.core.services.upload_security import (
                UploadSecurityError,
                inspect_upload_path,
            )

            try:
                mime_type = await inspect_upload_path(
                    tmp_path,
                    filename=filename,
                    declared_content_type=file.content_type,
                )
            except UploadSecurityError as exc:
                raise HTTPException(exc.status_code, str(exc)) from exc
            request_fingerprint = _document_upload_request_fingerprint(
                content_sha256=content_hasher.hexdigest(),
                filename=filename,
                file_size=file_size,
                folder_id=resolved_folder_id,
                visibility=requested_visibility,
                classification=requested_classification,
                client_visible=requested_client_visible,
            )
            existing = await _find_idempotent_document_upload(
                db,
                entity_id=entity_id,
                owner_id=owner_id,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                doc = await _validate_idempotent_document_upload(
                    db,
                    existing,
                    request_fingerprint=request_fingerprint,
                )
            else:
                try:
                    doc = await create_document(
                        db,
                        entity_id,
                        name=filename,
                        fs_path=fs_path,
                        file_size=file_size,
                        file_type=ext,
                        mime_type=mime_type,
                        source="upload",
                        created_by=created_by,
                        folder_id=resolved_folder_id,
                        visibility=visibility,
                        classification=classification,
                        client_visible=client_visible,
                        owner_id=owner_id,
                        upload_idempotency_key=idempotency_key,
                        upload_request_fingerprint=(
                            request_fingerprint if idempotency_key is not None else None
                        ),
                    )
                    doc = await _finish_document_filesystem_mutation(
                        _commit_document_upload_with_reconciliation(
                            db,
                            doc,
                            entity_id=entity_id,
                            owner_id=owner_id,
                            idempotency_key=idempotency_key,
                            request_fingerprint=request_fingerprint,
                            require_source_file=False,
                        )
                    )
                except IntegrityError:
                    await _rollback_database_best_effort(db)
                    existing = await _find_idempotent_document_upload(
                        db,
                        entity_id=entity_id,
                        owner_id=owner_id,
                        idempotency_key=idempotency_key,
                    )
                    if existing is None:
                        raise
                    doc = await _validate_idempotent_document_upload(
                        db,
                        existing,
                        request_fingerprint=request_fingerprint,
                    )
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    return await _doc_resp_for_user(db, doc, user)


# ── Chunked upload ───────────────────────────────────────────────────────────
# A proxy in front of the API can refuse a request body far below
# MANOR_MAX_UPLOAD_MB (Cloudflare: 100 MiB), and a browser reports that refusal
# only after sending the whole body. A client sends a larger file as parts,
# one request each, then asks for them to be stored through ``upload_document``
# under the upload key as its Idempotency-Key, so the receipt and
# reconciliation contract of a single-request upload still holds.


class ChunkedUploadBeginRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=1024)
    size: int = Field(ge=1)
    folder_id: str | None = None


class ChunkedUploadCompleteRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=1024)
    size: int = Field(ge=1)
    content_type: str | None = Field(default=None, max_length=255)


class ChunkedUploadStateResponse(BaseModel):
    # Every part is ``part_size`` bytes except the last, which holds the rest.
    part_size: int
    part_count: int
    # Parts already staged with the expected size; the client skips them.
    received_parts: list[int]
    # The file was stored by an earlier attempt: go straight to complete.
    completed: bool = False


class ChunkedUploadPartResponse(BaseModel):
    part_number: int
    size: int


class ChunkedUploadFailure(BaseModel):
    """The answer a failed completion gave: its HTTP status and ``detail``."""

    status: int
    detail: Any = None


class ChunkedUploadOutcomeResponse(BaseModel):
    """What became of an upload after ``complete`` was called."""

    document: DocumentResponse | None = None
    error: ChunkedUploadFailure | None = None
    # A completion was received and has not answered yet.
    storing: bool = False


def _require_chunked_upload_key(upload_key: str) -> str:
    key = _normalize_upload_idempotency_key(upload_key)
    if key is None:
        raise HTTPException(400, "Upload key is required")
    return key


def _require_chunked_upload_storage() -> None:
    if not settings.MANOR_FS_ENABLED:
        # Parts must be visible to every API replica; without the shared
        # entity filesystem a client keeps to the single-request route.
        raise CodedError(
            409,
            code="document_chunked_upload_unavailable",
            message="Chunked upload is not available on this deployment",
        )
    _require_document_filesystem_ready()


def _chunked_upload_layout(size: int) -> tuple[int, dict[int, int]]:
    """Part size and the expected byte count of each part of a ``size`` file."""
    from packages.core.services.document_upload_parts import upload_part_bytes

    if size > settings.MANOR_MAX_UPLOAD_MB * 1024 * 1024:
        raise CodedError(
            413,
            code="page.knowledge.file_too_large_max_mb",
            message=f"File too large. Max {settings.MANOR_MAX_UPLOAD_MB}MB",
            vars={"max": settings.MANOR_MAX_UPLOAD_MB},
        )
    part_size = upload_part_bytes()
    part_count = -(-size // part_size)
    expected = {number: part_size for number in range(1, part_count)}
    expected[part_count] = size - part_size * (part_count - 1)
    return part_size, expected


async def _require_chunked_upload_capacity(db: AsyncSession, entity_id: str, pending_bytes: int) -> None:
    from packages.core.services.document_service import StorageLimitExceeded
    from packages.core.services.plan_gate import check

    gate = await check(
        db, entity_id, "storage_mb", use_cache=False,
        amount=pending_bytes / (1024 * 1024),
    )
    if not gate.allowed:
        raise StorageLimitExceeded(
            gate.message or "Knowledge base storage limit reached. Upgrade for more.",
            plan=gate.plan, limit=gate.limit, current=gate.current,
        )


@router.post("/chunked-uploads/{upload_key}", response_model=ChunkedUploadStateResponse)
async def begin_chunked_document_upload(
    upload_key: str,
    body: ChunkedUploadBeginRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Admit a file before any of its bytes are sent, and report staged parts.

    Calling it again with the same key resumes: parts listed in
    ``received_parts`` need not be sent a second time.
    """
    from packages.core.services.document_upload_parts import staged_bytes, staged_parts
    from packages.core.services.upload_security import (
        UploadSecurityError,
        require_supported_upload_extension,
    )

    key = _require_chunked_upload_key(upload_key)
    _require_chunked_upload_storage()
    await _require_document_upload(db, user)
    try:
        require_supported_upload_extension(_safe_visible_filename(body.filename, "upload"))
    except UploadSecurityError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    part_size, expected = _chunked_upload_layout(body.size)
    receipt = await _find_idempotent_document_upload(
        db,
        entity_id=user.entity_id,
        owner_id=user.id,
        idempotency_key=key,
    )
    if receipt is not None:
        return ChunkedUploadStateResponse(
            part_size=part_size,
            part_count=len(expected),
            received_parts=[],
            completed=True,
        )
    await _require_upload_folder_access(db, user, body.folder_id)
    async with _document_filesystem_mutation(user.entity_id):
        pending = await asyncio.to_thread(staged_bytes, user.entity_id)
        staged = await asyncio.to_thread(staged_parts, user.entity_id, user.id, key)
        await _require_chunked_upload_capacity(
            db, user.entity_id, pending - sum(staged.values()) + body.size,
        )
    return ChunkedUploadStateResponse(
        part_size=part_size,
        part_count=len(expected),
        received_parts=sorted(
            number for number, size in expected.items() if staged.get(number) == size
        ),
    )


@router.put(
    "/chunked-uploads/{upload_key}/parts/{part_number}",
    response_model=ChunkedUploadPartResponse,
)
async def upload_chunked_document_part(
    upload_key: str,
    part_number: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Stage one part; the request body is the part's raw bytes."""
    import aiofiles
    from packages.core.services.document_upload_parts import (
        staged_bytes, staged_parts, store_part, upload_part_bytes,
    )
    from packages.core.services.entity_fs import EntityFileWriteLockMode

    key = _require_chunked_upload_key(upload_key)
    _require_chunked_upload_storage()
    await _require_document_upload(db, user)
    part_size = upload_part_bytes()
    max_parts = -(-(settings.MANOR_MAX_UPLOAD_MB * 1024 * 1024) // part_size)
    if not 1 <= part_number <= max_parts:
        raise HTTPException(400, "Invalid part number")
    declared_length = request.headers.get("content-length", "")
    if declared_length.isdigit() and int(declared_length) > part_size:
        raise HTTPException(413, f"Part too large. Max {part_size} bytes")
    entity_id = user.entity_id
    owner_id = user.id
    # The body can take minutes on a slow link; do not hold a database
    # connection while it arrives.
    await release_read_transaction(db)

    fd, tmp_path = tempfile.mkstemp(prefix="manor-doc-upload-part-", suffix=".tmp")
    os.close(fd)
    received = 0
    try:
        async with aiofiles.open(tmp_path, "wb") as target:
            async for chunk in request.stream():
                received += len(chunk)
                if received > part_size:
                    raise HTTPException(413, f"Part too large. Max {part_size} bytes")
                await target.write(chunk)
        if received == 0:
            raise HTTPException(400, "Part is empty")
        try:
            async with _document_filesystem_mutation(entity_id):

                async def persist_part():
                    # Begin is advisory: a client can call PUT directly. Recheck
                    # the shared budget under the same lock as the atomic copy,
                    # including other uploaders and excluding the replaced part.
                    pending = await asyncio.to_thread(staged_bytes, entity_id)
                    previous = await asyncio.to_thread(staged_parts, entity_id, owner_id, key)
                    projected = pending - previous.get(part_number, 0) + received
                    await _require_chunked_upload_capacity(db, entity_id, projected)
                    await release_read_transaction(db)
                    await asyncio.to_thread(
                        store_part, entity_id, owner_id, key, part_number, tmp_path,
                        size=received, lock_mode=EntityFileWriteLockMode.ALREADY_HELD,
                    )

                # Do not release the lock or remove the source while a cancelled
                # request's copy is still running in its worker thread.
                await _finish_document_filesystem_mutation(persist_part())
        except EntityFilesystemBusyError as exc:
            raise HTTPException(
                423, "Entity filesystem is busy with another mutation; retry shortly",
            ) from exc
        except EntityFilesystemError as exc:
            raise HTTPException(
                503, f"Document storage is temporarily unavailable: {exc}",
            ) from exc
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    return ChunkedUploadPartResponse(part_number=part_number, size=received)


@router.post(
    "/chunked-uploads/{upload_key}/complete",
    response_model=DocumentResponse,
    status_code=201,
)
async def complete_chunked_document_upload(
    upload_key: str,
    body: ChunkedUploadCompleteRequest,
    folder_id: str | None = Query(None, description="Folder to upload into"),
    visibility: str | None = Query(None, description="private | workspace | entity | public"),
    classification: str | None = Query(None, description="public | internal | confidential | restricted"),
    client_visible: bool | None = Query(None, description="Show in client portal"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Store the staged parts as one Knowledge document.

    The upload key is the document's Idempotency-Key: an ambiguous answer is
    settled through ``GET /upload-receipts/{upload_key}``, and completing a
    stored upload again returns the same document.
    """
    from starlette.datastructures import Headers
    from packages.core.services.document_service import StorageLimitExceeded
    from packages.core.services.document_upload_parts import (
        StagedPartsReader,
        record_completion,
        remove_parts,
        staged_parts,
    )
    from packages.core.services.entity_fs import EntityFileWriteLockMode

    key = _require_chunked_upload_key(upload_key)
    _require_chunked_upload_storage()
    await _require_document_upload(db, user)
    entity_id = user.entity_id
    owner_id = user.id

    async def discard_parts() -> None:
        try:
            await asyncio.to_thread(remove_parts, entity_id, owner_id, key)
        except (EntityFilesystemError, OSError):
            # The expiry sweep removes what this request could not.
            logger.warning("Could not remove staged upload parts for %s", key, exc_info=True)

    receipt = await _find_idempotent_document_upload(
        db,
        entity_id=entity_id,
        owner_id=owner_id,
        idempotency_key=key,
    )
    if receipt is not None:
        # Stored by an earlier attempt, whose parts are gone; the key alone
        # identifies the upload.
        await _require_idempotent_document_upload_visible(db, receipt)
        response = await _doc_resp_for_user(db, receipt, user)
        await discard_parts()
        return response

    async def store_parts() -> DocumentResponse:
        _, expected = _chunked_upload_layout(body.size)
        staged = await asyncio.to_thread(staged_parts, entity_id, owner_id, key)
        missing = [number for number, size in expected.items() if staged.get(number) != size]
        if missing:
            raise CodedError(
                409,
                code="document_upload_parts_incomplete",
                message="Some parts of this upload are missing; send them again",
                vars={"missing_parts": missing[:100]},
            )

        reader = StagedPartsReader(entity_id, owner_id, key, len(expected))
        try:
            return await upload_document(
                file=UploadFile(
                    file=reader,  # type: ignore[arg-type]
                    filename=body.filename,
                    size=body.size,
                    headers=Headers({"content-type": body.content_type or "application/octet-stream"}),
                ),
                folder_id=folder_id,
                visibility=visibility,
                classification=classification,
                client_visible=client_visible,
                idempotency_key=key,
                user=user,
                db=db,
            )
        except EntityFilesystemBusyError as exc:
            raise HTTPException(
                423, "Entity filesystem is busy with another mutation; retry shortly",
            ) from exc
        except EntityFilesystemError as exc:
            # A part changed or vanished while it was read. The parts stay staged
            # so the client can complete again.
            raise HTTPException(
                503, f"Document storage is temporarily unavailable: {exc}",
            ) from exc
        finally:
            await asyncio.to_thread(reader.close)

    async def keep_completion(state: dict[str, object]) -> None:
        async with _document_filesystem_mutation(entity_id):
            # Do not release the lock while a cancelled request's write is
            # still running in its worker thread.
            await _finish_document_filesystem_mutation(asyncio.to_thread(
                record_completion, entity_id, owner_id, key, state,
                lock_mode=EntityFileWriteLockMode.ALREADY_HELD,
            ))

    async def keep_failure(status: int, detail: object) -> None:
        try:
            await keep_completion({"status": status, "detail": detail})
        except (HTTPException, EntityFilesystemError, OSError):
            logger.warning("Could not record the failed upload completion for %s", key, exc_info=True)

    # Storing a large file can outlast the time a proxy waits for this answer,
    # so the outcome route reports that the file is being stored, and then the
    # stored document or this failure. After a failure the parts stay staged:
    # the client may complete again.
    try:
        await keep_completion({"storing": True})
    except (EntityFilesystemError, OSError) as exc:
        raise HTTPException(503, f"Document storage is temporarily unavailable: {exc}") from exc
    try:
        response = await store_parts()
    except HTTPException as exc:
        await keep_failure(exc.status_code, exc.detail)
        raise
    except StorageLimitExceeded as exc:
        await keep_failure(402, exc.plan_limit_detail())
        raise
    except Exception:
        await keep_failure(500, "This upload could not be stored")
        raise
    await discard_parts()
    return response


@router.get("/chunked-uploads/{upload_key}", response_model=ChunkedUploadOutcomeResponse)
async def get_chunked_document_upload_outcome(
    upload_key: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Report what became of a completed upload.

    A client that stopped waiting for the answer of ``complete``, or lost it,
    asks here until it gets the stored document or the reason it was refused.
    """
    from packages.core.services.document_upload_parts import recorded_completion

    key = _require_chunked_upload_key(upload_key)
    # A read of the uploader's own attempt, like the upload receipt: it stays
    # answerable if the upload permission changed while the file was stored.
    document = await _find_idempotent_document_upload(
        db,
        entity_id=user.entity_id,
        owner_id=user.id,
        idempotency_key=key,
    )
    if document is not None:
        await _require_idempotent_document_upload_visible(db, document)
        return ChunkedUploadOutcomeResponse(document=await _doc_resp_for_user(db, document, user))
    if not settings.MANOR_FS_ENABLED:
        return ChunkedUploadOutcomeResponse()
    try:
        state = await asyncio.to_thread(recorded_completion, user.entity_id, user.id, key) or {}
    except (EntityFilesystemError, OSError) as exc:
        raise HTTPException(503, f"Document storage is temporarily unavailable: {exc}") from exc
    if isinstance(state.get("status"), int):
        return ChunkedUploadOutcomeResponse(
            error=ChunkedUploadFailure(status=state["status"], detail=state.get("detail")),
        )
    return ChunkedUploadOutcomeResponse(storing=state.get("storing") is True)


@router.delete("/chunked-uploads/{upload_key}", status_code=204)
async def abort_chunked_document_upload(
    upload_key: str,
    user: User = Depends(get_current_user),
):
    """Drop the staged parts of an upload the user cancelled."""
    from packages.core.services.document_upload_parts import remove_parts

    key = _require_chunked_upload_key(upload_key)
    if settings.MANOR_FS_ENABLED:
        try:
            await asyncio.to_thread(remove_parts, user.entity_id, user.id, key)
        except (EntityFilesystemError, OSError):
            logger.warning("Could not remove staged upload parts for %s", key, exc_info=True)
    return Response(status_code=204)


_CLASS_RANK = {"public": 0, "internal": 1, "confidential": 2, "restricted": 3}
_VIS_RANK = {"private": 0, "workspace": 1, "entity": 2, "public": 3}


async def _enforce_folder_invariants(
    db: AsyncSession,
    *,
    entity_id: str,
    folder_id: str | None,
    visibility: str | None,
    classification: str | None,
    client_visible: bool | None,
) -> tuple[str | None, str | None, bool | None, dict]:
    """When uploading or moving a doc into a folder, enforce RFC §13.3:
      * child classification ≥ folder classification (auto-upgrade)
      * child visibility ⊆ folder visibility (auto-narrow)
      * confidential+ folders mark children non-client_visible

    Returns the (possibly adjusted) tuple + an ``adjustments`` dict so the
    response can show "auto-upgraded to confidential because of folder rules"
    in the UI. ``folder_id=None`` (root) is a no-op.
    """
    adjustments: dict = {}
    if not folder_id:
        return visibility, classification, client_visible, adjustments
    from packages.core.models.document import DocumentFolder

    folder = (
        await db.execute(
            select(DocumentFolder).where(
                DocumentFolder.id == folder_id,
                DocumentFolder.entity_id == entity_id,
            )
        )
    ).scalar_one_or_none()
    if not folder:
        return visibility, classification, client_visible, adjustments

    f_class = getattr(folder, "classification", None)
    f_vis = getattr(folder, "visibility", None)
    f_client = getattr(folder, "client_visible", None)

    # Floor: child classification cannot be below folder's.
    if f_class:
        current = classification or "internal"
        if _CLASS_RANK.get(current, 1) < _CLASS_RANK.get(f_class, 1):
            adjustments["classification"] = {"from": current, "to": f_class, "reason": "folder rule"}
            classification = f_class

    # Placing content in a Workspace folder is the sharing action. Its
    # document/folder projection must be readable by that Workspace, even
    # when the source was private or a caller requested a wider audience.
    workspace_binding = await _workspace_storage_for_folder(
        db, entity_id=entity_id, folder_id=folder_id,
    )
    if workspace_binding:
        if visibility != "workspace":
            adjustments["visibility"] = {
                "from": visibility, "to": "workspace", "reason": "workspace folder",
            }
        visibility = "workspace"
    elif f_vis:
        current_v = visibility or "entity"
        if _VIS_RANK.get(current_v, 2) > _VIS_RANK.get(f_vis, 2):
            adjustments["visibility"] = {"from": current_v, "to": f_vis, "reason": "folder rule"}
            visibility = f_vis

    # confidential+ folder forces children non-client_visible.
    if f_client is False or classification in ("confidential", "restricted"):
        if client_visible:
            adjustments["client_visible"] = {"from": True, "to": False, "reason": "folder rule"}
            client_visible = False

    return visibility, classification, client_visible, adjustments


def _apply_permission_overrides(
    doc,
    user_id: str,
    visibility: str | None,
    classification: str | None,
    client_visible: bool | None,
) -> None:
    """Apply permission-v1 field overrides on a freshly synced document.

    Used by the FS-enabled upload path where ``sync_file_to_knowledge``
    creates the row with defaults. The direct ``create_document`` path
    accepts these as kwargs and does not need this helper.
    """
    if visibility is not None:
        doc.visibility = visibility
    else:
        doc.visibility = USER_ROOT_DOCUMENT_DEFAULT_VISIBILITY
    if classification is not None:
        doc.classification = classification
    if client_visible is not None:
        doc.client_visible = client_visible
    if not getattr(doc, "owner_id", None):
        doc.owner_id = user_id


# ── Create blank document ──

class CreateBlankRequest(BaseModel):
    name: str
    file_type: str = "md"  # md, txt, docx, pptx, xlsx, csv, diagram.json


def _blank_diagram_bytes(title: str) -> bytes:
    document = {
        "version": "editable_diagram_v1",
        "id": "diagram_blank",
        "title": title or "Untitled diagram",
        "canvas": {
            "width": 2400,
            "height": 1600,
            "unit": "px",
            "originX": -120,
            "originY": -90,
        },
        "theme": {
            "fontFamily": "Inter, ui-sans-serif, system-ui, sans-serif",
            "labelFontFamily": "Times New Roman, serif",
            "palette": {
                "line": "#111827",
                "accent": "#008cad",
                "containerStroke": "#55a9e6",
                "paper": "#ffffff",
                "text": "#111827",
                "muted": "#64748b",
            },
        },
        "elements": [],
        "groups": [],
        "constraints": [],
    }
    return f"{json.dumps(document, ensure_ascii=False, indent=2)}\n".encode("utf-8")


def _minimal_pptx_bytes(title: str, content: str = "") -> bytes:
    """Create a tiny valid PPTX without optional third-party dependencies."""
    from xml.sax.saxutils import escape

    safe_title = escape(title or "Presentation")
    body = "\n".join(line.strip() for line in (content or "").splitlines() if line.strip())
    body = escape(body[:4000])
    body_shape = ""
    if body:
        body_shape = f"""
      <p:sp>
        <p:nvSpPr><p:cNvPr id="3" name="Body"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>
        <p:spPr><a:xfrm><a:off x="1371600" y="3200400"/><a:ext cx="9453600" cy="1828800"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln></p:spPr>
        <p:txBody><a:bodyPr wrap="square"/><a:lstStyle/><a:p><a:r><a:rPr lang="en-US" sz="1800"><a:solidFill><a:srgbClr val="E2E8F0"/></a:solidFill></a:rPr><a:t>{body}</a:t></a:r></a:p></p:txBody>
      </p:sp>"""

    files = {
        "[Content_Types].xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
  <Override PartName="/ppt/slides/slide1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>
  <Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>
  <Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>
  <Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>
</Types>""",
        "_rels/.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>""",
        "docProps/app.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><Application>Manor AI</Application><PresentationFormat>On-screen Show (16:9)</PresentationFormat><Slides>1</Slides></Properties>""",
        "docProps/core.xml": f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{safe_title}</dc:title></cp:coreProperties>""",
        "ppt/presentation.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>
  <p:sldIdLst><p:sldId id="256" r:id="rId2"/></p:sldIdLst>
  <p:sldSz cx="12192000" cy="6858000" type="wide"/><p:notesSz cx="6858000" cy="9144000"/>
</p:presentation>""",
        "ppt/_rels/presentation.xml.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>
</Relationships>""",
        "ppt/slides/slide1.xml": f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld>
    <p:bg><p:bgPr><a:solidFill><a:srgbClr val="0F172A"/></a:solidFill></p:bgPr></p:bg>
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
      <p:sp>
        <p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>
        <p:spPr><a:xfrm><a:off x="914400" y="2057400"/><a:ext cx="10363200" cy="1371600"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/><a:ln><a:noFill/></a:ln></p:spPr>
        <p:txBody><a:bodyPr wrap="square" anchor="mid"/><a:lstStyle/><a:p><a:pPr algn="ctr"/><a:r><a:rPr lang="en-US" sz="4400" b="1"><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill></a:rPr><a:t>{safe_title}</a:t></a:r></a:p></p:txBody>
      </p:sp>{body_shape}
    </p:spTree>
  </p:cSld>
  <p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>
</p:sld>""",
        "ppt/slides/_rels/slide1.xml.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
</Relationships>""",
        "ppt/slideLayouts/slideLayout1.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank" preserve="1"><p:cSld name="Blank"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>""",
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>
</Relationships>""",
        "ppt/slideMasters/slideMaster1.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld><p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/><p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst><p:txStyles><p:titleStyle/><p:bodyStyle/><p:otherStyle/></p:txStyles></p:sldMaster>""",
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>
</Relationships>""",
        "ppt/theme/theme1.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Manor"><a:themeElements><a:clrScheme name="Manor"><a:dk1><a:srgbClr val="0F172A"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1><a:dk2><a:srgbClr val="1E293B"/></a:dk2><a:lt2><a:srgbClr val="F8FAFC"/></a:lt2><a:accent1><a:srgbClr val="0F766E"/></a:accent1><a:accent2><a:srgbClr val="2563EB"/></a:accent2><a:accent3><a:srgbClr val="7C3AED"/></a:accent3><a:accent4><a:srgbClr val="DC2626"/></a:accent4><a:accent5><a:srgbClr val="D97706"/></a:accent5><a:accent6><a:srgbClr val="059669"/></a:accent6><a:hlink><a:srgbClr val="2563EB"/></a:hlink><a:folHlink><a:srgbClr val="7C3AED"/></a:folHlink></a:clrScheme><a:fontScheme name="Manor"><a:majorFont><a:latin typeface="Calibri"/></a:majorFont><a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme><a:fmtScheme name="Manor"><a:fillStyleLst/><a:lnStyleLst/><a:effectStyleLst/><a:bgFillStyleLst/></a:fmtScheme></a:themeElements></a:theme>""",
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, xml in files.items():
            zf.writestr(path, xml)
    return buf.getvalue()


async def _generate_pptx_bytes(title: str, content: str = "") -> bytes:
    from packages.core.services.docgen_service import generate_pptx

    try:
        return await generate_pptx(title, content)
    except RuntimeError as exc:
        if "python-pptx is required" not in str(exc):
            raise
        return await asyncio.to_thread(_minimal_pptx_bytes, title, content)


def _blank_xlsx_bytes() -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


@router.post("/create-blank", response_model=DocumentResponse, status_code=201)
async def create_blank_document(
    body: CreateBlankRequest,
    _gate=Depends(require_plan("storage_mb")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a blank document (markdown, text, etc.)."""
    await _require_document_upload(db, user)
    settings = get_settings()
    ext = _safe_file_extension(body.file_type)
    base_name = _safe_visible_filename(body.name, "Untitled")
    filename = base_name if "." in base_name else f"{base_name}.{ext}"
    filename = _safe_visible_filename(filename, f"Untitled.{ext}")

    BLANK_CONTENT: dict[str, bytes] = {
        "md": b"",
        "txt": b"",
        "csv": b"",
        "json": b"{}",
        "html": b"<!DOCTYPE html>\n<html><head><title></title></head><body></body></html>",
    }
    if ext in ("docx", "doc"):
        from packages.core.services.docgen_service import generate_docx

        content = await generate_docx(os.path.splitext(filename)[0] or "Untitled", "")
        mime_type = DOCX_MIME
    elif ext in ("pptx", "ppt", "dps"):
        content = await _generate_pptx_bytes(os.path.splitext(filename)[0] or "Untitled", "")
        mime_type = PPTX_MIME
    elif ext == "xlsx":
        content = _blank_xlsx_bytes()
        mime_type = XLSX_MIME
    elif ext in ("diagram", "diagram.json"):
        diagram_title = (
            filename[: -len(".diagram.json")]
            if filename.lower().endswith(".diagram.json")
            else os.path.splitext(filename)[0]
        )
        content = _blank_diagram_bytes(diagram_title)
        mime_type = "application/json"
    else:
        content = BLANK_CONTENT.get(ext, b"")
        mime_type = f"text/{ext}" if ext in ("md", "txt", "csv", "html") else "application/json"

    file_type = "docx" if ext == "doc" else "pptx" if ext in ("ppt", "dps") else ext
    created_by = user.display_name or user.email
    fs_path = None
    if settings.MANOR_FS_ENABLED:
        _require_document_filesystem_ready()
        async with _document_filesystem_mutation(user.entity_id):

            async def persist_blank_document():
                nonlocal fs_path
                try:
                    fs_path = await _write_document_bytes_atomic(
                        user.entity_id,
                        _unique_document_rel_path(user.entity_id, filename),
                        content,
                        allow_empty=True,
                    )
                    doc = await upsert_document_by_fs_path(
                        db,
                        user.entity_id,
                        name=filename,
                        fs_path=fs_path,
                        file_size=len(content),
                        file_type=file_type,
                        mime_type=mime_type,
                        source="manual",
                        created_by=created_by,
                        owner_id=user.id,
                        visibility=USER_ROOT_DOCUMENT_DEFAULT_VISIBILITY,
                    )
                    doc.source = "manual"
                    doc.created_by = created_by
                    await db.flush()
                    await db.commit()
                    await _invalidate_committed_document_cache(user.entity_id)
                    return doc
                except Exception:
                    await _rollback_database_best_effort(db)
                    await _remove_or_quarantine_document_file(user.entity_id, fs_path)
                    raise

            doc = await _finish_document_filesystem_mutation(
                persist_blank_document(),
            )
    else:
        doc = await create_document(
            db,
            user.entity_id,
            name=filename,
            fs_path=fs_path,
            file_size=len(content),
            file_type=file_type,
            mime_type=mime_type,
            source="manual",
            created_by=created_by,
            owner_id=user.id,
        )
        await db.commit()
        await _invalidate_committed_document_cache(user.entity_id)
    return await _doc_resp_for_user(db, doc, user)


# ── AI Draft ──

def _csv_text_to_xlsx(csv_text: str) -> tuple[bytes, str]:
    """Convert CSV text from LLM into a real XLSX binary file."""
    import csv as csv_mod
    import io

    try:
        from openpyxl import Workbook
    except ImportError:
        # Fallback: save as CSV bytes if openpyxl not installed
        return csv_text.encode("utf-8"), "text/csv"

    wb = Workbook()
    ws = wb.active
    # Strip markdown fences if LLM included them
    cleaned = csv_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.split("\n")
        lines = lines[1:]  # remove opening fence
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines)

    reader = csv_mod.reader(io.StringIO(cleaned))
    for row in reader:
        ws.append(row)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class AiDraftRequest(BaseModel):
    prompt: str
    file_type: str = "md"
    name: str | None = None


@router.post("/ai-draft", response_model=DocumentResponse, status_code=201)
async def create_ai_draft(
    body: AiDraftRequest,
    _gate=Depends(require_plan("storage_mb")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generate a document using AI based on a prompt.

    Creates a placeholder document immediately (vector_status='generating')
    and generates content in the background so the UI stays responsive.
    """
    await _require_document_upload(db, user)
    if not runtime_text_completion_platform_configured():
        raise HTTPException(500, "LLM not configured; missing platform LLM API key")

    ext = _safe_file_extension(body.file_type)

    # Derive filename upfront (placeholder name if auto-generating)
    if body.name:
        base_name = _safe_visible_filename(body.name, "AI Draft")
        filename = base_name if "." in base_name else f"{base_name}.{ext}"
        filename = _safe_visible_filename(filename, f"AI Draft.{ext}")
    else:
        filename = f"AI Draft.{ext}"

    # Determine mime type for the placeholder
    _mime_map: dict[str, str] = {
        "xlsx": XLSX_MIME,
        "docx": DOCX_MIME,
        "doc": DOCX_MIME,
        "pptx": PPTX_MIME,
    }
    mime_type = _mime_map.get(
        ext, f"text/{ext}" if ext in ("md", "txt", "csv", "html", "json") else "application/octet-stream"
    )

    # Create placeholder document immediately
    doc = await create_document(
        db,
        user.entity_id,
        name=filename,
        fs_path=None,
        file_size=0,
        file_type=ext,
        mime_type=mime_type,
        source="ai-draft",
        created_by=(user.display_name or user.email),
        owner_id=user.id,
    )
    # Mark as generating
    doc.vector_status = VectorStatus.GENERATING
    await db.flush()

    resp = await _doc_resp_for_user(db, doc, user)

    async def persist_ai_draft_placeholder() -> None:
        # The background writer must never race a placeholder that is still
        # only visible inside this request transaction.
        await db.commit()
        asyncio.create_task(
            _generate_ai_draft_content(
                doc_id=doc.id,
                entity_id=user.entity_id,
                user_id=user.id,
                prompt=body.prompt,
                ext=ext,
                original_name=filename if body.name else None,
                display_name=user.display_name or user.email,
            )
        )
        await _invalidate_committed_document_cache(user.entity_id)

    await _finish_document_filesystem_mutation(persist_ai_draft_placeholder())

    return resp


async def _generate_ai_draft_content(
    doc_id: str,
    entity_id: str,
    user_id: str | None,
    prompt: str,
    ext: str,
    original_name: str | None,
    display_name: str,
) -> None:
    """Background task: call LLM, write file, update document record."""
    from packages.core.database import async_session as async_session_factory

    async def mark_generation_failed(stage: str, exc: Exception) -> None:
        from sqlalchemy import update

        async with async_session_factory() as db:
            await db.execute(
                update(Document)
                .where(
                    Document.id == doc_id,
                    Document.entity_id == entity_id,
                    Document.is_trashed.is_(False),
                    Document.vector_status == VectorStatus.GENERATING,
                )
                .values(vector_status=VectorStatus.FAILED)
            )
            await db.commit()
        await _invalidate_committed_document_cache(entity_id)
        logger.error("AI draft %s failed for doc %s: %s", stage, doc_id, exc)

    try:
        content_text = await generate_document_ai_draft_content(
            entity_id=entity_id,
            user_id=user_id,
            prompt=prompt,
            file_type=ext,
            document_id=doc_id,
        )
    except Exception as exc:
        await mark_generation_failed("LLM call", exc)
        return

    try:
        # Build the actual file bytes.
        mime_type: str | None = None
        if ext == "xlsx":
            content, mime_type = _csv_text_to_xlsx(content_text)
        elif ext in ("docx", "doc"):
            from packages.core.services.docgen_service import generate_docx

            draft_title = os.path.splitext(original_name or "Document")[0] or "Document"
            content = await generate_docx(draft_title, content_text)
            mime_type = DOCX_MIME
        elif ext == "pptx":
            draft_title = os.path.splitext(original_name or "Presentation")[0] or "Presentation"
            content = await _generate_pptx_bytes(draft_title, content_text)
            mime_type = PPTX_MIME
        else:
            content = content_text.encode("utf-8")
            if ext in ("md", "txt", "csv", "html", "json"):
                mime_type = f"text/{ext}"

        # Derive final filename from content if no name was given.
        if not original_name:
            first_line = content_text.split("\n", 1)[0].strip().lstrip("# ").strip()
            short_name = (first_line[:60] or "AI Draft").rstrip(".")
            filename = f"{short_name}.{ext}"
        else:
            filename = original_name if "." in original_name else f"{original_name}.{ext}"
        filename = _safe_visible_filename(filename, f"AI Draft.{ext}")
    except Exception as exc:
        await mark_generation_failed("file rendering", exc)
        return

    try:
        fs_path = None
        async with async_session_factory() as db:
            if settings.MANOR_FS_ENABLED:
                _require_document_filesystem_ready()
                async with _document_filesystem_mutation(entity_id):

                    async def persist_ai_draft() -> bool:
                        nonlocal fs_path
                        try:
                            current = await db.scalar(
                                select(Document)
                                .where(
                                    Document.id == doc_id,
                                    Document.entity_id == entity_id,
                                    Document.is_trashed.is_(False),
                                    Document.vector_status == VectorStatus.GENERATING,
                                    Document.fs_path.is_(None),
                                )
                                .with_for_update()
                            )
                            if current is None:
                                await db.rollback()
                                return False
                            fs_path = await _write_document_bytes_atomic(
                                entity_id,
                                _unique_document_rel_path(entity_id, filename),
                                content,
                                allow_empty=False,
                            )
                            current.name = filename
                            current.fs_path = fs_path
                            current.file_size = len(content)
                            current.mime_type = mime_type or "application/octet-stream"
                            current.vector_status = VectorStatus.PENDING
                            await db.commit()
                            await _invalidate_committed_document_cache(entity_id)
                            return True
                        except Exception:
                            await _rollback_database_best_effort(db)
                            await _remove_or_quarantine_document_file(entity_id, fs_path)
                            raise

                    persisted = await _finish_document_filesystem_mutation(
                        persist_ai_draft()
                    )
            else:
                current = await db.scalar(
                    select(Document)
                    .where(
                        Document.id == doc_id,
                        Document.entity_id == entity_id,
                        Document.is_trashed.is_(False),
                        Document.vector_status == VectorStatus.GENERATING,
                        Document.fs_path.is_(None),
                    )
                    .with_for_update()
                )
                if current is None:
                    await db.rollback()
                    return
                current.name = filename
                current.file_size = len(content)
                current.mime_type = mime_type or "application/octet-stream"
                current.vector_status = VectorStatus.PENDING
                current.metadata_ = merge_document_metadata(
                    current.metadata_,
                    extra={"content_text": content_text},
                )
                await db.commit()
                await _invalidate_committed_document_cache(entity_id)
                persisted = True
            if not persisted:
                return
    except Exception as exc:  # noqa: BLE001
        await mark_generation_failed("file write", exc)
        return

    try:
        from packages.core.tasks.ai_tasks import process_document_embeddings

        process_document_embeddings.delay(doc_id)
    except Exception:
        pass


# ── Google Drive ──


_GOOGLE_DRIVE_BROWSER_TOKEN_RETIRED = (
    "Google Drive files are now read with your connected Google Drive account, "
    "so a browser access token is no longer accepted. Reload the page and try again."
)


def _reject_google_drive_browser_token(data: Any) -> Any:
    from pydantic_core import PydanticCustomError

    if isinstance(data, dict) and "access_token" in data:
        raise PydanticCustomError(
            "google_drive_browser_token_retired",
            _GOOGLE_DRIVE_BROWSER_TOKEN_RETIRED,
        )
    return data


class GoogleDriveUploadRequest(BaseModel):
    """Import one Drive file with the caller's connected Google Drive.

    The file's name, type, size and modification time are read from Drive
    with the server-held credential. ``name``, ``mime_type``, ``file_size``
    and ``modified_time`` are still accepted from older clients and ignored.
    """

    file_id: str
    folder_id: str | None = None
    connection_id: str | None = Field(default=None, max_length=64)
    name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None
    modified_time: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _no_browser_token(cls, data: Any) -> Any:
        return _reject_google_drive_browser_token(data)


class GoogleDriveSyncRequest(BaseModel):
    """Optional body for a Drive re-sync; the document's stored file id is used.

    ``file_id``, when sent, must match the document's Drive file.
    """

    file_id: str | None = None
    connection_id: str | None = Field(default=None, max_length=64)
    name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None
    modified_time: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _no_browser_token(cls, data: Any) -> Any:
        return _reject_google_drive_browser_token(data)


GOOGLE_EXPORT_MIMES: dict[str, str] = {
    "application/vnd.google-apps.document": "application/pdf",
    "application/vnd.google-apps.spreadsheet": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.google-apps.presentation": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

EXPORT_EXTENSIONS: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}

_GOOGLE_DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files/"
# Drive file ids are URL-safe base64-style tokens (letters, digits, "-" and
# "_"). Anything else is refused before it reaches a Google API URL.
_GOOGLE_DRIVE_FILE_ID_RE = re.compile(r"[A-Za-z0-9_-]{10,128}")
_GOOGLE_DRIVE_MAX_REDIRECTS = 3
_GOOGLE_NATIVE_MIME_PREFIX = "application/vnd.google-apps."


@dataclass(frozen=True)
class _GoogleDriveFile:
    file_id: str
    name: str
    mime_type: str
    modified_time: str | None
    size: int | None


@dataclass(frozen=True)
class _GoogleDriveImport:
    file: _GoogleDriveFile
    filename: str
    content: bytes
    mime_type: str


def _require_google_drive_file_id(raw: str | None) -> str:
    value = str(raw or "").strip()
    if not _GOOGLE_DRIVE_FILE_ID_RE.fullmatch(value):
        raise HTTPException(400, "Invalid Google Drive file id")
    return value


def _google_drive_http_client():
    import httpx

    # Redirects are followed by ``_google_drive_send`` only onto Google API
    # and Google content hosts; the bearer token goes to Google API hosts only.
    return httpx.AsyncClient(timeout=60, follow_redirects=False)


def _google_drive_host_kind(url) -> Literal["api", "content"] | None:
    """``api`` for https googleapis.com hosts, ``content`` for googleusercontent.com.

    Anything else (another host, scheme or port) is None and is never fetched.
    """
    if url.scheme != "https" or url.port not in (None, 443):
        return None
    host = (url.host or "").lower().rstrip(".")
    if host == "googleapis.com" or host.endswith(".googleapis.com"):
        return "api"
    if host.endswith(".googleusercontent.com"):
        return "content"
    return None


async def _google_drive_send(client, url: str, *, access_token: str, params: dict[str, str]):
    """GET a Google Drive API URL as a stream; the caller closes the response.

    At most ``_GOOGLE_DRIVE_MAX_REDIRECTS`` redirects are followed, each only
    to an https Google API or Google content host. The Authorization header
    is sent to googleapis.com hosts only; a googleusercontent.com hop (a
    Drive download URL) is fetched without it, like Google's own clients do.
    """
    import httpx

    def build(target, *, query: dict[str, str] | None = None):
        kind = _google_drive_host_kind(target)
        if kind is None:
            raise HTTPException(502, "Google Drive redirected outside Google hosts")
        headers = {"Authorization": f"Bearer {access_token}"} if kind == "api" else {}
        return client.build_request("GET", target, params=query, headers=headers)

    request = build(httpx.URL(url), query=params)
    for _ in range(_GOOGLE_DRIVE_MAX_REDIRECTS + 1):
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise HTTPException(502, "Failed to reach Google Drive") from exc
        if not response.is_redirect:
            return response
        location = response.headers.get("location")
        await response.aclose()
        if not location:
            raise HTTPException(502, "Google Drive returned an invalid redirect")
        request = build(request.url.join(location))
    raise HTTPException(502, "Google Drive redirected too many times")


def _raise_google_drive_status(status_code: int, *, connection_id: str) -> None:
    if status_code == 401:
        raise CodedError(
            409,
            code="integrations.error.oauth_reconnect_required",
            message="This connection needs to be connected again before it can be used.",
            vars={"provider": "google_drive", "connection_id": connection_id},
        )
    if status_code == 404:
        raise HTTPException(404, "Google Drive file not found or not available to this connection")
    raise HTTPException(502, f"Failed to download from Google Drive: {status_code}")


def _google_drive_file_too_large() -> CodedError:
    return CodedError(
        413,
        code="page.knowledge.file_too_large_max_mb",
        message=f"File too large. Max {settings.MANOR_MAX_UPLOAD_MB}MB",
        vars={"max": settings.MANOR_MAX_UPLOAD_MB},
    )


async def _fetch_google_drive_file(
    client, file_id: str, *, access_token: str, connection_id: str,
) -> _GoogleDriveFile:
    response = await _google_drive_send(
        client,
        f"{_GOOGLE_DRIVE_FILES_URL}{file_id}",
        access_token=access_token,
        params={
            "fields": "id,name,mimeType,size,modifiedTime,trashed",
            "supportsAllDrives": "true",
        },
    )
    try:
        if response.status_code != 200:
            _raise_google_drive_status(response.status_code, connection_id=connection_id)
        body = await response.aread()
    finally:
        await response.aclose()
    try:
        meta = json.loads(body)
    except ValueError as exc:
        raise HTTPException(502, "Google Drive returned invalid file details") from exc
    if not isinstance(meta, dict) or meta.get("id") != file_id:
        raise HTTPException(502, "Google Drive returned invalid file details")
    if meta.get("trashed") is True:
        raise HTTPException(404, "Google Drive file not found or not available to this connection")
    name = meta.get("name")
    mime_type = meta.get("mimeType")
    if not isinstance(name, str) or not name.strip() or not isinstance(mime_type, str):
        raise HTTPException(502, "Google Drive returned invalid file details")
    size: int | None = None
    try:
        size = int(meta["size"]) if meta.get("size") is not None else None
    except (TypeError, ValueError):
        size = None
    modified_time = meta.get("modifiedTime")
    return _GoogleDriveFile(
        file_id=file_id,
        name=name,
        mime_type=mime_type,
        modified_time=modified_time if isinstance(modified_time, str) else None,
        size=size,
    )


async def _download_google_drive_bytes(
    client,
    drive_file: _GoogleDriveFile,
    *,
    access_token: str,
    connection_id: str,
) -> bytes:
    max_bytes = settings.MANOR_MAX_UPLOAD_MB * 1024 * 1024
    if drive_file.size is not None and drive_file.size > max_bytes:
        raise _google_drive_file_too_large()
    export_mime = GOOGLE_EXPORT_MIMES.get(drive_file.mime_type)
    if export_mime:
        url = f"{_GOOGLE_DRIVE_FILES_URL}{drive_file.file_id}/export"
        params = {"mimeType": export_mime}
    elif drive_file.mime_type.startswith(_GOOGLE_NATIVE_MIME_PREFIX):
        # Forms, drawings, folders and shortcuts have no file to import.
        raise HTTPException(400, f"Unsupported upload file type: {drive_file.mime_type}")
    else:
        url = f"{_GOOGLE_DRIVE_FILES_URL}{drive_file.file_id}"
        params = {"alt": "media", "supportsAllDrives": "true"}
    response = await _google_drive_send(
        client, url, access_token=access_token, params=params,
    )
    chunks: list[bytes] = []
    total = 0
    try:
        if response.status_code != 200:
            _raise_google_drive_status(response.status_code, connection_id=connection_id)
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise _google_drive_file_too_large()
            chunks.append(chunk)
    finally:
        await response.aclose()
    return b"".join(chunks)


def _google_drive_filename(drive_file: _GoogleDriveFile, export_mime: str | None) -> str:
    import mimetypes

    from packages.core.services.upload_security import ALLOWED_UPLOAD_EXTENSIONS

    filename = _safe_visible_filename(drive_file.name, "google-drive-file")
    if export_mime:
        suffix = EXPORT_EXTENSIONS.get(export_mime, ".pdf")
        if not filename.lower().endswith(suffix):
            filename += suffix
    elif not os.path.splitext(filename)[1]:
        # Drive names often have no extension; name the file after its Drive
        # type so the upload allowlist and signature checks can apply.
        guessed = mimetypes.guess_extension(drive_file.mime_type.split(";", 1)[0].strip())
        if guessed and guessed.lower() in ALLOWED_UPLOAD_EXTENSIONS:
            filename += guessed.lower()
    return _safe_visible_filename(filename, "google-drive-file")


async def _inspect_google_drive_bytes(
    content: bytes, *, filename: str, declared_content_type: str | None,
) -> tuple[bytes, str]:
    """Same gate as ``POST /documents/upload``: allowlist, signatures, AV scan."""
    from packages.core.services.image_metadata import (
        ImageMetadataStripError,
        strip_image_metadata,
    )
    from packages.core.services.upload_security import (
        UploadSecurityError,
        inspect_upload_content,
    )

    if not content:
        raise HTTPException(400, "Google Drive returned an empty file")
    try:
        mime_type = await inspect_upload_content(
            content,
            filename=filename,
            declared_content_type=declared_content_type,
        )
        stripped = await asyncio.to_thread(
            strip_image_metadata, content, media_type=mime_type,
        )
    except ImageMetadataStripError as exc:
        raise CodedError(exc.status_code, code=exc.code, message=str(exc)) from exc
    except UploadSecurityError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return (stripped if stripped is not None else content), mime_type


async def _google_drive_access_token(
    db: AsyncSession, user: User, *, connection_id: str | None,
):
    from packages.core.services.oauth_access_tokens import (
        OAuthAccessTokenUnavailable,
        lease_fresh_oauth_access_token,
    )

    try:
        token = await lease_fresh_oauth_access_token(
            db,
            user_id=user.id,
            entity_id=user.entity_id,
            provider="google_drive",
            connection_id=connection_id,
            reason="oauth.google_drive.knowledge_import",
        )
    except OAuthAccessTokenUnavailable as exc:
        await _rollback_database_best_effort(db)
        raise CodedError(
            exc.status_code, code=exc.code, message=exc.message, vars=exc.vars,
        ) from None
    # Release the account row lock before the Drive download.
    await db.commit()
    return token


async def _import_google_drive_file(
    db: AsyncSession,
    user: User,
    *,
    file_id: str,
    connection_id: str | None,
    filename: str | None = None,
    stored_modified_time: str | None = None,
) -> _GoogleDriveImport | None:
    """Read one Drive file with the caller's connection and run the upload gate.

    ``filename`` overrides the Drive name (a re-sync keeps the document's
    name). Returns None, without downloading, when Drive reports the same
    ``modifiedTime`` as ``stored_modified_time``.
    """
    token = await _google_drive_access_token(db, user, connection_id=connection_id)
    async with _google_drive_http_client() as client:
        drive_file = await _fetch_google_drive_file(
            client,
            file_id,
            access_token=token.access_token,
            connection_id=token.connection_id,
        )
        if (
            stored_modified_time is not None
            and drive_file.modified_time == stored_modified_time
        ):
            return None
        raw = await _download_google_drive_bytes(
            client,
            drive_file,
            access_token=token.access_token,
            connection_id=token.connection_id,
        )
    export_mime = GOOGLE_EXPORT_MIMES.get(drive_file.mime_type)
    final_name = filename or _google_drive_filename(drive_file, export_mime)
    content, mime_type = await _inspect_google_drive_bytes(
        raw,
        filename=final_name,
        declared_content_type=export_mime or drive_file.mime_type,
    )
    return _GoogleDriveImport(
        file=drive_file,
        filename=final_name,
        content=content,
        mime_type=mime_type,
    )


@router.post("/from-google-drive", response_model=DocumentResponse, status_code=201)
async def upload_from_google_drive(
    body: GoogleDriveUploadRequest,
    _gate=Depends(require_plan("storage_mb")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Import a Google Drive file with the caller's connected Google Drive.

    The file is read with the caller's own ``google_drive`` connection (owned
    or shared through a use grant), never a browser-supplied token, and goes
    through the same upload gate as ``POST /documents/upload``.
    """
    await _require_document_upload(db, user)
    file_id = _require_google_drive_file_id(body.file_id)
    if body.folder_id:
        _, folder_by_id = await _load_document_folders(db, user.entity_id)
        folder = folder_by_id.get(body.folder_id)
        if not folder:
            raise HTTPException(404, "Folder not found")
        await _require_folder_capability(
            db,
            user,
            folder,
            {Capability.UPLOAD_TO, Capability.EDIT},
            "Only the folder owner or a user with global management or upload/edit access can upload to this folder",
        )

    settings = get_settings()
    imported = await _import_google_drive_file(
        db,
        user,
        file_id=file_id,
        connection_id=body.connection_id,
    )
    if imported is None:  # only a re-sync passes a stored modified time
        raise HTTPException(502, "Google Drive file could not be read")
    content = imported.content
    filename = imported.filename
    ext = os.path.splitext(filename)[1].lstrip(".")
    actual_mime = imported.mime_type

    fs_path = None
    workspace_binding = await _workspace_storage_for_folder(
        db,
        entity_id=user.entity_id,
        folder_id=body.folder_id,
    )
    # Store external sync metadata for future refreshes.
    metadata = merge_document_metadata(
        origin={"workspace_id": workspace_binding.workspace_id} if workspace_binding else None,
        external={
            "google_drive": {
                "file_id": file_id,
                "modified_time": imported.file.modified_time,
            }
        },
    )
    visibility, classification, client_visible, _ = await _enforce_folder_invariants(
        db,
        entity_id=user.entity_id,
        folder_id=body.folder_id,
        visibility=None,
        classification=None,
        client_visible=None,
    )

    created_by = user.display_name or user.email
    if settings.MANOR_FS_ENABLED:
        _require_document_filesystem_ready()
        async with _document_filesystem_mutation(user.entity_id):

            async def persist_google_document():
                nonlocal fs_path
                try:
                    fs_path = await _write_document_bytes_atomic(
                        user.entity_id,
                        _unique_document_rel_path(
                            user.entity_id,
                            filename,
                            rel_dir=workspace_binding.storage_dir if workspace_binding else None,
                        ),
                        content,
                        allow_empty=False,
                    )
                    doc = await upsert_document_by_fs_path(
                        db,
                        user.entity_id,
                        name=filename,
                        fs_path=fs_path,
                        file_size=len(content),
                        file_type=ext,
                        mime_type=actual_mime,
                        source="google_drive",
                        created_by=created_by,
                        folder_id=body.folder_id,
                        owner_id=user.id,
                        visibility=visibility,
                        classification=classification,
                        client_visible=client_visible,
                    )
                    doc.source = "google_drive"
                    doc.created_by = created_by
                    doc.metadata_ = metadata
                    await db.flush()
                    await _commit_document_and_dispatch_embeddings(
                        db,
                        doc.id,
                        user.entity_id,
                    )
                    return doc
                except Exception:
                    await _rollback_database_best_effort(db)
                    await _remove_or_quarantine_document_file(user.entity_id, fs_path)
                    raise

            doc = await _finish_document_filesystem_mutation(
                persist_google_document(),
            )
    else:
        doc = await create_document(
            db,
            user.entity_id,
            name=filename,
            fs_path=fs_path,
            file_size=len(content),
            file_type=ext,
            mime_type=actual_mime,
            source="google_drive",
            created_by=created_by,
            folder_id=body.folder_id,
            metadata=metadata,
            visibility=visibility,
            classification=classification,
            client_visible=client_visible,
            owner_id=user.id,
        )
        await _finish_document_filesystem_mutation(
            _commit_document_and_dispatch_embeddings(
                db,
                doc.id,
                user.entity_id,
            )
        )

    return await _doc_resp_for_user(db, doc, user)


@router.post("/{doc_id}/sync-google-drive", status_code=200)
async def sync_google_drive_document(
    doc_id: str,
    body: GoogleDriveSyncRequest | None = Body(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Re-download a Google Drive document if Drive reports a newer version.

    Uses the document's stored Drive file id and the caller's own connected
    Google Drive; the new bytes pass the same upload gate as
    ``POST /documents/upload`` before they replace the stored file.
    """
    body = body or GoogleDriveSyncRequest()
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        doc,
        {Capability.EDIT},
        "Only the document owner or a user with global management or edit access can sync this document",
    )
    if doc.source != "google_drive":
        raise HTTPException(400, "Not a Google Drive document")

    doc_meta = doc.metadata_ if isinstance(doc.metadata_, dict) else {}
    external_meta = doc_meta.get("external")
    external_meta = external_meta if isinstance(external_meta, dict) else {}
    legacy_google_meta = doc_meta.get("google_drive")
    legacy_google_meta = legacy_google_meta if isinstance(legacy_google_meta, dict) else {}
    gd_meta = external_meta.get("google_drive") or legacy_google_meta
    gd_meta = gd_meta if isinstance(gd_meta, dict) else {}
    file_id = _require_google_drive_file_id(gd_meta.get("file_id"))
    if body.file_id is not None and body.file_id != file_id:
        raise HTTPException(400, "file_id does not match this document's Google Drive file")
    observed_modified_time = gd_meta.get("modified_time")
    observed_updated_at = doc.updated_at
    document_name = doc.name

    settings = get_settings()
    imported = await _import_google_drive_file(
        db,
        user,
        file_id=file_id,
        connection_id=body.connection_id,
        filename=document_name,
        stored_modified_time=observed_modified_time,
    )
    if imported is None:
        return {"status": "up_to_date"}
    content = imported.content
    new_modified_time = imported.file.modified_time

    async def current_document_for_sync() -> tuple[Document, bool]:
        current = await db.scalar(
            select(Document)
            .where(
                Document.id == doc_id,
                Document.entity_id == user.entity_id,
                Document.is_trashed.is_(False),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if current is None:
            await db.rollback()
            raise HTTPException(404, "Document not found")
        await _require_document_capability(
            db,
            user,
            current,
            {Capability.EDIT},
            "Only the document owner or a user with global management or edit access can sync this document",
        )
        if current.source != "google_drive":
            raise HTTPException(400, "Not a Google Drive document")
        current_meta = current.metadata_ if isinstance(current.metadata_, dict) else {}
        current_external_meta = current_meta.get("external")
        current_external_meta = (
            current_external_meta if isinstance(current_external_meta, dict) else {}
        )
        current_legacy_google_meta = current_meta.get("google_drive")
        current_legacy_google_meta = (
            current_legacy_google_meta
            if isinstance(current_legacy_google_meta, dict)
            else {}
        )
        current_google_meta = (
            current_external_meta.get("google_drive") or current_legacy_google_meta
        )
        current_google_meta = (
            current_google_meta if isinstance(current_google_meta, dict) else {}
        )
        current_modified_time = current_google_meta.get("modified_time")
        if new_modified_time is not None and current_modified_time == new_modified_time:
            return current, True
        if (
            current_modified_time != observed_modified_time
            or current.updated_at != observed_updated_at
        ):
            await db.rollback()
            raise HTTPException(
                409,
                "Document changed while Google Drive content was downloading; retry sync",
            )
        return current, False

    # Release the read/auth transaction before waiting for the entity lock.
    # The document and its edit permission are loaded again while locked.
    await db.commit()

    # Overwrite bytes and commit their metadata under the same mutation boundary.
    if settings.MANOR_FS_ENABLED:
        _require_document_filesystem_ready()
        async with _document_filesystem_mutation(user.entity_id):
            async def persist_google_sync() -> bool:
                current, already_synced = await current_document_for_sync()
                if already_synced:
                    await db.rollback()
                    return False
                document_fs_path = str(
                    current.fs_path
                    or _unique_document_rel_path(user.entity_id, current.name)
                )
                previous_content = await _read_document_file_for_rollback(
                    user.entity_id,
                    document_fs_path,
                )
                try:
                    current.fs_path = await _write_document_bytes_atomic(
                        user.entity_id,
                        document_fs_path,
                        content,
                        allow_empty=False,
                    )
                    current.metadata_ = merge_document_metadata(
                        current.metadata_,
                        external={
                            "google_drive": {
                                "file_id": file_id,
                                "modified_time": new_modified_time,
                            }
                        },
                    )
                    current.file_size = len(content)
                    current.vector_status = VectorStatus.PENDING
                    await _commit_document_and_dispatch_embeddings(
                        db,
                        doc_id,
                        user.entity_id,
                    )
                    return True
                except Exception:
                    await _rollback_database_best_effort(db)
                    await _restore_document_file_after_failure(
                        user.entity_id,
                        document_fs_path,
                        previous_content,
                    )
                    raise

            synced = await _finish_document_filesystem_mutation(
                persist_google_sync()
            )
    else:
        current, already_synced = await current_document_for_sync()
        if already_synced:
            await db.rollback()
            return {"status": "up_to_date"}
        current.metadata_ = merge_document_metadata(
            current.metadata_,
            external={
                "google_drive": {
                    "file_id": file_id,
                    "modified_time": new_modified_time,
                }
            },
        )
        current.file_size = len(content)
        current.vector_status = VectorStatus.PENDING
        await _finish_document_filesystem_mutation(
            _commit_document_and_dispatch_embeddings(
                db,
                doc_id,
                user.entity_id,
            )
        )
        synced = True

    return {"status": "synced" if synced else "up_to_date"}


# ── Create from URL ──

def _url_document_source_to_fetch(doc: Document, entity_id: str) -> str | None:
    if doc.source != "url":
        return None
    metadata = dict(doc.metadata_ or {})
    external = metadata.get("external")
    if not isinstance(external, dict):
        return None
    source_url = str(external.get("source_url") or "").strip()
    if not source_url:
        return None

    if settings.MANOR_FS_ENABLED:
        full_path = _document_full_path(doc, entity_id)
        has_content = bool(full_path and os.path.isfile(full_path))
    else:
        has_content = bool(str(metadata.get("content_text") or "").strip())
    return None if has_content else source_url


async def _dispatch_url_fetch_and_invalidate_cache(
    db: AsyncSession,
    doc: Document,
    entity_id: str,
    source_url: str | None,
) -> None:
    """Dispatch URL work after visible state is durable, then publish cache state."""
    if source_url:
        try:
            from packages.core.tasks.ai_tasks import fetch_and_index_url_document

            fetch_and_index_url_document.delay(doc.id, source_url)
        except Exception:
            logger.warning(
                "Failed to dispatch URL fetch task for %s",
                doc.id,
                exc_info=True,
            )
            doc.vector_status = VectorStatus.FAILED
            doc.metadata_ = merge_document_metadata(
                doc.metadata_,
                extra={
                    "file_integrity": {
                        "status": "unavailable",
                        "source": "url_dispatch",
                        "recoverable": False,
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                    }
                },
            )
            await db.commit()
    await _invalidate_committed_document_cache(entity_id)


async def _commit_document_and_dispatch_url_fetch(
    db: AsyncSession,
    doc: Document,
    entity_id: str,
    source_url: str | None,
) -> None:
    """Commit visible state before dispatching work."""
    await db.commit()
    await _dispatch_url_fetch_and_invalidate_cache(
        db,
        doc,
        entity_id,
        source_url,
    )


class CreateFromUrlRequest(BaseModel):
    url: str
    name: str | None = None

@router.post("/from-url", response_model=DocumentResponse, status_code=201)
async def create_from_url(
    body: CreateFromUrlRequest,
    _gate=Depends(require_plan("storage_mb")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a document by fetching content from a URL.

    Returns immediately with a placeholder document card. The actual URL
    fetch, file write, and embedding indexing happen in a background task.
    """
    await _require_document_upload(db, user)
    url = body.url.strip()
    if not url:
        raise HTTPException(422, "URL is required")

    filename = _safe_visible_filename(body.name or url.rstrip("/").split("/")[-1] or "download", "download")
    if "." not in filename:
        filename += ".html"  # best guess until we fetch content-type
    filename = _safe_visible_filename(filename, "download.html")
    ext = os.path.splitext(filename)[1].lstrip(".")

    # Create document record immediately (placeholder)
    doc = await create_document(
        db,
        user.entity_id,
        name=filename,
        file_type=ext,
        source="url",
        created_by=(user.display_name or user.email),
        metadata=merge_document_metadata(external={"source_url": url}),
        owner_id=user.id,
    )
    await _finish_document_filesystem_mutation(
        _commit_document_and_dispatch_url_fetch(
            db,
            doc,
            user.entity_id,
            url,
        )
    )

    return await _doc_resp_for_user(db, doc, user)


# ── Groups (fixed paths — before /{doc_id}) ──


class BatchAddToGroupRequest(BaseModel):
    document_ids: list[str]
    group_id: str


@router.post("/groups/batch-add", status_code=200)
async def batch_add_to_group(
    body: BatchAddToGroupRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Add multiple existing documents to a knowledge group in one request."""
    group = await _require_document_group_manager(db, user, body.group_id)
    workspace_id = str(group.workspace_id or "").strip() or None
    document_ids = list(dict.fromkeys(
        str(document_id).strip()
        for document_id in body.document_ids
        if str(document_id).strip()
    ))
    visible_documents = []
    for doc_id in document_ids:
        doc = await get_visible_document(
            db,
            doc_id,
            user.entity_id,
            user_id=user.id,
            role=user.role,
            workspace_id=workspace_id,
        )
        if doc is not None:
            visible_documents.append(doc)
    manageable_documents, _ = await partition_documents_by_capability(
        db,
        visible_documents,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
        required_capability=Capability.MANAGE_METADATA,
        workspace_id=workspace_id,
    )
    added = await add_documents_to_group(
        db,
        [document.id for document in manageable_documents],
        group.id,
        entity_id=user.entity_id,
    )
    visibility_changed = False
    if workspace_id:
        for document in manageable_documents:
            if document.visibility == "private":
                document.visibility = "workspace"
                visibility_changed = True
    if workspace_id and (added or visibility_changed):
        await db.commit()
        await mark_workspace_knowledge_changed(user.entity_id, workspace_id)
    return {"added": added, "total": len(body.document_ids)}


@router.get("/groups", response_model=list[DocumentGroupResponse])
async def list_my_groups(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    groups = await list_groups(db, user.entity_id)
    readable_workspace_ids = await readable_workspace_ids_for_user(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    from packages.core.models.workspace import Workspace

    active_workspace_ids = set((await db.execute(
        select(Workspace.id).where(
            Workspace.entity_id == user.entity_id,
            Workspace.deleted_at.is_(None),
        )
    )).scalars())
    if readable_workspace_ids is not None:
        active_workspace_ids.intersection_update(readable_workspace_ids)
    groups = [
        group
        for group in groups
        if not group.workspace_id or group.workspace_id in active_workspace_ids
    ]
    return [DocumentGroupResponse(id=g.id, entity_id=g.entity_id, name=g.name, workspace_id=g.workspace_id) for g in groups]


@router.post("/groups", response_model=DocumentGroupResponse, status_code=201)
async def create_new_group(
    req: CreateGroupRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if req.workspace_id:
        workspace = await lock_workspace_access_boundary(
            db,
            workspace_id=req.workspace_id,
            entity_id=user.entity_id,
        )
        if workspace is None or workspace.deleted_at is not None:
            raise HTTPException(404, "Workspace not found")
        if not await user_can_manage_workspace(
            db,
            workspace_id=req.workspace_id,
            user_id=user.id,
            entity_role=user.role,
        ):
            raise HTTPException(403, "Only Workspace owners/admins can create groups")
        try:
            group = await create_workspace_knowledge_group(
                db,
                entity_id=user.entity_id,
                workspace_id=req.workspace_id,
                name=req.name,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        await db.commit()
        await mark_workspace_knowledge_changed(user.entity_id, req.workspace_id)
        await db.refresh(group)
    else:
        group = await create_group(db, user.entity_id, name=req.name)
    return DocumentGroupResponse(id=group.id, entity_id=group.entity_id, name=group.name, workspace_id=group.workspace_id)


# ── Trash (fixed paths — before /{doc_id}) ──

@router.get("/trash", response_model=list[DocumentResponse])
async def list_trashed_documents(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    docs = await list_trash(db, user.entity_id)
    access_ctx = await DocumentAccessContext.load(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    await access_ctx.preload_documents(db, docs)
    docs = [
        document
        for document in docs
        if not access_ctx.document_entity_is_unavailable(document)
    ]
    if not await effective_user_has_permission(db, user, Permission.DOCS_DELETE):
        docs = [
            d
            for d in docs
            if await _can_use_document_capability_from_context(
                db,
                user,
                d,
                {Capability.DELETE},
                access_ctx,
            )
        ]
    return [await _doc_resp_for_user(db, d, user, access_ctx) for d in docs]


@router.post("/trash/empty", status_code=204)
async def empty_trash_endpoint(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entity_id = str(user.entity_id)

    async def persist_empty_trash() -> int:
        # Do not cache permission state or retain a database transaction while
        # waiting for an in-flight file mutation. Authorize after the lock.
        await check_effective_user_permission(db, user, Permission.DOCS_DELETE)
        try:
            count = await empty_trash(db, entity_id)
        except DocumentMutationConflictError as exc:
            await _rollback_database_best_effort(db)
            raise HTTPException(409, str(exc)) from exc
        except BaseException:
            await _rollback_database_best_effort(db)
            raise
        await _invalidate_committed_document_cache(entity_id)
        return count

    if settings.MANOR_FS_ENABLED:
        await db.commit()
        async with _document_filesystem_mutation(entity_id):
            await _finish_document_filesystem_mutation(persist_empty_trash())
        from packages.core.services.workspace_artifact_purge import (
            ARTIFACT_CLEANUP_KIND_FILE,
            DOCUMENT_DERIVED_TREE_CACHE_ROOTS,
            DOCUMENT_VERSION_SNAPSHOT_ROOT,
            drain_workspace_artifact_purge_jobs,
        )

        for cache_root in (*DOCUMENT_DERIVED_TREE_CACHE_ROOTS, DOCUMENT_VERSION_SNAPSHOT_ROOT):
            await drain_workspace_artifact_purge_jobs(
                db,
                limit=1000,
                entity_id=entity_id,
                storage_base_prefix=f"{cache_root}/",
            )
        await drain_workspace_artifact_purge_jobs(
            db,
            limit=1000,
            entity_id=entity_id,
            target_kind=ARTIFACT_CLEANUP_KIND_FILE,
        )
    else:
        await _finish_document_filesystem_mutation(persist_empty_trash())


# ── Slide images (server-rendered PPTX) ──

SLIDE_RENDER_BUSY_RETRY_AFTER_SECONDS = 3


def _slide_image_dimensions(paths: list[str]) -> list[tuple[int, int] | None]:
    from packages.core.services.slide_renderer import read_png_dimensions

    return [read_png_dimensions(path) for path in paths]


@router.get("/{doc_id}/slides")
async def get_slide_images(
    doc_id: str,
    request: Request = None,  # type: ignore[assignment]
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return list of rendered slide image URLs for a PPTX document.

    A render that cannot get a slot within the interactive admission window
    answers 503 ``office_render_busy`` with ``Retry-After``; clients keep their
    interim preview and retry instead of treating it as a hard failure.
    """
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    if not _is_pptx_document(doc):
        raise HTTPException(400, "Not a presentation file")
    if not doc.fs_path or not settings.MANOR_FS_ENABLED:
        raise HTTPException(404, "No file on disk")

    entity_id = str(user.entity_id)
    user_id = str(user.id)
    user_role = user.role
    cache_dir = os.path.join(settings.MANOR_FS_ROOT, entity_id, ".slide-cache", doc_id)
    await db.rollback()

    async with _document_filesystem_mutation(entity_id):
        current_doc = await get_visible_document(
            db,
            doc_id,
            entity_id,
            user_id=user_id,
            role=user_role,
        )
        if not current_doc:
            raise HTTPException(404, "Document not found")
        if not _is_pptx_document(current_doc):
            raise HTTPException(400, "Not a presentation file")
        pptx_path = _document_full_path(current_doc, entity_id)
        if not pptx_path or not os.path.isfile(pptx_path):
            raise HTTPException(404, "File not found on disk")
        source_ext = _presentation_source_format(current_doc)
        source_snapshot = await asyncio.to_thread(
            _capture_document_source_snapshot,
            pptx_path,
        )
        await db.rollback()

    async def render_preview():
        from packages.core.services.slide_renderer import (
            INTERACTIVE_RENDER_ADMISSION_TIMEOUT_SECONDS,
            OfficeRenderAbandonedError,
            OfficeRenderBusyError,
            OfficeRenderLimitError,
            render_slides,
        )

        render_kwargs = {
            "source_ext": source_ext,
            "admission_timeout": INTERACTIVE_RENDER_ADMISSION_TIMEOUT_SECONDS,
        }
        if request is not None:
            render_kwargs["should_abandon"] = request.is_disconnected
        try:
            return await render_slides(
                pptx_path,
                cache_dir,
                **render_kwargs,
            )
        except OfficeRenderLimitError as exc:
            raise HTTPException(413, str(exc)) from exc
        except (OfficeRenderBusyError, OfficeRenderAbandonedError) as exc:
            raise HTTPException(
                503,
                {
                    "code": "office_render_busy",
                    "message": "Slide rendering is busy; retry shortly",
                },
                headers={"Retry-After": str(SLIDE_RENDER_BUSY_RETRY_AFTER_SECONDS)},
            ) from exc
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Slide rendering failed for %s: %s",
                doc_id,
                exc,
            )
            raise HTTPException(502, "Slide rendering failed") from exc

    paths = await _finish_document_preview(
        render_preview(),
        db=db,
        doc_id=doc_id,
        entity_id=entity_id,
        user_id=user_id,
        user_role=user_role,
        source_snapshot=source_snapshot,
        accept_result=lambda paths: _publish_rendered_preview_version(
            cache_dir,
            paths,
            source_snapshot.path,
        ),
    )

    version = Path(paths[0]).parent.name if paths else ""
    # Rendered pixel size lets the viewer frame slides at their true aspect
    # before (or without, e.g. legacy .ppt) parsing the deck in the browser.
    dimensions = await asyncio.to_thread(_slide_image_dimensions, paths)
    slides = []
    for i, size in enumerate(dimensions):
        slide = {
            "index": i,
            "url": f"/documents/{doc_id}/slides/{i}?version={version}",
        }
        if size is not None:
            slide["width"], slide["height"] = size
        slides.append(slide)
    payload = {
        "slides": slides,
        "total": len(paths),
        "version": version,
    }
    first_size = next((size for size in dimensions if size is not None), None)
    if first_size is not None:
        payload["width"], payload["height"] = first_size
    return payload


@router.get("/{doc_id}/slides/{slide_index}")
async def get_slide_image(
    doc_id: str,
    slide_index: int,
    version: str = Query(pattern=r"^[0-9a-f]{16}$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return a single rendered slide image as lossless PNG."""
    if not settings.MANOR_FS_ENABLED:
        raise HTTPException(404, "No file on disk")

    entity_id = str(user.entity_id)
    user_id = str(user.id)
    user_role = user.role
    cache_dir = os.path.join(settings.MANOR_FS_ROOT, entity_id, ".slide-cache", doc_id)
    await db.rollback()

    try:
        from packages.core.services.slide_renderer import open_cached_slide

        async with _document_filesystem_mutation(entity_id):
            current_doc = await get_visible_document(
                db,
                doc_id,
                entity_id,
                user_id=user_id,
                role=user_role,
            )
            if not current_doc:
                raise HTTPException(404, "Document not found")
            if not _is_pptx_document(current_doc):
                raise HTTPException(400, "Not a presentation file")
            pptx_path = _document_full_path(current_doc, entity_id)
            if not pptx_path or not os.path.isfile(pptx_path):
                raise HTTPException(404, "File not found on disk")
            await db.rollback()
            rendered_file = await open_cached_slide(
                cache_dir,
                version,
                slide_index,
                pptx_path,
            )
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        # The deck changed (or its cache was pruned) after the slide list was
        # issued; the viewer re-requests /slides for the current version.
        raise HTTPException(
            404,
            {
                "code": "slide_preview_version_not_found",
                "message": "Slide preview version not found",
            },
        ) from exc
    except IndexError as exc:
        raise HTTPException(404, "Slide index out of range") from exc
    except Exception as exc:
        logger.warning(
            "Cached slide read failed for %s version %s slide %s: %s",
            doc_id,
            version,
            slide_index,
            exc,
        )
        raise HTTPException(502, "Slide image could not be read") from exc

    encoded_filename = urllib.parse.quote(f"slide-{slide_index + 1}.png")
    return StreamingResponse(
        _stream_open_file(rendered_file),
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
        },
    )


@router.get("/{doc_id}/slides/{slide_index}/objects/{object_id}")
async def get_slide_object_image(
    doc_id: str,
    slide_index: int,
    object_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return one independently rendered presentation object as transparent PNG."""
    if slide_index < 0 or not re.fullmatch(r"[0-9]+", object_id):
        raise HTTPException(400, "Invalid presentation object reference")
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    if not _is_pptx_document(doc):
        raise HTTPException(400, "Not a presentation file")
    if not doc.fs_path or not settings.MANOR_FS_ENABLED:
        raise HTTPException(404, "No file on disk")
    entity_id = str(user.entity_id)
    user_id = str(user.id)
    user_role = user.role
    cache_dir = os.path.join(
        settings.MANOR_FS_ROOT,
        entity_id,
        ".slide-object-cache",
        doc_id,
    )
    # Object rendering invokes LibreOffice twice and can take long enough that
    # holding an authorization transaction would unnecessarily occupy a pool slot.
    await db.rollback()
    from packages.core.services.slide_renderer import (
        OfficeRenderLimitError,
        PresentationObjectRenderLimitError,
        open_presentation_object,
    )
    from packages.core.services.office_editing import (
        OfficeConversionLimitError,
        OfficeConverterUnavailableError,
        convert_legacy_office_for_editing_cached,
    )
    async with _document_filesystem_mutation(entity_id):
        current_doc = await get_visible_document(
            db,
            doc_id,
            entity_id,
            user_id=user_id,
            role=user_role,
        )
        if not current_doc:
            raise HTTPException(404, "Document not found")
        if not _is_pptx_document(current_doc):
            raise HTTPException(400, "Not a presentation file")
        pptx_path = _document_full_path(current_doc, entity_id)
        if not pptx_path or not os.path.isfile(pptx_path):
            raise HTTPException(404, "File not found on disk")
        source_ext = _presentation_source_format(current_doc)
        source_name = current_doc.name
        source_format = current_doc.file_type
        source_mime = current_doc.mime_type
        source_snapshot = await asyncio.to_thread(
            _capture_document_source_snapshot,
            pptx_path,
        )
        await db.rollback()

    async def render_preview():
        try:
            if source_ext in {"ppt", "dps"}:
                converted = await convert_legacy_office_for_editing_cached(
                    pptx_path,
                    source_name,
                    os.path.join(cache_dir, ".legacy-editable"),
                    source_format=source_format,
                    source_mime=source_mime,
                )
                with tempfile.TemporaryDirectory(
                    prefix="manor-presentation-editable-",
                ) as temporary_dir:
                    editable_path = os.path.join(temporary_dir, "presentation.pptx")
                    try:
                        await _run_thread_to_completion(
                            _copy_open_file_to_path,
                            converted.handle,
                            editable_path,
                        )
                    finally:
                        converted.handle.close()
                    rendered_file = await open_presentation_object(
                        editable_path,
                        cache_dir,
                        slide_index=slide_index,
                        object_id=object_id,
                    )
            else:
                rendered_file = await open_presentation_object(
                    pptx_path,
                    cache_dir,
                    slide_index=slide_index,
                    object_id=object_id,
                )
        except OfficeConverterUnavailableError as exc:
            raise HTTPException(
                503,
                "Office conversion is unavailable on this server",
            ) from exc
        except (OfficeConversionLimitError, OfficeRenderLimitError) as exc:
            raise HTTPException(413, str(exc)) from exc
        except PresentationObjectRenderLimitError as exc:
            raise HTTPException(413, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except Exception as exc:
            logger.warning(
                "Presentation object rendering failed for %s slide %s object %s: %s",
                doc_id,
                slide_index,
                object_id,
                exc,
            )
            raise HTTPException(502, "Presentation object rendering failed") from exc
        return rendered_file

    rendered_file = await _finish_document_preview(
        render_preview(),
        db=db,
        doc_id=doc_id,
        entity_id=entity_id,
        user_id=user_id,
        user_role=user_role,
        release_result=lambda handle: handle.close(),
        source_snapshot=source_snapshot,
    )
    encoded_filename = urllib.parse.quote(
        f"slide-{slide_index + 1}-object-{object_id}.png",
    )
    return StreamingResponse(
        _stream_open_file(rendered_file),
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
        },
    )


# ── Word pages (server-rendered DOCX thumbnails/fallback) ──


def _png_dimensions(path: str) -> tuple[int, int] | None:
    """Read PNG dimensions from IHDR without decoding the page image."""
    try:
        with open(path, "rb") as page_file:
            header = page_file.read(24)
    except OSError:
        return None
    if (
        len(header) != 24
        or header[:8] != b"\x89PNG\r\n\x1a\n"
        or header[12:16] != b"IHDR"
    ):
        return None
    width, height = struct.unpack(">II", header[16:24])
    return (width, height) if width > 0 and height > 0 else None


@router.get("/{doc_id}/pages")
async def get_document_page_images(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return lossless, paginated preview URLs for a Word document."""
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    if not _is_docx_document(doc):
        raise HTTPException(400, "Not a Word document")
    if not doc.fs_path or not settings.MANOR_FS_ENABLED:
        raise HTTPException(404, "No file on disk")

    entity_id = str(user.entity_id)
    user_id = str(user.id)
    user_role = user.role
    cache_dir = os.path.join(
        settings.MANOR_FS_ROOT,
        entity_id,
        ".document-page-cache",
        doc_id,
    )

    # Rendering can invoke external processes for several minutes. Release the
    # read-only authorization transaction before waiting for filesystem work.
    await db.rollback()

    async with _document_filesystem_mutation(entity_id):
        current_doc = await get_visible_document(
            db,
            doc_id,
            entity_id,
            user_id=user_id,
            role=user_role,
        )
        if not current_doc:
            raise HTTPException(404, "Document not found")
        if not _is_docx_document(current_doc):
            raise HTTPException(400, "Not a Word document")
        source_path = _document_full_path(current_doc, entity_id)
        if not source_path or not os.path.isfile(source_path):
            raise HTTPException(404, "File not found on disk")
        document_ext = _document_ext(current_doc)
        source_ext = (
            f".{document_ext}"
            if document_ext in {"doc", "docx", "wps"}
            else ".docx"
        )
        source_snapshot = await asyncio.to_thread(
            _capture_document_source_snapshot,
            source_path,
        )
        await db.rollback()

    async def render_preview():
        try:
            from packages.core.services.slide_renderer import (
                OfficeRenderLimitError,
                render_document_pages,
            )

            return await render_document_pages(
                source_path,
                cache_dir,
                source_ext=source_ext,
            )
        except OfficeRenderLimitError as exc:
            raise HTTPException(413, str(exc)) from exc
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Word page rendering failed for %s: %s",
                doc_id,
                exc,
            )
            raise HTTPException(
                502,
                "High-fidelity Word preview rendering failed",
            ) from exc

    paths = await _finish_document_preview(
        render_preview(),
        db=db,
        doc_id=doc_id,
        entity_id=entity_id,
        user_id=user_id,
        user_role=user_role,
        source_snapshot=source_snapshot,
        accept_result=lambda paths: _publish_rendered_preview_version(
            cache_dir,
            paths,
            source_snapshot.path,
        ),
    )

    version = Path(paths[0]).parent.name if paths else ""
    pages = []
    for index, path in enumerate(paths):
        dimensions = _png_dimensions(path)
        pages.append(
            {
                "index": index,
                "url": f"/documents/{doc_id}/pages/{index}?version={version}",
                "width": dimensions[0] if dimensions else None,
                "height": dimensions[1] if dimensions else None,
            }
        )
    return {
        "pages": pages,
        "total": len(paths),
        "version": version,
    }


@router.get("/{doc_id}/pages/{page_index}")
async def get_document_page_image(
    doc_id: str,
    page_index: int,
    version: str = Query(pattern=r"^[0-9a-f]{16}$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return one server-rendered Word page as a lossless PNG."""
    if not settings.MANOR_FS_ENABLED:
        raise HTTPException(404, "No file on disk")

    entity_id = str(user.entity_id)
    user_id = str(user.id)
    user_role = user.role
    cache_dir = os.path.join(
        settings.MANOR_FS_ROOT,
        entity_id,
        ".document-page-cache",
        doc_id,
    )
    await db.rollback()

    try:
        from packages.core.services.slide_renderer import open_cached_document_page

        async with _document_filesystem_mutation(entity_id):
            current_doc = await get_visible_document(
                db,
                doc_id,
                entity_id,
                user_id=user_id,
                role=user_role,
            )
            if not current_doc:
                raise HTTPException(404, "Document not found")
            if not _is_docx_document(current_doc):
                raise HTTPException(400, "Not a Word document")
            source_path = _document_full_path(current_doc, entity_id)
            if not source_path or not os.path.isfile(source_path):
                raise HTTPException(404, "File not found on disk")
            await db.rollback()
            rendered_file = await open_cached_document_page(
                cache_dir,
                version,
                page_index,
                source_path,
            )
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(404, "Word preview version not found") from exc
    except IndexError as exc:
        raise HTTPException(404, "Page index out of range") from exc
    except Exception as exc:
        logger.warning(
            "Cached Word page read failed for %s version %s page %s: %s",
            doc_id,
            version,
            page_index,
            exc,
        )
        raise HTTPException(502, "Word page image could not be read") from exc

    encoded_filename = urllib.parse.quote(f"page-{page_index + 1}.png")
    return StreamingResponse(
        _stream_open_file(rendered_file),
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
        },
    )


# ── Content read/write (for in-browser editor) ──

@router.put("/{doc_id}/file", response_model=DocumentResponse)
async def replace_document_file_endpoint(
    doc_id: str,
    file: UploadFile = File(...),
    save_session_id: str | None = Form(default=None, min_length=1, max_length=128),
    save_sequence: int | None = Form(default=None, ge=1, le=9_007_199_254_740_991),
    expected_source_sha256: str | None = Form(
        default=None,
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-fA-F]{64}$",
    ),
    _gate=Depends(require_plan("storage_mb")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Replace the binary file for an existing document."""
    if (save_session_id is None) != (save_sequence is None):
        raise HTTPException(
            status_code=422,
            detail="save_session_id and save_sequence must be provided together",
        )
    existing_doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not existing_doc:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        existing_doc,
        {Capability.EDIT},
        "Only the document owner or a user with global management or edit access can replace this document",
    )

    max_bytes = settings.MANOR_MAX_UPLOAD_MB * 1024 * 1024
    chunks: list[bytes] = []
    file_size = 0
    while chunk := await file.read(1024 * 256):
        file_size += len(chunk)
        if file_size > max_bytes:
            raise HTTPException(413, f"File too large. Max {settings.MANOR_MAX_UPLOAD_MB}MB")
        chunks.append(chunk)

    content = b"".join(chunks)
    from packages.core.services.upload_security import UploadSecurityError, inspect_upload_content
    try:
        trusted_mime_type = await inspect_upload_content(
            content,
            filename=file.filename or existing_doc.name,
            declared_content_type=file.content_type,
        )
    except UploadSecurityError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc

    try:
        save_result = await save_document_file(
            db,
            doc_id,
            user.entity_id,
            content,
            filename=file.filename,
            mime_type=trusted_mime_type,
            created_by=(user.display_name or user.email),
            save_session_id=save_session_id,
            save_sequence=save_sequence,
            expected_source_sha256=expected_source_sha256,
            mutation_authorizer=_document_mutation_authorizer(
                user,
                {Capability.EDIT},
                "Only the document owner or a user with global management or edit access can replace this document",
            ),
        )
    except DocumentMutationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except EntityFilesystemStaleWriteError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "stale_write_intent",
                "message": str(exc),
            },
        ) from exc
    except EntityFilesystemBusyError as exc:
        raise HTTPException(
            status_code=423,
            detail="Entity filesystem is busy with another mutation; retry shortly",
        ) from exc
    except EntityFilesystemError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Entity filesystem is temporarily unavailable: {exc}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    if not save_result:
        raise HTTPException(404, "Document not found")
    doc = save_result.document

    if not save_result.replayed:
        try:
            from packages.core.tasks.ai_tasks import process_document_embeddings
            process_document_embeddings.delay(doc.id)
        except Exception:
            pass

    return await _doc_resp_for_user(db, doc, user)


@router.get("/{doc_id}/content")
async def get_document_content_endpoint(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get raw document content for editing."""
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    return await _document_read_response(doc, user, db, text_content=True)


@router.put("/{doc_id}/content")
async def save_document_content_endpoint(
    doc_id: str,
    body: SaveContentRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Save document content."""
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        doc,
        {Capability.EDIT},
        "Only the document owner or a user with global management or edit access can save this document",
    )
    try:
        ok = await save_document_content(
            db,
            doc_id,
            user.entity_id,
            body.content,
            created_by=(user.display_name or user.email),
            save_session_id=body.save_session_id,
            save_sequence=body.save_sequence,
            mutation_authorizer=_document_mutation_authorizer(
                user,
                {Capability.EDIT},
                "Only the document owner or a user with global management or edit access can save this document",
            ),
        )
    except DocumentMutationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except EntityFilesystemStaleWriteError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "stale_write_intent",
                "message": str(exc),
            },
        ) from exc
    except EntityFilesystemBusyError as exc:
        raise HTTPException(
            status_code=423,
            detail="Entity filesystem is busy with another mutation; retry shortly",
        ) from exc
    except EntityFilesystemError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Entity filesystem is temporarily unavailable: {exc}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not ok:
        raise HTTPException(404, "Document not found")
    return {"saved": True}


# ── Download (fixed sub-path — before /{doc_id}) ──

_FIRST_PAGE_THUMBNAIL_EXTS = {
    ".pdf", ".pptx", ".ppt", ".docx", ".doc", ".xlsx", ".xls",
}

_FIRST_PAGE_THUMBNAIL_MIME_EXTS = {
    "application/pdf": ".pdf",
    PPTX_MIME: ".pptx",
    DOCX_MIME: ".docx",
    XLSX_MIME: ".xlsx",
}


def _first_page_thumbnail_ext(doc) -> str | None:
    file_type = (getattr(doc, "file_type", None) or "").strip().lstrip(".").lower()
    file_type_ext = f".{file_type}" if file_type else ""
    name_ext = os.path.splitext(getattr(doc, "name", "") or "")[1].lower()
    mime_ext = _FIRST_PAGE_THUMBNAIL_MIME_EXTS.get((getattr(doc, "mime_type", None) or "").lower(), "")

    for ext in (file_type_ext, name_ext, mime_ext):
        if ext in _FIRST_PAGE_THUMBNAIL_EXTS:
            return ext
    return None


# About 600 px wide on a letter or A4 page, the same bound image thumbnails use.
_FIRST_PAGE_THUMBNAIL_DPI = 72


async def _document_first_page_thumbnail(doc, entity_id: str):
    """Render + serve a first-page JPEG thumbnail for a PDF/office document."""
    source_ext = _first_page_thumbnail_ext(doc)
    if not source_ext:
        raise HTTPException(415, "Thumbnail not available for this file type")
    if not doc.fs_path or not settings.MANOR_FS_ENABLED:
        raise HTTPException(404, "No file on disk")

    source_path = _document_full_path(doc, entity_id)
    if not source_path or not os.path.isfile(source_path):
        raise HTTPException(404, "File not found on disk")

    cache_dir = os.path.join(
        settings.MANOR_FS_ROOT, entity_id, ".doc-thumb-cache", doc.id,
    )
    from packages.core.services.slide_renderer import (
        OfficeRenderLimitError,
        open_first_page,
    )

    rendered_file = None
    try:
        rendered_file, image_path = await open_first_page(
            source_path,
            cache_dir,
            dpi=_FIRST_PAGE_THUMBNAIL_DPI,
            source_ext=source_ext,
        )
        response = FileResponse(
            path=image_path,
            media_type="image/jpeg",
            filename=f"{os.path.splitext(doc.name)[0] or doc.id}-thumbnail.jpg",
            headers={"Cache-Control": "private, max-age=300"},
        )
    except OfficeRenderLimitError as exc:
        raise HTTPException(413, str(exc)) from exc
    except Exception as exc:
        if rendered_file is not None:
            rendered_file.close()
        logger.warning(
            "Document thumbnail render failed for %s: %s", doc.id, exc,
        )
        raise HTTPException(502, "Thumbnail rendering failed") from exc

    return rendered_file, response


async def _generate_image_thumbnail(source_path: str, target_path: str) -> None:
    """Create a bounded JPEG preview without sending the source image."""
    from packages.core.services.media_variants import render_image_thumbnail

    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    async with _THUMBNAIL_SLOTS:
        await asyncio.to_thread(render_image_thumbnail, source_path, target_path)


def _thumbnail_variant_source(doc):
    """The fields that name a Document's display-media version, detached from its session."""
    if not (getattr(doc, "fs_path", None) or getattr(doc, "file_url", None)):
        return None
    return SimpleNamespace(
        id=doc.id, entity_id=doc.entity_id, name=doc.name, fs_path=doc.fs_path, file_size=doc.file_size,
        file_url=doc.file_url,
        file_type=doc.file_type, mime_type=doc.mime_type, content_sha256=doc.content_sha256,
        metadata_=dict(doc.metadata_ or {}),
    )


async def _backfill_thumbnail_variant(doc, entity_id: str, thumb_path: str | None = None, *, data: bytes | None = None) -> None:
    """Also publish this thumbnail at its versioned manor-media path.

    Older Documents (and writes whose worker dispatch was lost) get their
    variant the first time someone asks for the API thumbnail; the worker
    then records it, so later list responses can sign it.
    """
    from packages.core.services.media_urls import content_version, media_signing_enabled, thumbnail_source_kind
    from packages.core.services.media_variants import (
        publish_variant_bytes,
        publish_variant_file,
        schedule_display_variants,
        variant_path,
    )

    if doc is None or not media_signing_enabled() or thumbnail_source_kind(doc) is None:
        return
    # Also restores a recorded variant whose file went missing (a signed URL
    # answered 404 and the browser fell back here).
    version = content_version(doc)
    if version is not None:
        target = variant_path(_entity_root(entity_id), doc.id, version)
        if not os.path.isfile(target):
            try:
                if data is not None:
                    await asyncio.to_thread(publish_variant_bytes, data, target)
                elif thumb_path:
                    await asyncio.to_thread(publish_variant_file, thumb_path, target)
            except OSError:
                logger.info("thumbnail variant backfill failed for %s", doc.id, exc_info=True)
    # Remote cache misses may already have a failed backfill record. The bytes
    # just published by this authorized request are now available for recording.
    schedule_display_variants(doc, check=bool(doc.fs_path))


async def _cache_thumbnail_file_response(doc, response: FileResponse) -> FileResponse:
    stored = await cache_document_blob_from_path(
        doc,
        "thumbnail",
        str(response.path),
        media_type="image/jpeg",
    )
    response.headers["X-Knowledge-Cache"] = "miss-stored" if stored else "miss-bypass"
    return response


async def _revalidate_thumbnail_response(
    db: AsyncSession,
    *,
    document: Document,
    user: User,
) -> None:
    prepared_key = document_hot_cache_key(document, "thumbnail")
    document_id = document.id
    entity_id = user.entity_id
    user_id = user.id
    role = user.role
    await db.rollback()
    current_doc = await get_visible_document(
        db, document_id, entity_id, user_id=user_id, role=role,
    )
    if current_doc is None:
        raise HTTPException(404, "Document not found")
    if document_hot_cache_key(current_doc, "thumbnail") != prepared_key:
        raise HTTPException(409, "Document changed while thumbnail was being prepared")


@router.get("/{doc_id}/thumbnail")
async def document_thumbnail(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    cached_key = document_hot_cache_key(doc, "thumbnail")
    cached_thumbnail = await get_cached_document_blob(doc, "thumbnail")
    if cached_thumbnail is not None:
        # The Redis await can race a share revocation, trash, or file edit.
        # Never let a week-long byte cache become a week-long permission cache.
        entity_id = user.entity_id
        user_id = user.id
        role = user.role
        await db.rollback()
        current_doc = await get_visible_document(
            db, doc_id, entity_id, user_id=user_id, role=role,
        )
        if current_doc is None:
            raise HTTPException(404, "Document not found")
        if document_hot_cache_key(current_doc, "thumbnail") == cached_key:
            # These are the current version's bytes (the cache key matched).
            await _backfill_thumbnail_variant(
                _thumbnail_variant_source(current_doc), entity_id, data=cached_thumbnail.data,
            )
            return Response(
                content=cached_thumbnail.data,
                media_type=cached_thumbnail.media_type,
                headers={
                    "Cache-Control": "private, max-age=300",
                    "X-Knowledge-Cache": "redis-hit",
                    "X-Thumbnail-Cache": "redis-hit",
                },
            )
        doc = current_doc

    # A cache miss may download the source, render with PIL or run ffmpeg.
    # Do not hold the read transaction (an admission permit and a pooled
    # connection) across that; every generating path revalidates access in a
    # fresh transaction before responding.
    await release_read_transaction(db)

    if _is_image_document(doc):
        source_path = _document_full_path(doc, user.entity_id)
        remote_source_path: str | None = None
        if source_path and os.path.isfile(source_path):
            source_mtime = os.path.getmtime(source_path)
        elif doc.file_url:
            source_stamp = getattr(doc, "updated_at", None) or getattr(doc, "created_at", None)
            source_mtime = source_stamp.timestamp() if source_stamp else 0
        else:
            raise HTTPException(404, "Image file is not available for thumbnail generation")
        thumb_path = _thumbnail_cache_path(user.entity_id, doc.id)
        disk_hit = (
            os.path.isfile(thumb_path)
            and os.path.getsize(thumb_path) > 0
            and os.path.getmtime(thumb_path) >= source_mtime
        )
        if not disk_hit:
            if not source_path or not os.path.isfile(source_path):
                remote_source_path = f"{thumb_path}.{doc.id}.source.tmp"
            try:
                if remote_source_path:
                    await _download_remote_thumbnail_source(doc.file_url, remote_source_path)
                    source_path = remote_source_path
                await _generate_image_thumbnail(source_path, thumb_path)
            finally:
                if remote_source_path and os.path.exists(remote_source_path):
                    try:
                        os.remove(remote_source_path)
                    except OSError:
                        pass
        image_response = FileResponse(
            path=thumb_path,
            media_type="image/jpeg",
            filename=f"{os.path.splitext(doc.name)[0] or doc.id}-thumbnail.jpg",
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Thumbnail-Cache": "disk-hit" if disk_hit else "generated",
            },
        )
        image_response = await _cache_thumbnail_file_response(doc, image_response)
        # Read before revalidation, which rolls back and expires the row.
        variant_source = _thumbnail_variant_source(doc)
        variant_entity_id = str(user.entity_id)
        await _revalidate_thumbnail_response(db, document=doc, user=user)
        if variant_source is not None:
            await _backfill_thumbnail_variant(variant_source, variant_entity_id, thumb_path)
        return image_response

    if not _is_video_document(doc):
        # PDFs and office files use the renderer's content-addressed disk cache.
        entity_id = str(user.entity_id)
        user_id = str(user.id)
        user_role = user.role
        await db.rollback()
        async with _document_filesystem_mutation(entity_id):
            current_doc = await get_visible_document(
                db,
                doc_id,
                entity_id,
                user_id=user_id,
                role=user_role,
            )
            if not current_doc:
                raise HTTPException(404, "Document not found")
            document_snapshot = SimpleNamespace(
                id=current_doc.id,
                entity_id=current_doc.entity_id,
                name=current_doc.name,
                fs_path=current_doc.fs_path,
                file_url=current_doc.file_url,
                file_size=current_doc.file_size,
                file_type=current_doc.file_type,
                mime_type=current_doc.mime_type,
                created_at=current_doc.created_at,
                updated_at=current_doc.updated_at,
            )
            source_path = _document_full_path(current_doc, entity_id)
            if not source_path or not os.path.isfile(source_path):
                raise HTTPException(404, "File not found on disk")
            source_snapshot = await asyncio.to_thread(
                _capture_document_source_snapshot,
                source_path,
            )
            await db.rollback()

        async def render_preview():
            rendered_file = None
            try:
                rendered_file, first_page = await _document_first_page_thumbnail(
                    document_snapshot,
                    entity_id,
                )
                cached_response = await _cache_thumbnail_file_response(
                    document_snapshot,
                    first_page,
                )
                response_headers = {
                    key: value
                    for key, value in cached_response.headers.items()
                    if key.lower() not in {
                        "accept-ranges",
                        "content-length",
                        "content-type",
                    }
                }
                return rendered_file, response_headers
            except BaseException:
                if rendered_file is not None:
                    rendered_file.close()
                raise

        rendered_file, response_headers = await _finish_document_preview(
            render_preview(),
            db=db,
            doc_id=doc_id,
            entity_id=entity_id,
            user_id=user_id,
            user_role=user_role,
            release_result=lambda result: result[0].close(),
            source_snapshot=source_snapshot,
        )
        return StreamingResponse(
            _stream_open_file(rendered_file),
            media_type="image/jpeg",
            headers=response_headers,
        )

    source_path = _document_full_path(doc, user.entity_id)
    thumb_path = _thumbnail_cache_path(user.entity_id, doc.id)
    remote_source_path: str | None = None
    if source_path and os.path.isfile(source_path):
        source_mtime = os.path.getmtime(source_path)
    elif doc.file_url:
        source_stamp = getattr(doc, "updated_at", None) or getattr(doc, "created_at", None)
        source_mtime = source_stamp.timestamp() if source_stamp else 0
    else:
        raise HTTPException(404, "Video file is not available for thumbnail generation")

    cache_hit = os.path.isfile(thumb_path) and os.path.getsize(thumb_path) > 0 and os.path.getmtime(thumb_path) >= source_mtime
    if not cache_hit:
        if not source_path or not os.path.isfile(source_path):
            remote_source_path = f"{thumb_path}.{doc.id}.source.tmp"
            try:
                await _download_remote_thumbnail_source(doc.file_url, remote_source_path)
                source_path = remote_source_path
            except Exception:
                if remote_source_path and os.path.exists(remote_source_path):
                    try:
                        os.remove(remote_source_path)
                    except OSError:
                        pass
                raise
        try:
            await _generate_video_thumbnail(source_path, thumb_path)
        finally:
            if remote_source_path and os.path.exists(remote_source_path):
                try:
                    os.remove(remote_source_path)
                except OSError:
                    pass

    video_response = FileResponse(
        path=thumb_path,
        media_type="image/jpeg",
        filename=f"{os.path.splitext(doc.name)[0] or doc.id}-thumbnail.jpg",
        headers={
            "Cache-Control": "private, max-age=300",
            "X-Thumbnail-Cache": "hit" if cache_hit else "miss",
        },
    )
    video_response = await _cache_thumbnail_file_response(doc, video_response)
    variant_source = _thumbnail_variant_source(doc)
    variant_entity_id = str(user.entity_id)
    await _revalidate_thumbnail_response(db, document=doc, user=user)
    if variant_source is not None:
        await _backfill_thumbnail_variant(variant_source, variant_entity_id, thumb_path)
    return video_response


@router.get("/{doc_id}/editable-file")
async def get_editable_document_file(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return an editable OOXML copy of a legacy Office file."""
    entity_id = str(user.entity_id)
    user_id = str(user.id)
    user_role = user.role
    authorization_user = SimpleNamespace(
        id=user_id,
        entity_id=entity_id,
        role=user_role,
    )
    await db.rollback()
    async with _document_filesystem_mutation(entity_id):
        doc = await get_visible_document(
            db,
            doc_id,
            entity_id,
            user_id=user_id,
            role=user_role,
        )
        if not doc:
            raise HTTPException(404, "Document not found")
        await _require_document_capability(
            db,
            authorization_user,
            doc,
            {Capability.EDIT},
            "You do not have edit access to this document",
        )
        source_path = _document_full_path(doc, entity_id)
        if not source_path or not os.path.isfile(source_path):
            raise HTTPException(404, "The source file is not available for editing")
        source_name = doc.name
        source_format = doc.file_type
        source_mime = doc.mime_type
        source_snapshot = await asyncio.to_thread(
            _capture_document_source_snapshot,
            source_path,
        )
        source_sha256 = await asyncio.to_thread(
            _document_source_sha256,
            source_path,
        )
        await db.rollback()

    from packages.core.services.office_editing import (
        OfficeConversionLimitError,
        OfficeConverterUnavailableError,
        convert_legacy_office_for_editing,
    )

    async def convert_and_revalidate():
        converted = None
        try:
            converted = await convert_legacy_office_for_editing(
                source_path,
                source_name,
                source_format=source_format,
                source_mime=source_mime,
            )
            async with _document_filesystem_mutation(entity_id):
                current_doc = await get_visible_document(
                    db,
                    doc_id,
                    entity_id,
                    user_id=user_id,
                    role=user_role,
                )
                if current_doc is None:
                    raise HTTPException(404, "Document not found")
                await _require_document_capability(
                    db,
                    authorization_user,
                    current_doc,
                    {Capability.EDIT},
                    "You do not have edit access to this document",
                )
                current_source_path = _document_full_path(current_doc, entity_id)
                if not await asyncio.to_thread(
                    _document_source_matches,
                    source_snapshot,
                    current_source_path,
                ):
                    raise HTTPException(
                        409,
                        {
                            "code": "document_source_changed",
                            "message": "Document changed while it was being prepared for editing",
                        },
                    )
                await db.rollback()
            return converted
        except BaseException:
            if converted is not None:
                converted.handle.close()
            await _rollback_database_best_effort(db)
            raise

    try:
        converted = await _finish_document_filesystem_mutation(
            convert_and_revalidate(),
            release_result=lambda result: result.handle.close(),
        )
    except OfficeConversionLimitError as exc:
        raise HTTPException(413, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OfficeConverterUnavailableError as exc:
        raise HTTPException(503, "Office conversion is unavailable on this server") from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, "The source file is not available for editing") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Legacy Office conversion failed for %s", doc_id, exc_info=True)
        raise HTTPException(502, "This Office file could not be converted for editing") from exc
    encoded_name = urllib.parse.quote(converted.filename)
    return StreamingResponse(
        _stream_open_file(converted.handle),
        media_type=converted.mime_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "private, no-store",
            "Content-Length": str(converted.size),
            "X-Manor-Source-SHA256": source_sha256,
        },
    )


@router.get("/{doc_id}/download")
async def download_document(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")

    return await _document_read_response(doc, user, db, download=True)


@router.get("/{doc_id}/preview/content")
async def preview_document_content(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Inline bytes for authorized viewing, separate from the download action."""
    doc = await get_visible_document(
        db, doc_id, user.entity_id, user_id=user.id, role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    response = await _document_read_response(doc, user, db)
    return _inline_view_headers(response)


def _inline_view_headers(response):
    response.headers["Content-Disposition"] = "inline"
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Content-Security-Policy"] = "sandbox"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# A player's range is answered with this much at a time, so playback starts on the
# first slice instead of after the whole recording is read.
_STREAM_RANGE_SLICE_BYTES = 8 * 1024 * 1024


@router.get("/{doc_id}/stream-url")
async def document_stream_url(
    doc_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """An address a ``<video>``/``<audio>`` element can play from while it downloads."""
    from packages.core.services.file_access_tokens import DOCUMENT_STREAM_TOKEN_SECONDS, create_document_stream_token

    doc = await get_visible_document(db, doc_id, user.entity_id, user_id=user.id, role=user.role)
    if not doc:
        raise HTTPException(404, "Document not found")
    token = create_document_stream_token(document_id=doc.id, claims=request.state.auth_claims)
    return {"url": f"{router.prefix}/{doc.id}/stream?t={urllib.parse.quote(token)}",
            "expires_in": DOCUMENT_STREAM_TOKEN_SECONDS}


@router.get("/{doc_id}/stream")
async def stream_document_content(
    doc_id: str,
    request: Request,
    t: str = Query(..., min_length=16, max_length=8192),
    db: AsyncSession = Depends(get_db),
):
    """The inline bytes of ``preview/content``, admitted from a stream address and served in ranges.

    The address stands in for the person who asked for it: their sign-in is admitted
    again and the Document authorized again on every request.
    """
    from apps.api.deps import authenticate_token_claims
    from packages.core.services.file_access_tokens import verify_document_stream_token

    claims = verify_document_stream_token(t, document_id=doc_id)
    if claims is None:
        raise HTTPException(401, "Invalid or expired stream address")
    user = await authenticate_token_claims(request, claims, db)
    doc = await get_visible_document(db, doc_id, user.entity_id, user_id=user.id, role=user.role)
    if not doc:
        raise HTTPException(404, "Document not found")
    response = await _document_read_response(doc, user, db)
    if isinstance(response, EntitySnapshotFileResponse):
        response.range_slice_bytes = _STREAM_RANGE_SLICE_BYTES
    return _inline_view_headers(response)


async def _metadata_document_file_response(
    *, name: str, file_type: str | None, mime_type: str | None, content: str | None,
) -> Response:
    """Serialize inline editor content using the same format contract for private/public reads."""
    from packages.core.services.office_editing import OfficeConversionFactory, OfficeFileFormat

    source_format = OfficeConversionFactory.resolve_format(
        name, source_format=file_type, source_mime=mime_type,
    )
    title = os.path.splitext(name)[0] or "Document"
    if source_format in {OfficeFileFormat.DOCX, OfficeFileFormat.DOC, OfficeFileFormat.WPS}:
        from packages.core.services.docgen_service import generate_docx
        from packages.core.services.document_service import _editor_html_to_docgen_text

        data = await generate_docx(title, _editor_html_to_docgen_text(content or ""))
        mime_type = DOCX_MIME
        name = f"{title}.docx"
    elif source_format in {OfficeFileFormat.PPTX, OfficeFileFormat.PPT, OfficeFileFormat.DPS}:
        data = await _generate_pptx_bytes(title, content or "")
        mime_type = PPTX_MIME
        name = f"{title}.pptx"
    elif source_format is not None:
        # A text/HTML metadata value is not a serialized workbook. Never label
        # those bytes as XLSX (or invent an empty workbook and lose content).
        raise HTTPException(415, "Original spreadsheet file is unavailable")
    elif content is not None:
        data = content.encode("utf-8")
    else:
        raise HTTPException(404, "File not found")
    return Response(
        content=data,
        media_type=mime_type or "text/plain",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(name)}"},
    )


async def _document_read_response(
    doc: Document, user: User, db: AsyncSession, *, download: bool = False,
    text_content: bool = False,
):
    # Cache I/O can suspend an authorized request while its grant is revoked.
    # Reload policy afterwards; keep physical bytes stable through the response
    # snapshot, and hold Workspace -> folder -> document locks while reading DB
    # content. Never wait for the filesystem lock with policy locks held.
    doc_id, entity_id, reader_id = str(doc.id), str(user.entity_id), str(user.id)
    credential = AuthenticatedUserCredential.from_user(user)
    had_file = bool(doc.fs_path)
    cache_kind = "content" if text_content else "download"
    cache_key = document_hot_cache_key(doc, cache_kind)
    cached_content = None
    if not _has_live_document_content(doc):
        if text_content:
            cached_content = await get_cached_document_text(doc)
        elif _download_is_hot_cacheable(doc):
            cached_content = await get_cached_document_blob(doc, cache_kind)
    await db.rollback()
    read_boundary = None
    transferred = False
    try:
        for _attempt in range(2):
            doc = await get_document_for_read(db, doc_id, entity_id)
            if doc is None:
                from packages.core.services.approval_staged_outputs import reviewable_pending_document

                # A file waiting on approval plays for whoever decides that approval.
                doc = await reviewable_pending_document(
                    db, document_id=doc_id, entity_id=entity_id, user_id=reader_id,
                )
            if doc is None:
                raise HTTPException(404, "Document not found")
            try:
                authorized = await ResourcePermissionGate.authorize_document_read(
                    db, credential=credential, document=doc, download=download,
                )
            except DocumentDownloadNotAllowed as exc:
                raise HTTPException(403, "Document download is not allowed") from exc
            if authorized is None:
                raise HTTPException(404, "Document not found")
            authorization_user = SimpleNamespace(
                id=authorized.actor.user_id,
                entity_id=authorized.actor.entity_id,
                role=authorized.actor.role,
            )
            live_content = _has_live_document_content(doc)
            if live_content or cache_key != document_hot_cache_key(doc, cache_kind):
                cached_content = None
            source_path = (
                _document_full_path(doc, entity_id)
                if cached_content is None and doc.fs_path and not live_content else None
            )
            if source_path and not os.path.isfile(source_path):
                source_path = None
            # Cache, remote and metadata-only responses require current DB
            # authorization, but must not depend on a mounted/writable disk.
            if source_path is None or read_boundary is not None:
                break
            if not had_file:
                raise HTTPException(409, "Document storage changed; retry")
            # Resolve again after acquiring the physical boundary, always in
            # filesystem -> Workspace -> folder -> document lock order.
            await db.rollback()
            boundary = entity_filesystem_read_boundary(_entity_root(entity_id))
            await boundary.__aenter__()
            read_boundary = boundary

        if text_content:
            content = cached_content
            cache_status = "redis-hit"
            if content is None:
                content = await get_document_content(
                    db,
                    doc_id,
                    entity_id,
                    allow_filesystem=source_path is not None,
                    allow_workspace_chat_upload=True,
                )
                if content is None:
                    raise HTTPException(404, "Document not found or no content")
                stored = not live_content and await cache_document_text(doc, content)
                cache_status = "miss-stored" if stored else "miss-bypass"
            result = JSONResponse(
                {"content": content}, headers={"X-Knowledge-Cache": cache_status},
            )
        else:
            result = await _authorized_document_file_response(
                doc, authorization_user, db, cached_download=cached_content,
                read_boundary=read_boundary, source_path=source_path,
            )
        await db.commit()
        transferred = isinstance(result, EntitySnapshotFileResponse)
        return result
    except DocumentMutationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        if read_boundary is not None and not transferred:
            await read_boundary.__aexit__(None, None, None)


def _has_live_document_content(doc: Document) -> bool:
    return False


async def _authorized_document_file_response(
    doc: Document, user: User, db: AsyncSession, *, cached_download, read_boundary,
    source_path: str | None,
):
    live_content = _has_live_document_content(doc)
    hot_cacheable_download = _download_is_hot_cacheable(doc) and not live_content
    if cached_download is not None:
        encoded_name = urllib.parse.quote(doc.name or "download")
        return Response(
            content=cached_download.data,
            media_type=cached_download.media_type,
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
                "Cache-Control": "private, max-age=300",
                "X-Knowledge-Cache": "redis-hit",
            },
        )

    # Only read the source selected under the physical/authorization boundary.
    if source_path is not None:
        _mark_document_file_available(doc, source="filesystem")
        cached = (
            await cache_document_blob_from_path(
                doc,
                "download",
                source_path,
                media_type=doc.mime_type or "application/octet-stream",
            )
            if hot_cacheable_download
            else False
        )
        return EntitySnapshotFileResponse(
            path=source_path,
            read_boundary=read_boundary,
            media_type=doc.mime_type or "application/octet-stream",
            filename=doc.name,
            headers={"X-Knowledge-Cache": "miss-stored" if cached else "miss-bypass"},
        )

    # Fallback to file_url (e.g. S3 / external storage)
    if doc.file_url and not live_content:
        return await _remote_document_stream_response(
            doc.file_url,
            filename=doc.name,
            media_type=doc.mime_type,
        )

    # Fallback: serve editor content from metadata/DB. Binary office editors
    # can exist as metadata-only rows when local FS is disabled; synthesize a
    # real Office file so the import pipeline can still open and recover.
    from packages.core.services.office_editing import OfficeConversionFactory

    name, file_type, mime_type = doc.name, doc.file_type, doc.mime_type
    metadata_cacheable = hot_cacheable_download and OfficeConversionFactory.resolve_format(
        name, source_format=file_type, source_mime=mime_type,
    ) is None
    content = await get_document_content(db, doc.id, user.entity_id, allow_filesystem=False)
    result = await _metadata_document_file_response(
        name=name, file_type=file_type, mime_type=mime_type, content=content,
    )
    cached = metadata_cacheable and await cache_document_blob(
        doc, "download", result.body, media_type=result.media_type,
    )
    result.headers["X-Knowledge-Cache"] = "miss-stored" if cached else "miss-bypass"
    return result


# ── Versions (sub-path of /{doc_id} — before bare /{doc_id}) ──

def _ver_resp(v) -> DocumentVersionResponse:
    return DocumentVersionResponse(
        id=v.id, document_id=v.document_id,
        version_number=v.version_number, name=v.name,
        fs_path=v.fs_path, file_size=v.file_size,
        content_sha256=v.content_sha256,
        change_summary=v.change_summary,
        created_by=v.created_by,
        created_at=v.created_at.isoformat() if v.created_at else None,
    )


@router.get("/{doc_id}/versions", response_model=list[DocumentVersionResponse])
async def list_document_versions(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    versions = await list_versions(db, doc_id, user.entity_id)
    return [_ver_resp(v) for v in versions]


@router.post("/{doc_id}/versions", response_model=DocumentVersionResponse, status_code=201)
async def create_document_version(
    doc_id: str,
    req: CreateVersionRequest = CreateVersionRequest(),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    async def persist_version() -> DocumentVersionResponse:
        locked_doc = await get_document_for_update(db, doc_id, user.entity_id)
        if locked_doc is None:
            raise HTTPException(404, "Document not found")
        doc = await get_visible_document(
            db,
            doc_id,
            user.entity_id,
            user_id=user.id,
            role=user.role,
        )
        if not doc:
            raise HTTPException(404, "Document not found")
        await _require_document_capability(
            db,
            user,
            doc,
            {Capability.EDIT},
            "Only the document owner or a user with global management or edit access can create versions",
        )
        try:
            version = await create_version(
                db, doc_id, user.entity_id,
                change_summary=req.change_summary,
                created_by=(user.display_name or user.email),
                filesystem_lock_held=settings.MANOR_FS_ENABLED,
            )
        except ValueError:
            raise HTTPException(404, "Document not found")
        await db.commit()
        return _ver_resp(version)

    if settings.MANOR_FS_ENABLED:
        await db.commit()
        async with _document_filesystem_mutation(user.entity_id):
            return await _finish_document_filesystem_mutation(persist_version())
    return await persist_version()


# ── Trash / Restore per document ──

@router.post("/{doc_id}/trash", status_code=200)
async def trash_one_document(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entity_id = str(user.entity_id)

    async def persist_trash() -> bool:
        # Load and authorize only after the filesystem lock is held.  Waiting
        # for an in-flight writer must not retain a database transaction or use
        # permissions/path state captured before the wait.
        try:
            locked_doc = await get_document_for_update(
                db,
                doc_id,
                entity_id,
            )
        except DocumentMutationConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        if locked_doc is None:
            return False
        visible_doc = await get_visible_document(
            db,
            doc_id,
            entity_id,
            user_id=user.id,
            role=user.role,
        )
        if not visible_doc:
            raise HTTPException(404, "Document not found")
        await _require_document_delete(
            db,
            user,
            locked_doc,
            "Only the document owner or a user with global management or delete access can trash this document",
        )
        doc = locked_doc

        original_fs_path = str(doc.fs_path) if doc.fs_path else None
        trashed_fs_path = (
            os.path.join(
                ".trash",
                "documents",
                doc.id,
                os.path.basename(original_fs_path),
            )
            if original_fs_path
            else None
        )
        cancels_ai_draft = (
            doc.vector_status == VectorStatus.GENERATING
            and _is_unrecoverable_ai_draft(doc)
        )
        if cancels_ai_draft:
            doc.metadata_ = merge_document_metadata(
                doc.metadata_,
                extra={"restore_blocked_reason": AI_DRAFT_CANCELLED_BY_TRASH},
            )
        try:
            ok = await trash_document(
                db,
                doc_id,
                entity_id,
                trashed_by=(user.display_name or user.email),
            )
            if not ok:
                return False

            # Clear embedding to free vector index space.
            from sqlalchemy import update as sa_update
            from packages.core.models.document import Document as DocModel
            from packages.core.models.permission import (
                ResourceGrant,
                ResourceGrantPending,
                Share,
            )

            revoked_at = datetime.now(timezone.utc)
            await db.execute(
                sa_update(Share)
                .where(
                    Share.entity_id == entity_id,
                    Share.resource_type == "document",
                    Share.resource_id == doc_id,
                    Share.status == "active",
                )
                .values(status="revoked", revoked_at=revoked_at, revoked_by=user.id)
            )
            await db.execute(
                sa_update(ResourceGrant)
                .where(
                    ResourceGrant.entity_id == entity_id,
                    ResourceGrant.resource_type == "document",
                    ResourceGrant.resource_id == doc_id,
                    ResourceGrant.status == "active",
                )
                .values(status="revoked", revoked_at=revoked_at, revoked_by=user.id)
            )
            await db.execute(
                sa_update(ResourceGrantPending)
                .where(
                    ResourceGrantPending.entity_id == entity_id,
                    ResourceGrantPending.resource_id == doc_id,
                    ResourceGrantPending.status == "pending",
                )
                .values(
                    status="denied",
                    decided_by=user.id,
                    decided_at=revoked_at,
                    decision_note="Document moved to Trash",
                )
            )

            await db.execute(
                sa_update(DocModel)
                .where(DocModel.id == doc_id)
                .values(
                    vector_status=(
                        VectorStatus.FAILED
                        if cancels_ai_draft
                        else VectorStatus.PENDING
                    )
                )
            )
            try:
                # A savepoint keeps rolling-schema compatibility from aborting
                # the outer trash transaction when pgvector is unavailable.
                async with db.begin_nested():
                    await db.execute(
                        text("UPDATE documents SET embedding = NULL WHERE id = :id"),
                        {"id": doc_id},
                    )
            except Exception:
                pass  # pgvector column may not exist
            await db.commit()
        except BaseException:
            try:
                await _restore_trashed_document_file_after_failure(
                    entity_id,
                    original_fs_path=original_fs_path,
                    trashed_fs_path=trashed_fs_path,
                )
            except Exception:
                logger.exception(
                    "Could not restore document file after trash transaction failure",
                )
            await _rollback_database_best_effort(db)
            raise

        await _invalidate_committed_document_cache(entity_id)
        return True

    if settings.MANOR_FS_ENABLED:
        # Authentication dependencies share this session and may have updated
        # membership/impersonation state. Commit that work and release the
        # connection before a potentially five-second filesystem-lock wait.
        await db.commit()
        async with _document_filesystem_mutation(entity_id):
            ok = await _finish_document_filesystem_mutation(persist_trash())
    else:
        ok = await _finish_document_filesystem_mutation(persist_trash())
    if not ok:
        raise HTTPException(404, "Document not found")
    return {"trashed": True}


class DocumentReviewRequest(BaseModel):
    status: str
    reason: str = ""
    supersedes: list[str] = Field(default_factory=list)


@router.post("/{doc_id}/review", response_model=DocumentResponse)
async def review_one_document(
    doc_id: str,
    body: DocumentReviewRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Record a person's verdict on one document: accepted, or rejected with their reason."""
    from packages.core.services.document_review import DocumentReviewRefused, record_document_review

    entity_id = str(user.entity_id)
    if not await get_visible_document(db, doc_id, entity_id, user_id=user.id, role=user.role):
        raise HTTPException(404, "Document not found")
    try:
        # A verdict given through the documents route, outside a chat turn.
        await record_document_review(
            db, entity_id=entity_id, document_ids=[doc_id], status=body.status, reason=body.reason,
            supersedes=body.supersedes, actor_id=user.id, source_kind="api", check_access=True,
        )
    except DocumentReviewRefused as refused:
        raise HTTPException(400, str(refused)) from refused
    await db.commit()
    doc = await get_visible_document(db, doc_id, entity_id, user_id=user.id, role=user.role)
    if not doc:
        raise HTTPException(404, "Document not found")
    return await _doc_resp_for_user(db, doc, user)


@router.post("/{doc_id}/restore", status_code=200)
async def restore_one_document(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entity_id = str(user.entity_id)

    async def persist_restore() -> bool:
        # Load and authorize after acquiring the entity lock so both lifecycle
        # state and permissions reflect changes committed while this waited.
        try:
            doc = await get_document_for_update(
                db,
                doc_id,
                entity_id,
                include_trashed=True,
            )
        except DocumentMutationConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        if doc is None:
            raise HTTPException(404, "Document not found or not trashed")
        await _require_document_delete(
            db,
            user,
            doc,
            "Only the document owner or a user with global management or delete access can restore this document",
        )

        trashed_fs_path = str(doc.fs_path) if doc.fs_path else None
        committed = False
        try:
            if _is_unrecoverable_ai_draft(doc):
                doc.vector_status = VectorStatus.FAILED
                doc.metadata_ = merge_document_metadata(
                    doc.metadata_,
                    extra={"restore_blocked_reason": AI_DRAFT_CANCELLED_BY_TRASH},
                )
                await db.commit()
                await _invalidate_committed_document_cache(entity_id)
                raise DocumentRestoreConflict(
                    "This AI Draft was trashed before generation finished and has no content to restore"
                )
            ok = await restore_document(db, doc_id, entity_id)
            if not ok:
                return False
            source_url = _url_document_source_to_fetch(doc, entity_id)
            doc.vector_status = VectorStatus.PENDING
            await db.commit()
            committed = True
            if source_url:
                await _dispatch_url_fetch_and_invalidate_cache(
                    db,
                    doc,
                    entity_id,
                    source_url,
                )
            else:
                await _dispatch_document_embeddings_and_invalidate_cache(
                    doc.id,
                    entity_id,
                )
        except DocumentRestoreConflict:
            await _rollback_database_best_effort(db)
            raise
        except BaseException:
            if not committed:
                restored_fs_path = doc.__dict__.get("fs_path")
                try:
                    await _retrash_restored_document_file_after_failure(
                        entity_id,
                        restored_fs_path=(str(restored_fs_path) if restored_fs_path else None),
                        trashed_fs_path=trashed_fs_path,
                    )
                except Exception:
                    logger.exception(
                        "Could not retrash document file after restore transaction failure",
                    )
            await _rollback_database_best_effort(db)
            raise
        return True

    try:
        if settings.MANOR_FS_ENABLED:
            await db.commit()
            async with _document_filesystem_mutation(entity_id):
                ok = await _finish_document_filesystem_mutation(persist_restore())
        else:
            ok = await _finish_document_filesystem_mutation(persist_restore())
    except DocumentRestoreConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(404, "Document not found or not trashed")
    return {"restored": True}


# ── Folders (MUST be before /{doc_id} wildcard) ──

class FolderResponse(BaseModel):
    id: str
    entity_id: str
    name: str
    # Readable label when ``name`` is an identifier the UI should not show
    # (a Workspace Task/Workflow execution archive); ``name`` stays the
    # canonical folder name used for paths, rename and search.
    display_name: str | None = None
    parent_id: str | None = None
    document_count: int | None = 0
    created_at: str | None = None
    # ── Permission-v1 (RFC §13.3) ──────────────────────────────────────
    visibility: str | None = None
    classification: str | None = None
    owner_id: str | None = None
    client_visible: bool | None = None
    current_user_capabilities: list[str] = Field(default_factory=list)
    # True for a Workspace artifact root and every folder holding one. The
    # delete endpoint refuses these, so clients must not offer deletion.
    delete_blocked_by_workspace: bool = False
    # The member a folder belongs to, when that is not the viewer (an account
    # Owner is shown every member's folders).
    owner_name: str | None = None
    # Set while browsing a home several owners have (``_home_owner``).
    home_owner: dict[str, str] | None = None


class DocumentBrowseResponse(DocumentListResponse):
    folders: list[FolderResponse] = Field(default_factory=list)
    documents: list[DocumentResponse] = Field(default_factory=list)
    total_folders: int = 0
    total_documents: int = 0
    direct_total_files: int = 0
    direct_total_size: int = 0
    max_upload_mb: int


class DocumentBrowsePageResponse(BaseModel):
    items: list[DocumentResponse]
    folders: list[FolderResponse]
    next_cursor: str | None = None
    storage_used_mb: float | None = None
    storage_limit_mb: float | None = None
    max_upload_mb: int


def _folder_resp(
    f,
    document_count: int | None = 0,
    *,
    current_user_capabilities: set[str] | None = None,
) -> FolderResponse:
    return FolderResponse(
        id=f.id, entity_id=f.entity_id, name=f.name,
        parent_id=f.parent_id, document_count=document_count,
        created_at=f.created_at.isoformat() if f.created_at else None,
        visibility=getattr(f, "visibility", None),
        classification=getattr(f, "classification", None),
        owner_id=getattr(f, "owner_id", None),
        client_visible=getattr(f, "client_visible", None),
        current_user_capabilities=_ordered_capabilities(current_user_capabilities or set()),
    )


async def _workspace_delete_blocked_folder_ids(
    db: AsyncSession,
    entity_id: str,
    *,
    access_context: DocumentAccessContext | None = None,
) -> set[str]:
    """Folders ``delete_folder`` refuses: Workspace roots and their ancestors.

    Mirrors the guard in ``delete_folder``, which checks every Workspace row
    (soft-deleted ones included) against the folder's whole subtree. An
    access context holding every folder of the entity already has both.
    """
    from packages.core.models.document import DocumentFolder
    from packages.core.models.workspace import Workspace

    every_folder = access_context.every_folder_by_id if access_context is not None else None
    if every_folder is not None and access_context.entity_id == entity_id:
        root_ids = set(access_context.every_folder_workspace_roots)
        parent_by_id = {folder_id: folder.parent_id for folder_id, folder in every_folder.items()}
    else:
        root_ids = set((await db.execute(
            select(Workspace.artifact_folder_id).where(
                Workspace.entity_id == entity_id,
                Workspace.artifact_folder_id.isnot(None),
            )
        )).scalars().all())
        if not root_ids:
            return set()
        parent_by_id = dict((await db.execute(
            select(DocumentFolder.id, DocumentFolder.parent_id).where(
                DocumentFolder.entity_id == entity_id,
            )
        )).all())
    blocked: set[str] = set()
    for root_id in root_ids:
        folder_id: str | None = root_id
        while folder_id and folder_id not in blocked:
            blocked.add(folder_id)
            folder_id = parent_by_id.get(folder_id)
    return blocked


async def _with_folder_display_names(
    db: AsyncSession,
    entity_id: str,
    responses: list[FolderResponse],
    *,
    access_context: DocumentAccessContext | None = None,
) -> list[FolderResponse]:
    """Label Workspace execution archive folders (``tasks/<id>``) readably
    and flag folders that cannot be deleted from Knowledge."""
    from packages.core.services.workspace_artifacts import workspace_archive_folder_labels

    if not responses:
        return responses
    labels = await workspace_archive_folder_labels(
        db,
        entity_id=entity_id,
        folders=[(item.id, item.name, item.parent_id) for item in responses],
    )
    blocked = await _workspace_delete_blocked_folder_ids(db, entity_id, access_context=access_context)
    for item in responses:
        if item.id in labels:
            item.display_name = labels[item.id]
        item.delete_blocked_by_workspace = item.id in blocked
    return responses


async def _folder_resp_for_user(
    db: AsyncSession,
    f,
    user: User,
    *,
    document_count: int | None = 0,
    access_ctx: DocumentAccessContext | None = None,
) -> FolderResponse:
    capabilities: set[str]
    can_manage = bool(getattr(f, "owner_id", None) == user.id)
    if not can_manage:
        can_manage = (
            access_ctx.is_admin
            if access_ctx is not None
            else await effective_user_has_permission(
                db, user, Permission.DOCS_MANAGE_ALL
            )
        )
    if not can_manage:
        can_manage = (
            access_ctx.owns_workspace_folder(f)
            if access_ctx is not None
            else await user_owns_workspace_folder(db, folder=f, user_id=user.id)
        )
    if can_manage:
        capabilities = set(_FOLDER_OWNER_CAPABILITIES)
    else:
        if access_ctx is not None:
            capabilities = access_ctx.folder_capabilities(getattr(f, "id", None))
            capabilities.update(access_ctx.workspace_folder_capabilities(f))
        else:
            capabilities = await folder_grant_capabilities_for_user(
                db,
                entity_id=user.entity_id,
                folder_id=getattr(f, "id", None),
                user_id=user.id,
            )
            capabilities.update(await workspace_folder_capabilities_for_user(
                db, folder=f, user_id=user.id,
            ))
        capabilities.add(Capability.VIEW)
    return _folder_resp(
        f,
        document_count=document_count,
        current_user_capabilities=capabilities,
    )


class CreateFolderRequest(BaseModel):
    name: str
    parent_id: str | None = None


class RenameFolderRequest(BaseModel):
    name: str


class MoveFolderRequest(BaseModel):
    parent_id: str | None = None


async def _load_document_folders(db: AsyncSession, entity_id: str):
    from sqlalchemy import select
    from packages.core.models.document import DocumentFolder

    result = await db.execute(
        select(DocumentFolder)
        .where(DocumentFolder.entity_id == entity_id)
        .execution_options(populate_existing=True)
    )
    folders = list(result.scalars().all())
    return folders, {f.id: f for f in folders}


def _folder_counts_from_direct_counts(
    folders: list,
    direct_counts: dict[str, int],
) -> dict[str, int]:
    """Roll authorized direct counts up through the supplied Folder topology."""
    direct_counts = {str(folder_id): count for folder_id, count in direct_counts.items()}
    child_ids_by_parent: dict[str | None, list[str]] = {}
    for folder in folders:
        child_ids_by_parent.setdefault(folder.parent_id, []).append(str(folder.id))
    count_cache: dict[str, int] = {}

    def recursive_document_count(folder_id: str, seen: set[str] | None = None) -> int:
        if folder_id in count_cache:
            return count_cache[folder_id]
        seen = set() if seen is None else seen
        if folder_id in seen:
            return direct_counts.get(folder_id, 0)
        seen.add(folder_id)
        total = direct_counts.get(folder_id, 0)
        for child_id in child_ids_by_parent.get(folder_id, []):
            total += recursive_document_count(child_id, seen.copy())
        count_cache[folder_id] = total
        return total

    return {str(folder.id): recursive_document_count(str(folder.id)) for folder in folders}


def _folder_counts_from_documents(folders: list, documents: list[Document]) -> dict[str, int]:
    """Project folder counts from one already-authorized Document snapshot."""
    direct_counts: dict[str, int] = {}
    for document in documents:
        if document.folder_id:
            direct_counts[str(document.folder_id)] = direct_counts.get(str(document.folder_id), 0) + 1
    return _folder_counts_from_direct_counts(folders, direct_counts)


async def _authorized_folder_listing_snapshot(
    db: AsyncSession,
    user: User,
    *,
    credential: AuthenticatedUserCredential,
    folders: list[DocumentFolder],
) -> tuple[list[DocumentFolder], dict[str, int], DocumentAccessContext]:
    """Finalize counts first, then Folder rows through the last permission Gate."""
    from packages.core.services.knowledge_visibility import is_user_visible_folder_path

    folder_ids = {str(folder.id) for folder in folders}

    async def authorize_document_batch(documents: list[Document]) -> list[Document]:
        authorized = await ResourcePermissionGate.authorize_document_batch_read(
            db,
            credential=credential,
            documents=documents,
        )
        if authorized is None:
            raise HTTPException(404, "Document not found")
        return list(authorized.documents)

    direct_counts = await visible_document_counts_by_folder(
        db,
        user.entity_id,
        folder_ids=folder_ids,
        user_id=user.id,
        role=user.role,
        authorize_batch=authorize_document_batch,
    )
    current_folders, current_folder_by_id = await _load_document_folders(
        db, user.entity_id,
    )
    authorized_folders = await ResourcePermissionGate.authorize_folder_batch_read(
        db,
        credential=credential,
        folders=current_folders,
    )
    if authorized_folders is None:
        raise HTTPException(404, "Folder not found")
    visible_folders = [
        folder
        for folder in authorized_folders.folders
        if is_user_visible_folder_path(_folder_rel_path(folder, current_folder_by_id))
    ]
    return (
        visible_folders,
        _folder_counts_from_direct_counts(visible_folders, direct_counts),
        authorized_folders.access_context,
    )


def _folder_rel_path(folder, folder_by_id: dict[str, object], known: dict[str, str] | None = None) -> str:
    """The folder's path of names from the top. ``known`` keeps the paths of
    folders without a cycle above them, for a caller walking many folders."""
    parts: list[str] = []
    current = folder
    seen: set[str] = set()
    walked: list = []
    prefix: list[str] = []
    while current and current.id not in seen:
        if known is not None and current.id in known:
            prefix = [known[current.id]]
            break
        seen.add(current.id)
        walked.append(current)
        parts.append(current.name)
        current = folder_by_id.get(current.parent_id) if current.parent_id else None
    else:
        if current is not None:
            # A cycle: its paths depend on where the walk started.
            known = None
    if known is not None:
        # Each folder walked has the path up to it: the names above it and its own.
        for index, walked_folder in enumerate(walked):
            known[walked_folder.id] = "/".join(prefix + parts[index:][::-1])
    return "/".join(prefix + parts[::-1])


def _folder_subtree_ids(folders: list, root_id: str) -> set[str]:
    child_ids_by_parent: dict[str | None, list[str]] = {}
    for folder in folders:
        child_ids_by_parent.setdefault(folder.parent_id, []).append(folder.id)

    subtree_ids: set[str] = set()
    stack = [root_id]
    while stack:
        current_id = stack.pop()
        if current_id in subtree_ids:
            continue
        subtree_ids.add(current_id)
        stack.extend(child_ids_by_parent.get(current_id, []))
    return subtree_ids


async def _user_can_read_folder_path(
    db: AsyncSession,
    folder,
    folder_by_id: dict[str, object],
    user: User,
) -> bool:
    current = folder
    seen: set[str] = set()
    while current and current.id not in seen:
        seen.add(current.id)
        if not await user_can_read_folder(
            db,
            current,
            entity_id=user.entity_id,
            user_id=user.id,
            role=user.role,
        ):
            return False
        current = folder_by_id.get(current.parent_id) if current.parent_id else None
    return True


def _browse_document_position(document: Document, sort_by: str) -> tuple[object, str]:
    if sort_by == "name":
        return (str(document.name or ""), str(document.id))
    if sort_by == "size":
        return (int(document.file_size or 0), str(document.id))
    return (document.created_at, str(document.id))


def _encode_browse_cursor(position: tuple[object, str], sort_by: str) -> str:
    value, document_id = position
    encoded_value = value.isoformat() if isinstance(value, datetime) else value
    payload = json.dumps({"sort": sort_by, "value": encoded_value, "id": document_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_browse_cursor(cursor: str | None, sort_by: str) -> tuple[object, str] | None:
    if not cursor:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(payload, dict) or payload.get("sort") != sort_by:
            raise ValueError("Cursor sort mismatch")
        value = payload.get("value")
        document_id = payload.get("id")
        if not isinstance(document_id, str) or not document_id or len(document_id) > 64:
            raise ValueError("Invalid cursor document")
        if sort_by == "date":
            if not isinstance(value, str):
                raise ValueError("Invalid cursor date")
            value = datetime.fromisoformat(value)
        elif sort_by == "size":
            if type(value) is not int or value < 0:
                raise ValueError("Invalid cursor size")
        elif not isinstance(value, str) or len(value) > 512:
            raise ValueError("Invalid cursor name")
        return (value, document_id)
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(422, "Invalid browse cursor") from exc


_BROWSE_FILE_TYPE_FILTERS = frozenset({
    "all", "pdf", "docx", "xlsx", "txt", "csv", "md", "json", "html",
    "png", "jpg", "mp4", "mp3", "py", "js", "sql", "yaml",
})


async def _visible_document_folders_for_user(
    db: AsyncSession,
    user: User,
    *,
    credential: AuthenticatedUserCredential | None = None,
) -> tuple[list, dict[str, object], DocumentAccessContext]:
    from packages.core.services.knowledge_visibility import is_user_visible_folder_path

    credential = credential or AuthenticatedUserCredential.from_user(user)
    authorized = await ResourcePermissionGate.authorize_folder_batch_read(
        db,
        credential=credential,
        every_folder=True,
    )
    if authorized is None:
        raise HTTPException(404, "Folder not found")
    folder_by_id = authorized.access_context.every_folder_by_id
    paths: dict[str, str] = {}
    visible_folders = [
        f for f in authorized.folders
        if is_user_visible_folder_path(_folder_rel_path(f, folder_by_id, paths))
    ]
    return (
        visible_folders,
        {f.id: f for f in visible_folders},
        authorized.access_context,
    )


# ── One home, several owners ────────────────────────────────────────
#
# ``knowledge_file_homes`` gives each person their own "Chat sessions" and
# "Unfiled", and the account has an "Unfiled" of its own. An account Owner is
# shown every member's folders, so the top of Knowledge listed "Chat sessions"
# twice and "Unfiled" three times with nothing saying whose each was (staging
# 12-01). A home is one place: it is listed once, and inside it everything
# says whose it is. That is who it belongs to, not who may see it: visibility
# stays what each folder and file says.


def _is_home(folder) -> bool:
    from packages.core.services.knowledge_file_homes import HOME_ROOTS

    return folder is not None and not folder.parent_id and folder.name in HOME_ROOTS


def _home_first(folder, user: User) -> tuple:
    """Sort key: the viewer's own home, then the account's, then the others'."""

    return (folder.owner_id != user.id, folder.owner_id is not None, str(folder.id))


async def _same_home_ids(db: AsyncSession, entity_id: str, folder_id: str) -> list[str] | None:
    """Every owner's folder of the home ``folder_id`` is, when it is a home with more than one; else None.

    Not yet narrowed to what the viewer may see: the caller reads documents
    through the permission gate and keeps the folders the viewer is shown.
    """

    folder = await db.get(DocumentFolder, folder_id)
    if folder is None or folder.entity_id != entity_id or not _is_home(folder):
        return None
    same = list((await db.execute(
        select(DocumentFolder.id).where(
            DocumentFolder.entity_id == entity_id, DocumentFolder.parent_id.is_(None),
            DocumentFolder.name == folder.name,
        )
    )).scalars().all())
    return same if len(same) > 1 else None


async def _member_names(db: AsyncSession, entity_id: str, user_ids: set[str]) -> dict[str, str]:
    if not user_ids:
        return {}
    rows = (await db.execute(
        select(User.id, User.display_name, User.first_name, User.last_name)
        .where(User.entity_id == entity_id, User.id.in_(user_ids))
    )).all()
    # The name a person is shown by elsewhere (comments, Workspace members): never the email address.
    return {
        row[0]: str(row[1] or " ".join(part.strip() for part in (row[2] or "", row[3] or "") if part.strip()))
        for row in rows
    }


def _home_owner(home, user: User, names: dict[str, str]) -> dict[str, str]:
    """Whose home ``home`` is, for the viewer: theirs, the account's, or a member's."""

    if home.owner_id == user.id:
        return {"kind": "you"}
    if home.owner_id is None:
        return {"kind": "account"}
    return {"kind": "member", "id": str(home.owner_id), "name": names.get(home.owner_id, "")}


_GENERATED_MEDIA_SOURCES = frozenset(
    {"ai_generated", "sandbox", "bash", "agent", "elevenlabs", "mcp"}
)
_GENERATED_MEDIA_FILE_TYPES = frozenset(
    {"png", "jpg", "jpeg", "webp", "gif", "mp4", "mov", "webm", "mp3", "wav", "m4a"}
)


def _document_matches_browse_filters(
    document: Document,
    *,
    search_query: str | None,
    workspace_id: str | None,
    include_generated_assets: bool,
    access_context: DocumentAccessContext,
) -> bool:
    """Reapply mutable SQL scope fields to a Gate-refreshed Document."""
    from packages.core.services.knowledge_visibility import is_user_visible_path

    fs_path = str(document.fs_path or "")
    # ``list_visible_documents`` admits this hidden runtime path only when the
    # Document is explicitly projected into the selected Workspace. Preserve
    # that narrow projection after the Gate refresh; all other hidden paths
    # remain unavailable from Knowledge browse.
    projected_workspace_chat_upload = (
        bool(workspace_id)
        and document.source == "chat_upload"
        and fs_path.startswith("uploads/chat/")
        and workspace_id in access_context.document_group_workspace_ids(document)
    )
    if (
        fs_path
        and not is_user_visible_path(fs_path)
        and not projected_workspace_chat_upload
    ):
        return False
    if not include_generated_assets and document.source in _GENERATED_MEDIA_SOURCES:
        mime_type = str(document.mime_type or "").lower()
        if (
            mime_type.startswith(("image/", "video/", "audio/"))
            or document.file_type in _GENERATED_MEDIA_FILE_TYPES
        ):
            return False
    if search_query:
        metadata_text = json.dumps(
            document.metadata_ if isinstance(document.metadata_, dict) else {},
            ensure_ascii=False,
            default=str,
        )
        searchable_values = (
            document.name,
            document.fs_path,
            document.file_type,
            document.mime_type,
            document.source,
            metadata_text,
        )
        if not any(search_query in str(value or "").lower() for value in searchable_values):
            return False
    if (
        workspace_id
        and workspace_id not in access_context.document_workspace_ids(document)
    ):
        return False
    return True


@router.get("/browse-page", response_model=DocumentBrowsePageResponse)
async def browse_documents_page(
    search: str | None = Query(None),
    folder_id: str | None = Query(None),
    workspace_id: str | None = Query(None),
    scope: str | None = Query(None),
    include_generated_assets: bool = Query(True),
    favorite_only: bool = Query(False),
    file_type_filter: str | None = Query(None, max_length=10),
    sort_by: str = Query("date", pattern="^(date|name|size)$"),
    limit: int = Query(50, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    request: Request = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Fetch one authorized Knowledge page without scanning for exact totals.

    The cursor records the last *raw* row scanned, including inaccessible
    rows. Keyset ordering stays stable when another user adds a newer file.
    """
    from packages.core.services.plan_gate import check as _plan_check

    credential = AuthenticatedUserCredential.from_user(user)
    if file_type_filter and file_type_filter not in _BROWSE_FILE_TYPE_FILTERS:
        raise HTTPException(422, "Invalid file type filter")
    search_query = (search or "").strip() or None
    browse_folder_id = None if folder_id in (None, "", "root") else folder_id
    global_document_scope = scope == "all" or bool(workspace_id) or bool(search_query)
    query_folder_id = None if global_document_scope else browse_folder_id or "root"
    # A home several owners have ("Unfiled": the viewer's, the account's, a
    # member's) is browsed as one place.
    home_ids = (
        await _same_home_ids(db, user.entity_id, browse_folder_id)
        if browse_folder_id and not global_document_scope else None
    )
    # Reading across folders skips those the viewer cannot see while filling the
    # page. A single folder (or a Workspace) has nothing to skip: the final check
    # below, made after the scan, decides whether it may be shown at all.
    visible_folder_by_id: dict[str, object] | None = None
    if global_document_scope and workspace_id is None:
        _, visible_folder_by_id, _ = await _visible_document_folders_for_user(
            db, user, credential=credential,
        )
        if browse_folder_id and browse_folder_id not in visible_folder_by_id:
            raise HTTPException(404, "Folder not found")

    page_documents: list[Document] = []
    position = _decode_browse_cursor(cursor, sort_by)
    has_more = False
    batch_size = 100
    while True:
        raw_candidates, _ = await list_documents(
            db,
            user.entity_id,
            name_search=search_query,
            folder_id=None if home_ids else query_folder_id,
            folder_ids=home_ids,
            workspace_id=workspace_id,
            include_generated_assets=include_generated_assets,
            limit=batch_size,
            after_key=position,
            count_total=False,
            sort_by=sort_by,
            favorite_user_id=user.id if favorite_only else None,
            file_type_filter=file_type_filter,
        )
        if not raw_candidates:
            break
        raw_positions = {
            str(candidate.id): _browse_document_position(candidate, sort_by)
            for candidate in raw_candidates
        }
        candidates = await _filter_readable_local_documents(db, raw_candidates, stat_files=False)
        authorized = await ResourcePermissionGate.authorize_document_batch_read(
            db,
            credential=credential,
            documents=candidates,
            workspace_id=workspace_id,
        )
        if authorized is None:
            raise HTTPException(404, "Document not found")
        authorized_by_id = {str(doc.id): doc for doc in authorized.documents}
        for candidate in raw_candidates:
            document = authorized_by_id.get(str(candidate.id))
            if document is not None and _document_matches_browse_filters(
                document,
                search_query=search_query.lower() if search_query else None,
                workspace_id=workspace_id,
                include_generated_assets=include_generated_assets,
                access_context=authorized.access_context,
            ) and (
                visible_folder_by_id is None
                or document.folder_id is None
                or str(document.folder_id) in visible_folder_by_id
            ):
                if len(page_documents) == limit:
                    has_more = True
                    break
                page_documents.append(document)
            position = raw_positions[str(candidate.id)]
        if has_more or len(raw_candidates) < batch_size:
            break

    # Recheck the page after the scan: a grant, membership, or document can
    # change while earlier batches are being read.
    final_docs = await ResourcePermissionGate.authorize_document_batch_read(
        db,
        credential=credential,
        documents=page_documents,
        workspace_id=workspace_id,
    )
    if final_docs is None:
        raise HTTPException(404, "Document not found")
    final_folders, final_folder_by_id, final_folder_context = (
        await _visible_document_folders_for_user(db, user, credential=credential)
    )
    if browse_folder_id and browse_folder_id not in final_folder_by_id:
        raise HTTPException(404, "Folder not found")
    # The folders whose contents are this level: the one asked for, or every
    # owner's folder of the same home that the viewer is shown.
    shown_ids = [folder_id for folder_id in home_ids or [] if folder_id in final_folder_by_id] or (
        [browse_folder_id] if browse_folder_id else []
    )

    def at_this_level(folder_id) -> bool:
        return str(folder_id) in shown_ids if folder_id else not browse_folder_id

    # The final Gate admitted every listed Document; signing adds no query.
    media_signer = signer_for_request(request, user)
    artifact_folder_names = await _artifact_folder_names(db, user.entity_id, final_docs.documents)
    final_items = [
        await _doc_resp_for_user(
            db, document, user, final_docs.access_context,
            media_signer=media_signer, artifact_folder_names=artifact_folder_names,
        )
        for document in final_docs.documents
        if _document_matches_browse_filters(
            document,
            search_query=search_query.lower() if search_query else None,
            workspace_id=workspace_id,
            include_generated_assets=include_generated_assets,
            access_context=final_docs.access_context,
        )
        and (
            workspace_id is not None
            or document.folder_id is None
            or str(document.folder_id) in final_folder_by_id
        )
        and (global_document_scope or at_this_level(document.folder_id))
    ]
    if cursor or workspace_id or (scope == "all" and not search_query):
        direct_folders = []
    elif search_query:
        direct_folders = [
            folder for folder in final_folders
            if search_query.lower() in (folder.name or "").lower()
        ]
    else:
        direct_folders = [folder for folder in final_folders if at_this_level(folder.parent_id)]
        if not browse_folder_id:
            # At the top a home is listed once: the viewer's own, else the account's.
            first_of = {}
            for folder in sorted((f for f in direct_folders if _is_home(f)), key=lambda f: _home_first(f, user)):
                first_of.setdefault(folder.name, folder.id)
            direct_folders = [f for f in direct_folders if not _is_home(f) or first_of[f.name] == f.id]
    direct_folders.sort(key=lambda folder: (folder.name or "").lower())
    several_owners = len(shown_ids) > 1
    names = await _member_names(db, user.entity_id, {
        folder.owner_id
        for folder in [*direct_folders, *(final_folder_by_id[folder_id] for folder_id in shown_ids)]
        if folder.owner_id and folder.owner_id != user.id
    })
    whose = {
        folder_id: _home_owner(final_folder_by_id[folder_id], user, names) for folder_id in shown_ids
    } if several_owners else {}
    for item in final_items:
        item.home_owner = whose.get(str(item.folder_id)) if item.folder_id else None
    folder_items = []
    for folder in direct_folders:
        shown = await _folder_resp_for_user(
            db, folder, user,
            document_count=None,
            access_ctx=final_folder_context,
        )
        # A home is a place, not somebody's folder: only a folder a member made says whose it is.
        shown.owner_name = (
            names.get(folder.owner_id)
            if folder.owner_id and folder.owner_id != user.id and not _is_home(folder) else None
        )
        shown.home_owner = whose.get(str(folder.parent_id)) if folder.parent_id else None
        folder_items.append(shown)
    gate = await _plan_check(db, user.entity_id, "storage_mb") if not cursor else None
    return DocumentBrowsePageResponse(
        items=final_items,
        folders=await _with_folder_display_names(
            db, user.entity_id, folder_items, access_context=final_folder_context,
        ),
        next_cursor=_encode_browse_cursor(position, sort_by) if has_more and position else None,
        storage_used_mb=gate.current if gate else None,
        storage_limit_mb=gate.limit if gate else None,
        max_upload_mb=settings.MANOR_MAX_UPLOAD_MB,
    )


@router.get("/browse", response_model=DocumentBrowseResponse)
async def browse_documents(
    search: str | None = Query(None),
    folder_id: str | None = Query(None),
    workspace_id: str | None = Query(None),
    scope: str | None = Query(None),
    include_generated_assets: bool = Query(True),
    request: Request = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from packages.core.services.plan_gate import check as _plan_check

    credential = AuthenticatedUserCredential.from_user(user)
    search_text = (search or "").strip()
    search_query = search_text or None
    global_document_scope = scope == "all" or bool(workspace_id)
    browse_folder_id = None if folder_id in (None, "", "root") else folder_id

    visible_folders, visible_folder_by_id, _access_ctx = await _visible_document_folders_for_user(
        db,
        user,
        credential=credential,
    )
    if browse_folder_id and browse_folder_id not in visible_folder_by_id:
        raise HTTPException(404, "Folder not found")

    if global_document_scope and not search_query:
        document_folder_id = None
    elif search_query:
        document_folder_id = None
    else:
        document_folder_id = browse_folder_id or "root"

    docs, _total = await list_visible_documents(
        db,
        user.entity_id,
        name_search=search_query,
        folder_id=document_folder_id,
        workspace_id=workspace_id,
        user_id=user.id,
        role=user.role,
        include_generated_assets=include_generated_assets,
        limit=None,
        offset=0,
    )
    if not workspace_id and (search_query or scope == "all"):
        docs = [
            document for document in docs
            if not document.folder_id or document.folder_id in visible_folder_by_id
        ]

    gate = await _plan_check(db, user.entity_id, "storage_mb")

    preflight_folders = await ResourcePermissionGate.authorize_folder_batch_read(
        db,
        credential=credential,
        folders=visible_folders,
    )
    if preflight_folders is None:
        raise HTTPException(404, "Folder not found")
    preflight_visible_folders = list(preflight_folders.folders)
    if browse_folder_id and browse_folder_id not in preflight_folders.folder_ids:
        raise HTTPException(404, "Folder not found")
    include_root_documents_in_storage = False
    if workspace_id:
        storage_folder_ids = None
    elif browse_folder_id and not search_query and scope != "all":
        storage_folder_ids = _folder_subtree_ids(
            preflight_visible_folders, browse_folder_id,
        )
    else:
        storage_folder_ids = set(preflight_folders.folder_ids)
        include_root_documents_in_storage = True
    storage_documents, _storage_total = await list_visible_documents(
        db,
        preflight_folders.actor.entity_id,
        name_search=search_query,
        folder_ids=storage_folder_ids,
        workspace_id=workspace_id,
        user_id=preflight_folders.actor.user_id,
        role=preflight_folders.actor.role,
        include_generated_assets=include_generated_assets,
        limit=None,
        offset=0,
    )
    if include_root_documents_in_storage and storage_folder_ids is not None:
        root_documents, _root_total = await list_visible_documents(
            db,
            preflight_folders.actor.entity_id,
            name_search=search_query,
            folder_id="root",
            workspace_id=workspace_id,
            user_id=preflight_folders.actor.user_id,
            role=preflight_folders.actor.role,
            include_generated_assets=include_generated_assets,
            limit=None,
            offset=0,
        )
        storage_documents.extend(root_documents)
    candidate_documents = {
        str(document.id): document
        for document in [*docs, *storage_documents]
    }
    final_documents = await ResourcePermissionGate.authorize_document_batch_read(
        db,
        credential=credential,
        documents=list(candidate_documents.values()),
        workspace_id=workspace_id,
    )
    if final_documents is None:
        raise HTTPException(404, "Document not found")

    # DocumentAccessContext refreshes overlapping Folder identity-map rows.
    # Reload and authorize all Folders afterwards so folder metadata,
    # capabilities and the topology used below come from the final Gate.
    current_folders, current_folder_by_id = await _load_document_folders(
        db, final_documents.actor.entity_id,
    )
    final_folders = await ResourcePermissionGate.authorize_folder_batch_read(
        db,
        credential=credential,
        folders=current_folders,
    )
    if final_folders is None:
        raise HTTPException(404, "Folder not found")
    from packages.core.services.knowledge_visibility import is_user_visible_folder_path

    final_visible_folders = [
        folder
        for folder in final_folders.folders
        if is_user_visible_folder_path(_folder_rel_path(folder, current_folder_by_id))
    ]
    final_visible_folder_ids = {str(folder.id) for folder in final_visible_folders}
    if browse_folder_id and browse_folder_id not in final_visible_folder_ids:
        raise HTTPException(404, "Folder not found")

    authorized_documents = [
        document
        for document in final_documents.documents
        if _document_matches_browse_filters(
            document,
            search_query=search_query.lower() if search_query else None,
            workspace_id=workspace_id,
            include_generated_assets=include_generated_assets,
            access_context=final_documents.access_context,
        )
        and (
            workspace_id is not None
            or document.folder_id is None
            or str(document.folder_id) in final_visible_folder_ids
        )
    ]
    if global_document_scope or search_query:
        docs = authorized_documents
    else:
        docs = [
            document
            for document in authorized_documents
            if (str(document.folder_id) if document.folder_id else None) == browse_folder_id
        ]

    if workspace_id:
        storage_documents = authorized_documents
    elif browse_folder_id and not search_query and scope != "all":
        final_storage_folder_ids = _folder_subtree_ids(
            final_visible_folders, browse_folder_id,
        )
        storage_documents = [
            document
            for document in authorized_documents
            if str(document.folder_id or "") in final_storage_folder_ids
        ]
    else:
        storage_documents = authorized_documents

    if global_document_scope and not search_query:
        direct_folders = []
    elif search_query:
        q = search_query.lower()
        direct_folders = [
            folder
            for folder in final_visible_folders
            if q in (folder.name or "").lower()
        ]
    else:
        direct_folders = [
            folder
            for folder in final_visible_folders
            if (folder.parent_id or None) == browse_folder_id
        ]
    direct_folders.sort(key=lambda folder: (folder.name or "").lower())

    media_signer = signer_for_request(request, user)
    items = [
        await _doc_resp_for_user(db, document, user, final_documents.access_context, media_signer=media_signer)
        for document in docs
    ]
    total = len(docs)
    direct_total_size = sum(
        int(getattr(document, "file_size", None) or 0)
        for document in docs
    )
    total_files = len(storage_documents)
    total_size = sum(
        int(getattr(document, "file_size", None) or 0)
        for document in storage_documents
    )
    folder_counts = _folder_counts_from_documents(
        final_visible_folders,
        storage_documents,
    )
    folder_responses = await _with_folder_display_names(db, user.entity_id, [
        await _folder_resp_for_user(
            db,
            folder,
            user,
            document_count=folder_counts.get(folder.id, 0),
            access_ctx=final_folders.access_context,
        )
        for folder in direct_folders
    ])

    return DocumentBrowseResponse(
        items=items,
        documents=items,
        folders=folder_responses,
        total=total,
        total_documents=total,
        total_folders=len(folder_responses),
        direct_total_files=total,
        direct_total_size=direct_total_size,
        total_files=total_files,
        total_size=total_size,
        storage_used_mb=gate.current,
        storage_limit_mb=gate.limit,
        max_upload_mb=settings.MANOR_MAX_UPLOAD_MB,
    )


@router.get("/indexing-status", response_model=list[DocumentIndexingStatusResponse])
async def document_indexing_statuses(
    ids: list[str] | None = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return only mutable indexing fields for visible documents.

    Knowledge uses this endpoint while a small set of documents is pending or
    processing. It avoids rebuilding and transferring the full folder browse
    payload every five seconds.
    """

    document_ids = list(dict.fromkeys(ids or []))
    if len(document_ids) > 100:
        raise HTTPException(422, "At most 100 document IDs may be polled")

    statuses: list[DocumentIndexingStatusResponse] = []
    for document_id in document_ids:
        document = await get_visible_document(
            db,
            document_id,
            user.entity_id,
            user_id=user.id,
            role=user.role,
        )
        if document is None:
            continue
        metadata = document.metadata_ if isinstance(document.metadata_, dict) else {}
        indexing = metadata.get("indexing")
        statuses.append(
            DocumentIndexingStatusResponse(
                id=document.id,
                vector_status=document.vector_status,
                indexing_progress=indexing if isinstance(indexing, dict) else None,
            )
        )
    return statuses


@router.get("/folder-tree", response_model=list[FolderResponse])
async def document_folder_tree(
    include_counts: bool = Query(True),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    credential = AuthenticatedUserCredential.from_user(user)
    visible_folders, _, access_context = await _visible_document_folders_for_user(
        db, user, credential=credential,
    )
    if include_counts:
        visible_folders, folder_counts, access_context = (
            await _authorized_folder_listing_snapshot(
                db,
                user,
                credential=credential,
                folders=visible_folders,
            )
        )
    else:
        folder_counts = {}
    return await _with_folder_display_names(db, user.entity_id, [
        await _folder_resp_for_user(
            db, f, user,
            document_count=folder_counts.get(f.id) if include_counts else None,
            access_ctx=access_context,
        )
        for f in sorted(
            visible_folders,
            key=lambda f: ((f.parent_id or ""), (f.name or "").lower()),
        )
    ], access_context=access_context)


async def _validate_folder_position(
    db: AsyncSession,
    entity_id: str,
    *,
    name: str,
    parent_id: str | None,
    owner_id: str | None,
    folder_id: str | None = None,
) -> tuple[list, dict[str, object]]:
    """Validate a logical Knowledge folder name/parent pair."""
    from packages.core.services.knowledge_visibility import is_user_visible_folder_path

    clean_name = name.strip()
    if not clean_name or "/" in clean_name or "\\" in clean_name:
        raise HTTPException(400, "Folder name must be a single path segment")

    folders, folder_by_id = await _load_document_folders(db, entity_id)
    if parent_id and parent_id not in folder_by_id:
        raise HTTPException(404, "Parent folder not found")

    if folder_id:
        if parent_id == folder_id:
            raise HTTPException(400, "Cannot move a folder into itself")
        current = folder_by_id.get(parent_id) if parent_id else None
        while current:
            if current.id == folder_id:
                raise HTTPException(400, "Cannot move a folder into its own child")
            current = folder_by_id.get(current.parent_id) if current.parent_id else None

    parent_parts: list[str] = []
    parent = folder_by_id.get(parent_id) if parent_id else None
    if parent:
        parent_parts = [p for p in _folder_rel_path(parent, folder_by_id).split("/") if p]
    candidate_path = "/".join([*parent_parts, clean_name])
    if not is_user_visible_folder_path(candidate_path):
        raise HTTPException(400, "Folder path is reserved for system use")

    workspace_shared = bool(parent_id and await _workspace_storage_for_folder(
        db, entity_id=entity_id, folder_id=parent_id,
    ))
    duplicate = next(
        (
            f for f in folders
            if f.parent_id == parent_id
            and (workspace_shared or f.owner_id == owner_id)
            and f.name == clean_name
            and f.id != folder_id
        ),
        None,
    )
    if duplicate:
        raise HTTPException(409, "A folder with that name already exists here")
    return folders, folder_by_id


@router.get("/folders", response_model=list[FolderResponse])
async def list_folders(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    credential = AuthenticatedUserCredential.from_user(user)
    visible_folders, _, _access_ctx = await _visible_document_folders_for_user(
        db, user, credential=credential,
    )
    visible_folders, folder_counts, access_context = (
        await _authorized_folder_listing_snapshot(
            db,
            user,
            credential=credential,
            folders=visible_folders,
        )
    )
    visible_folders = sorted(visible_folders, key=lambda f: f.created_at, reverse=True)

    return await _with_folder_display_names(db, user.entity_id, [
        await _folder_resp_for_user(
            db, f, user,
            document_count=folder_counts.get(f.id, 0),
            access_ctx=access_context,
        )
        for f in visible_folders
    ])


@router.post("/folders", response_model=FolderResponse, status_code=201)
async def create_folder(
    body: CreateFolderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import DocumentFolder
    await _require_document_upload(db, user)
    parent = None
    if body.parent_id:
        _, parent_by_id = await _load_document_folders(db, user.entity_id)
        parent = parent_by_id.get(body.parent_id)
        if parent is None:
            raise HTTPException(404, "Folder not found")
        await _require_folder_capability(
            db,
            user,
            parent,
            {Capability.UPLOAD_TO, Capability.EDIT},
            "Only the folder owner or a user with global management or upload/edit access can create folders here",
        )
    await _validate_folder_position(
        db,
        user.entity_id,
        name=body.name,
        parent_id=body.parent_id,
        owner_id=user.id,
    )
    folder = DocumentFolder(
        id=generate_ulid(),
        entity_id=user.entity_id,
        name=body.name.strip(),
        parent_id=body.parent_id,
        visibility=(
            "workspace"
            if parent is not None and await _workspace_storage_for_folder(
                db, entity_id=user.entity_id, folder_id=parent.id,
            )
            else "private"
        ),
    )
    # Inherit owner + perm fields from parent (RFC §13.3 — child
    # classification ≥ parent, child visibility ⊆ parent). New folder
    # gets the creating user as owner. Workspace children inherit Workspace
    # sharing; children in other shared folders stay private by default.
    if parent is not None:
        if getattr(parent, "classification", None):
            folder.classification = parent.classification
        if getattr(parent, "client_visible", None) is not None:
            folder.client_visible = parent.client_visible
    folder.owner_id = user.id
    db.add(folder)
    await db.flush()
    return (await _with_folder_display_names(db, user.entity_id, [
        await _folder_resp_for_user(db, folder, user, document_count=0),
    ]))[0]


@router.put("/folders/{folder_id}", response_model=FolderResponse)
async def rename_folder(
    folder_id: str,
    body: RenameFolderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    folders, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id.get(folder_id)
    if not folder:
        raise HTTPException(404, "Folder not found")
    await _require_folder_manager(db, user, folder)
    folders, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id[folder_id]
    clean_name = body.name.strip()
    await _validate_folder_position(
        db,
        user.entity_id,
        name=clean_name,
        parent_id=folder.parent_id,
        owner_id=folder.owner_id,
        folder_id=folder_id,
    )
    from packages.core.services.workspace_artifacts import (
        contains_workspace_artifact_root,
        resolve_workspace_folder_binding,
    )
    workspace_binding = await resolve_workspace_folder_binding(
        db,
        entity_id=user.entity_id,
        folder_id=folder.id,
    )
    is_workspace_root = (
        workspace_binding is not None
        and workspace_binding.artifact_folder_id == folder.id
        and not workspace_binding.relative_parts
    )
    if is_workspace_root:
        if not await user_can_manage_workspace(
            db,
            workspace_id=workspace_binding.workspace_id,
            user_id=user.id,
            entity_role=user.role,
        ):
            raise HTTPException(403, "Only Workspace owners/admins can rename this Workspace folder")
        from packages.core.services.entity_service import update_workspace

        workspace = await update_workspace(
            db,
            workspace_binding.workspace_id,
            user.entity_id,
            name=clean_name,
        )
        if workspace is None:
            raise HTTPException(404, "Workspace not found")
        await db.refresh(folder)
    else:
        if await contains_workspace_artifact_root(
            db,
            entity_id=user.entity_id,
            folder_ids=_folder_subtree_ids(folders, folder_id),
        ):
            raise HTTPException(409, "Folders containing Workspaces cannot be renamed")
        folder.name = clean_name
    await db.flush()
    return (await _with_folder_display_names(db, user.entity_id, [
        await _folder_resp_for_user(db, folder, user, document_count=0),
    ]))[0]


@router.delete("/folders/{folder_id}", status_code=204)
async def delete_folder(
    folder_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from packages.core.models.document import Document, DocumentFolder, DocumentGroupMember
    from packages.core.models.workspace import Workspace

    folders, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id.get(folder_id)
    if not folder:
        raise HTTPException(404, "Folder not found")
    await _require_folder_manager(db, user, folder)
    folders, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id[folder_id]
    folder_ids = _folder_subtree_ids(folders, folder_id)
    await db.execute(
        select(DocumentFolder).where(
            DocumentFolder.entity_id == user.entity_id,
            DocumentFolder.id.in_(folder_ids),
        ).order_by(DocumentFolder.id).with_for_update()
    )
    workspace_roots = list((await db.execute(
        select(Workspace).where(
            Workspace.entity_id == user.entity_id,
            Workspace.artifact_folder_id.in_(folder_ids),
        ).with_for_update()
    )).scalars().all())
    if workspace_roots:
        raise HTTPException(409, "Workspace folders cannot be deleted from Knowledge")
    folder_id_list = list(folder_ids)
    docs = list((await db.execute(
        select(Document).where(
            Document.entity_id == user.entity_id,
            Document.folder_id.in_(folder_id_list),
        ).order_by(Document.id).with_for_update()
    )).scalars().all())
    doc_ids = [doc.id for doc in docs]

    if doc_ids:
        from packages.core.services.comment_service import delete_resource_comments

        await delete_resource_comments(db, user.entity_id, "document", doc_ids)

    for doc in docs:
        if doc.fs_path and settings.MANOR_FS_ENABLED:
            full = _document_full_path(doc, user.entity_id)
            if full and os.path.isfile(full):
                os.remove(full)

    if doc_ids:
        await db.execute(
            DocumentGroupMember.__table__.delete()
            .where(DocumentGroupMember.document_id.in_(doc_ids))
        )
        await db.execute(
            Document.__table__.delete()
            .where(Document.entity_id == user.entity_id, Document.id.in_(doc_ids))
        )
    await db.execute(
        DocumentFolder.__table__.delete()
        .where(DocumentFolder.entity_id == user.entity_id, DocumentFolder.id.in_(folder_id_list))
    )
    await db.flush()
    from packages.core.services.tool_cache_version import bump_tool_cache_version
    await bump_tool_cache_version(user.entity_id, "documents")


@router.post("/folders/{folder_id}/move", response_model=FolderResponse)
async def move_folder(
    folder_id: str,
    body: MoveFolderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    folders, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id.get(folder_id)
    if not folder:
        raise HTTPException(404, "Folder not found")
    parent = None
    mutation_folders = [folder]
    if body.parent_id:
        parent = folder_by_id.get(body.parent_id)
        if not parent:
            raise HTTPException(404, "Parent folder not found")
        mutation_folders.append(parent)
    await _require_folder_managers(db, user, mutation_folders)
    folders, folder_by_id = await _load_document_folders(db, user.entity_id)
    folder = folder_by_id[folder_id]
    from packages.core.services.workspace_artifacts import contains_workspace_artifact_root
    if await contains_workspace_artifact_root(
        db,
        entity_id=user.entity_id,
        folder_ids=_folder_subtree_ids(folders, folder_id),
    ):
        raise HTTPException(409, "Workspace folders cannot be moved")
    await _validate_folder_position(
        db,
        user.entity_id,
        name=folder.name,
        parent_id=body.parent_id,
        owner_id=folder.owner_id,
        folder_id=folder_id,
    )
    new_vis, new_cls, new_cv, _adjustments = await _enforce_folder_invariants(
        db,
        entity_id=user.entity_id,
        folder_id=body.parent_id,
        visibility=folder.visibility,
        classification=folder.classification,
        client_visible=folder.client_visible,
    )
    folder.parent_id = body.parent_id
    folder.visibility = new_vis
    folder.classification = new_cls
    folder.client_visible = new_cv
    await db.flush()

    # Reapply the moved root's now-effective floor/ceiling through the whole
    # subtree. A move is a policy change, not just a parent_id mutation.
    children_by_parent: dict[str, list[DocumentFolder]] = {}
    for candidate in folders:
        if candidate.id != folder.id and candidate.parent_id:
            children_by_parent.setdefault(candidate.parent_id, []).append(candidate)
    ordered_descendants: list[DocumentFolder] = []
    queue = list(children_by_parent.get(folder.id, []))
    while queue:
        descendant = queue.pop(0)
        ordered_descendants.append(descendant)
        queue.extend(children_by_parent.get(descendant.id, []))
    for descendant in ordered_descendants:
        sub_vis, sub_cls, sub_cv, _ = await _enforce_folder_invariants(
            db,
            entity_id=user.entity_id,
            folder_id=descendant.parent_id,
            visibility=descendant.visibility,
            classification=descendant.classification,
            client_visible=descendant.client_visible,
        )
        descendant.visibility = sub_vis
        descendant.classification = sub_cls
        descendant.client_visible = sub_cv
    subtree_ids = [folder.id, *[descendant.id for descendant in ordered_descendants]]
    subtree_docs = list((await db.execute(
        select(Document).where(
            Document.entity_id == user.entity_id,
            Document.folder_id.in_(subtree_ids),
            Document.is_trashed.is_(False),
        )
    )).scalars().all())
    for document in subtree_docs:
        doc_vis, doc_cls, doc_cv, _ = await _enforce_folder_invariants(
            db,
            entity_id=user.entity_id,
            folder_id=document.folder_id,
            visibility=document.visibility,
            classification=document.classification,
            client_visible=document.client_visible,
        )
        document.visibility = doc_vis
        document.classification = doc_cls
        document.client_visible = doc_cv
    await db.flush()
    return (await _with_folder_display_names(db, user.entity_id, [
        await _folder_resp_for_user(db, folder, user, document_count=0),
    ]))[0]


# ── Move document to folder ──

class MoveToFolderRequest(BaseModel):
    folder_id: str | None = None  # None = move to root
    filing_only: bool = False  # Preserve the canonical source path and bytes


@router.post("/{doc_id}/move", response_model=DocumentResponse)
async def move_document_to_folder(
    doc_id: str,
    body: MoveToFolderRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    from packages.core.services.document_access import (
        lock_workspace_policy_rows,
        resolve_document_policy_lock_scope,
        resolve_folder_policy_lock_scope,
    )

    source_scope = await resolve_document_policy_lock_scope(db, doc)
    target_scope = await resolve_folder_policy_lock_scope(
        db, entity_id=user.entity_id, folder_id=body.folder_id,
    )
    await lock_workspace_policy_rows(
        db,
        entity_id=user.entity_id,
        workspace_ids=tuple(sorted(
            set(source_scope.workspace_ids) | set(target_scope.workspace_ids)
        )),
    )
    await _require_document_capability(
        db,
        user,
        doc,
        {Capability.MANAGE_METADATA},
        "Only the document owner or a user with global management or metadata access can move this document",
    )
    original_visibility = doc.visibility
    original_state = (
        doc.folder_id, doc.fs_path, doc.visibility, doc.metadata_,
        doc.classification, doc.client_visible, doc.owner_id, doc.created_by,
        doc.is_trashed, doc.quarantine_status, doc.source, doc.file_url,
    )
    target_folder_path = None
    workspace_binding = None
    if body.folder_id:
        from sqlalchemy import select as sel
        from packages.core.models.document import DocumentFolder
        folder_by_id = (await _load_document_folders(db, user.entity_id))[1]
        folder = (await db.execute(
            sel(DocumentFolder).where(
                DocumentFolder.id == body.folder_id,
                DocumentFolder.entity_id == user.entity_id,
            )
        )).scalar_one_or_none()
        if not folder:
            raise HTTPException(404, "Folder not found")
        await _require_folder_capability(
            db,
            user,
            folder,
            {Capability.UPLOAD_TO, Capability.EDIT},
            "Only the target folder owner or a user with global management or upload/edit access can move documents here",
        )
        from packages.core.services.knowledge_visibility import is_user_visible_folder_path
        target_folder_path = _folder_rel_path(folder, folder_by_id)
        if not is_user_visible_folder_path(target_folder_path):
            raise HTTPException(404, "Folder not found")
        workspace_binding = await _workspace_storage_for_folder(
            db,
            entity_id=user.entity_id,
            folder_id=body.folder_id,
        )
        if workspace_binding:
            target_folder_path = workspace_binding.storage_dir
    # RFC §13.3: moving into a folder auto-applies the folder's classification
    # floor and visibility ceiling. We do this before setting folder_id so
    # the audit trail and response reflect the post-move state.
    new_vis, new_cls, new_cv, folder_adjustments = await _enforce_folder_invariants(
        db,
        entity_id=user.entity_id,
        folder_id=body.folder_id,
        visibility=getattr(doc, "visibility", None),
        classification=getattr(doc, "classification", None),
        client_visible=getattr(doc, "client_visible", None),
    )
    # Group insertion also locks the Document row. Serialize the move with
    # sharing, then read the current group links before changing their scope.
    locked_doc = (await db.execute(
        select(Document).where(
            Document.id == doc_id,
            Document.entity_id == user.entity_id,
        ).with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if locked_doc is None or (
        locked_doc.folder_id, locked_doc.fs_path, locked_doc.visibility, locked_doc.metadata_,
        locked_doc.classification, locked_doc.client_visible, locked_doc.owner_id,
        locked_doc.created_by, locked_doc.is_trashed, locked_doc.quarantine_status,
        locked_doc.source, locked_doc.file_url,
    ) != original_state:
        raise HTTPException(409, "Document changed during the move; please retry")
    doc = locked_doc
    if folder_adjustments:
        if "visibility" in folder_adjustments:
            doc.visibility = new_vis
        if "classification" in folder_adjustments:
            doc.classification = new_cls
        if "client_visible" in folder_adjustments:
            doc.client_visible = new_cv
    from packages.core.models.document import DocumentGroupMember

    workspace_group_rows = (await db.execute(
        select(DocumentGroupMember.group_id, DocumentGroup.workspace_id)
        .join(DocumentGroup, DocumentGroup.id == DocumentGroupMember.group_id)
        .where(
            DocumentGroupMember.document_id == doc.id,
            DocumentGroup.entity_id == user.entity_id,
            DocumentGroup.workspace_id.isnot(None),
        )
    )).all()
    source_workspace_binding = await _workspace_storage_for_folder(
        db, entity_id=user.entity_id, folder_id=doc.folder_id,
    )
    from packages.core.services.workspace_artifacts import infer_workspace_id_from_storage_path

    source_workspace_id = (
        source_workspace_binding.workspace_id if source_workspace_binding else None
    ) or await infer_workspace_id_from_storage_path(
        entity_id=user.entity_id, rel_path=doc.fs_path or "",
    )
    source_workspace_ids = {
        str(workspace_id) for _, workspace_id in workspace_group_rows
    }
    if source_workspace_id:
        source_workspace_ids.add(source_workspace_id)
    metadata = doc.metadata_ if isinstance(doc.metadata_, dict) else {}
    origin = metadata.get("origin") if isinstance(metadata.get("origin"), dict) else {}
    if original_visibility == "workspace":
        source_workspace_ids.update(
            str(value) for value in (origin.get("workspace_id"), metadata.get("workspace_id"))
            if value
        )
    from packages.core.services.document_file_move import move_document_file_to_folder
    from packages.core.services.document_file_state import mark_document_file_missing

    workspace_group_rows = (await db.execute(
        select(DocumentGroupMember.group_id, DocumentGroup.workspace_id)
        .join(DocumentGroup, DocumentGroup.id == DocumentGroupMember.group_id)
        .where(
            DocumentGroupMember.document_id == doc.id,
            DocumentGroup.entity_id == user.entity_id,
            DocumentGroup.workspace_id.isnot(None),
        )
    )).all()
    source_workspace_binding = await _workspace_storage_for_folder(
        db, entity_id=user.entity_id, folder_id=doc.folder_id,
    )
    from packages.core.services.workspace_artifacts import infer_workspace_id_from_storage_path

    source_workspace_id = (
        source_workspace_binding.workspace_id if source_workspace_binding else None
    ) or await infer_workspace_id_from_storage_path(
        entity_id=user.entity_id, rel_path=doc.fs_path or "",
    )
    source_workspace_ids = {
        str(workspace_id) for _, workspace_id in workspace_group_rows
    }
    if source_workspace_id:
        source_workspace_ids.add(source_workspace_id)
    metadata = doc.metadata_ if isinstance(doc.metadata_, dict) else {}
    origin = metadata.get("origin") if isinstance(metadata.get("origin"), dict) else {}
    if original_visibility == "workspace":
        source_workspace_ids.update(
            str(value) for value in (origin.get("workspace_id"), metadata.get("workspace_id"))
            if value
        )
    if body.filing_only:
        from packages.core.services.workspace_artifacts import artifact_folder_id_from_entity_storage_path

        source_workspace_folder_id = artifact_folder_id_from_entity_storage_path(doc.fs_path)
        target_workspace_folder_id = (
            workspace_binding.artifact_folder_id if workspace_binding else None
        )
        if source_workspace_folder_id != target_workspace_folder_id:
            raise HTTPException(400, "Filing without moving bytes must stay in the same Workspace")
    else:
        from packages.core.services.document_file_move import move_document_file_to_folder
        from packages.core.services.document_file_state import mark_document_file_missing

        fs_move = move_document_file_to_folder(
            doc,
            entity_id=user.entity_id,
            target_folder_path=target_folder_path,
        )
        if fs_move.reason == "fs_unavailable":
            raise HTTPException(503, "Document storage is temporarily unavailable")
        if fs_move.reason == "missing_source":
            mark_document_file_missing(doc, source="document_move", trash=False)
    doc.folder_id = body.folder_id
    target_workspace_id = workspace_binding.workspace_id if workspace_binding else None
    stale_group_ids = [
        group_id for group_id, group_workspace_id in workspace_group_rows
        if str(group_workspace_id) != target_workspace_id
    ] if source_workspace_ids else []
    if stale_group_ids:
        await db.execute(
            DocumentGroupMember.__table__.delete().where(
                DocumentGroupMember.document_id == doc.id,
                DocumentGroupMember.group_id.in_(stale_group_ids),
            )
        )
    if workspace_binding:
        metadata = dict(doc.metadata_ or {})
        metadata.pop("workspace_id", None)
        doc.metadata_ = merge_document_metadata(
            metadata,
            origin={"workspace_id": workspace_binding.workspace_id},
        )
    elif source_workspace_ids:
        # Leaving a Workspace folder removes its implicit publication.
        doc.visibility = "private"
        metadata = dict(doc.metadata_ or {})
        origin = dict(metadata.get("origin") or {})
        if str(origin.get("workspace_id") or "") in source_workspace_ids:
            origin.pop("workspace_id", None)
            metadata["origin"] = origin
        if str(metadata.get("workspace_id") or "") in source_workspace_ids:
            metadata.pop("workspace_id", None)
        doc.metadata_ = metadata
    await db.flush()
    from packages.core.services.tool_cache_version import bump_tool_cache_version
    await bump_tool_cache_version(user.entity_id, "documents")
    if source_workspace_ids or target_workspace_id:
        from packages.core.workspace_chat.context import invalidate

        for workspace_id in source_workspace_ids | ({target_workspace_id} if target_workspace_id else set()):
            invalidate(workspace_id)
    return await _doc_resp_for_user(db, doc, user)


# ── Single document (path param — MUST be after fixed paths) ──

@router.put("/{doc_id}", response_model=DocumentResponse)
async def rename_one_document(
    doc_id: str,
    body: RenameDocumentRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Rename a document."""
    current = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not current:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        current,
        {Capability.MANAGE_METADATA},
        "Only the document owner or a user with global management or metadata access can rename this document",
    )
    doc = await rename_document(db, doc_id, user.entity_id, body.name)
    if not doc:
        raise HTTPException(404, "Document not found")
    return await _doc_resp_for_user(db, doc, user)


@router.get("/{doc_id}", response_model=DocumentResponse)
async def get_one_document(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
        allow_redacted=True,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    return await _doc_resp_for_user(db, doc, user)


@router.delete("/{doc_id}", status_code=204)
async def delete_one_document(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entity_id = str(user.entity_id)
    doc = await get_visible_document(
        db,
        doc_id,
        entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        doc = (await db.execute(
            select(Document).where(
                Document.id == doc_id,
                Document.entity_id == entity_id,
                Document.is_trashed.is_(True),
            )
        )).scalar_one_or_none()
    if not doc:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        doc,
        {Capability.DELETE},
        "Only the document owner or a user with global management or delete access can delete this document",
    )
    source_cleanup_bases = {doc.fs_path} if doc.fs_path else set()
    try:
        ok = await delete_document(
            db,
            doc_id,
            entity_id,
            include_trashed=bool(doc.is_trashed),
        )
    except DocumentMutationConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not ok:
        raise HTTPException(404, "Document not found")
    from packages.core.services.workspace_artifact_purge import (
        ARTIFACT_CLEANUP_KIND_FILE,
        document_derived_file_cleanup_bases,
        document_derived_tree_cleanup_bases,
        document_version_snapshot_cleanup_bases,
        drain_workspace_artifact_purge_jobs,
        enqueue_artifact_cleanup_jobs,
    )

    cleanup_bases = (
        document_derived_tree_cleanup_bases({doc_id})
        | document_version_snapshot_cleanup_bases({doc_id})
    )
    file_cleanup_bases = (
        source_cleanup_bases
        | document_derived_file_cleanup_bases({doc_id})
    )
    await enqueue_artifact_cleanup_jobs(db, entity_id, cleanup_bases)
    await enqueue_artifact_cleanup_jobs(
        db,
        entity_id,
        file_cleanup_bases,
        target_kind=ARTIFACT_CLEANUP_KIND_FILE,
    )
    await db.commit()
    cleanup_bases.update(file_cleanup_bases)
    await drain_workspace_artifact_purge_jobs(
        db,
        limit=len(cleanup_bases),
        entity_id=entity_id,
        storage_bases=cleanup_bases,
    )
    await _invalidate_committed_document_cache(entity_id)


@router.post("/{doc_id}/reindex", status_code=200)
async def reindex_one_document(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Reset a single document's vector_status to pending and trigger re-indexing."""
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        doc,
        {Capability.MANAGE_METADATA},
        "Only the document owner or a user with global management or metadata access can re-index this document",
    )
    doc.vector_status = VectorStatus.PENDING
    # Clear existing embedding
    try:
        await db.execute(text("UPDATE documents SET embedding = NULL WHERE id = :id"), {"id": doc_id})
    except Exception:
        pass
    await db.commit()
    # Trigger Celery task after commit so worker sees updated row
    try:
        from packages.core.tasks.ai_tasks import process_document_embeddings
        process_document_embeddings.delay(doc_id)
    except Exception:
        pass
    return {"status": "pending"}


@router.post("/{doc_id}/cancel-index", status_code=200)
async def cancel_index_document(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cancel indexing for a document — clear embedding and set status to 'skipped'."""
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        doc,
        {Capability.MANAGE_METADATA},
        "Only the document owner or a user with global management or metadata access can cancel indexing for this document",
    )
    doc.vector_status = VectorStatus.SKIPPED
    try:
        await db.execute(text("UPDATE documents SET embedding = NULL WHERE id = :id"), {"id": doc_id})
    except Exception:
        pass
    await db.flush()
    return {"status": "skipped"}


@router.post("/reindex", status_code=200)
async def reindex_documents(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Reset all entity documents to pending and trigger re-indexing."""
    if not await effective_user_has_permission(db, user, Permission.DOCS_MANAGE_ALL):
        raise HTTPException(403, "Global Knowledge management permission is required")
    count = await trigger_reindex(db, user.entity_id)
    return {"count": count}


@router.get("/{doc_id}/workspaces", response_model=list[str])
async def get_document_workspaces(
    doc_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return workspace IDs this document belongs to (via groups)."""
    from sqlalchemy import select
    from packages.core.models.document import DocumentGroupMember, DocumentGroup

    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    result = await db.execute(
        select(DocumentGroup.workspace_id)
        .join(DocumentGroupMember, DocumentGroupMember.group_id == DocumentGroup.id)
        .where(
            DocumentGroupMember.document_id == doc_id,
            DocumentGroup.entity_id == user.entity_id,
            DocumentGroup.workspace_id.isnot(None),
        )
    )
    workspace_ids = {str(row[0]) for row in result.all() if row[0]}
    readable_workspace_ids = await readable_workspace_ids_for_user(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    from packages.core.models.workspace import Workspace

    active_workspace_ids = set((await db.execute(
        select(Workspace.id).where(
            Workspace.entity_id == user.entity_id,
            Workspace.id.in_(workspace_ids),
            Workspace.deleted_at.is_(None),
        )
    )).scalars()) if workspace_ids else set()
    if readable_workspace_ids is not None:
        active_workspace_ids.intersection_update(readable_workspace_ids)
    return sorted(active_workspace_ids)


@router.post("/{doc_id}/groups/{group_id}", status_code=200)
async def add_to_group(
    doc_id: str, group_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    group = await _require_document_group_manager(db, user, group_id)
    workspace_id = str(group.workspace_id or "").strip() or None
    doc = await get_visible_document(
        db,
        doc_id,
        user.entity_id,
        user_id=user.id,
        role=user.role,
        workspace_id=workspace_id,
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    await _require_document_capability(
        db,
        user,
        doc,
        {Capability.MANAGE_METADATA},
        "Only the document owner or a user with global management or metadata access can add this document",
    )
    added = await add_document_to_group(db, doc_id, group_id, entity_id=user.entity_id)
    visibility_changed = bool(workspace_id and doc.visibility == "private")
    if visibility_changed:
        doc.visibility = "workspace"
    if workspace_id and (added or visibility_changed):
        await db.commit()
        await mark_workspace_knowledge_changed(user.entity_id, workspace_id)
    return {"added": added}
