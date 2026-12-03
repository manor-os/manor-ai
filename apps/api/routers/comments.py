"""Comment endpoints — threaded comments on tasks, documents, etc."""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database import get_db
from packages.core.models.comment import Comment
from packages.core.models.permission import Capability, ResourceType
from packages.core.models.user import User
from packages.core.permissions import Permission, effective_user_has_permission
from packages.core.services.document_access import (
    effective_document_capabilities_for_user,
    get_visible_document,
    user_can_read_document,
)
from packages.core.services.document_service import get_document_for_update
from packages.core.services.entity_service import get_workspace
from packages.core.services.task_service import get_task
from packages.core.services.comment_service import (
    create_comment,
    list_comments,
    update_comment,
    delete_comment,
    add_reaction,
    get_comment_count,
    normalize_comment_resource_type,
)
from apps.api.deps import (
    get_current_user,
    require_workspace_readable,
    require_workspace_writable,
)

router = APIRouter(prefix="/api/v1/comments", tags=["comments"])


# ── Schemas ──

_COMMENT_CONTENT_MAX_LENGTH = 10_000


class CommentResponse(BaseModel):
    id: str
    entity_id: str
    resource_type: str
    resource_id: str
    parent_id: str | None = None
    user_id: str
    user_email: str | None = None
    display_name: str | None = None
    user_display_name: str | None = None
    user_avatar_url: str | None = None
    content: str
    mentions: list = Field(default_factory=list)
    anchor: dict = Field(default_factory=dict)
    reactions: dict = Field(default_factory=dict)
    is_edited: bool = False
    status: str = "active"
    created_at: str | None = None
    updated_at: str | None = None
    replies: list = Field(default_factory=list)


class CommentAnchorRequest(BaseModel):
    """Validated anchor fields while preserving future viewer-specific metadata."""

    model_config = ConfigDict(extra="allow")

    type: str | None = Field(default=None, max_length=50)
    mode: str | None = Field(default=None, max_length=50)
    label: str | None = Field(default=None, max_length=500)
    source: str | None = Field(default=None, max_length=500)
    line: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)
    quote: str | None = Field(default=None, max_length=500)
    quote_occurrence: int | None = Field(default=None, ge=0)

    @field_validator("type", "mode", "label", "source", "quote")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def validate_ranges(self) -> "CommentAnchorRequest":
        if (self.start is None) != (self.end is None):
            raise ValueError("anchor start and end must be provided together")
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("anchor end must be greater than start")
        if self.line is not None and self.line_end is not None and self.line_end < self.line:
            raise ValueError("anchor line_end must not precede line")
        if len(json.dumps(self.model_dump(), ensure_ascii=False, default=str)) > 4_000:
            raise ValueError("anchor metadata is too large")
        return self


class CommentCreateRequest(BaseModel):
    resource_type: str = Field(min_length=1, max_length=50)
    resource_id: str = Field(min_length=1, max_length=26)
    content: str = Field(min_length=1, max_length=_COMMENT_CONTENT_MAX_LENGTH)
    parent_id: str | None = Field(default=None, max_length=26)
    mentions: list[str] = Field(default_factory=list, max_length=50)
    anchor: CommentAnchorRequest | None = None

    @field_validator("resource_type", "resource_id", "content", "parent_id", mode="before")
    @classmethod
    def strip_text(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("resource_type")
    @classmethod
    def normalize_resource_type(cls, value: str) -> str:
        return normalize_comment_resource_type(value)

    @field_validator("mentions")
    @classmethod
    def normalize_mentions(cls, mentions: list[str]) -> list[str]:
        normalized = [mention.strip() for mention in mentions if mention.strip()]
        if any(len(mention) > 255 for mention in normalized):
            raise ValueError("mentions must be at most 255 characters")
        return list(dict.fromkeys(normalized))


class CommentUpdateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=_COMMENT_CONTENT_MAX_LENGTH)

    @field_validator("content", mode="before")
    @classmethod
    def strip_content(cls, value):
        return value.strip() if isinstance(value, str) else value


class ReactionRequest(BaseModel):
    reaction: Literal["thumbsup"]

    @field_validator("reaction", mode="before")
    @classmethod
    def normalize_reaction(cls, value):
        return value.strip().lower() if isinstance(value, str) else value


class CommentCountResponse(BaseModel):
    count: int


# ── Endpoints ──

@router.get("", response_model=list[CommentResponse])
async def list_resource_comments(
    resource_type: str = Query(...),
    resource_id: str = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List threaded comments for a resource."""
    resource_type = normalize_comment_resource_type(resource_type)
    await _require_resource_access(
        db,
        user,
        resource_type=resource_type,
        resource_id=resource_id,
        require_comment=False,
    )
    return await list_comments(db, user.entity_id, resource_type, resource_id)


@router.post("", response_model=CommentResponse, status_code=201)
async def create_new_comment(
    body: CommentCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a comment on a resource."""
    await _require_resource_access(
        db,
        user,
        resource_type=body.resource_type,
        resource_id=body.resource_id,
        require_comment=True,
    )
    try:
        comment = await create_comment(
            db,
            entity_id=user.entity_id,
            resource_type=body.resource_type,
            resource_id=body.resource_id,
            user_id=user.id,
            content=body.content,
            user_email=user.email,
            parent_id=body.parent_id,
            mentions=body.mentions,
            anchor=body.anchor.model_dump(exclude_none=True) if body.anchor else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return _to_response(comment, user)


@router.put("/{comment_id}", response_model=CommentResponse)
async def edit_comment(
    comment_id: str,
    body: CommentUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Edit a comment (only by author)."""
    await _require_comment_resource_access(
        db,
        user,
        comment_id=comment_id,
        require_comment=True,
    )
    try:
        comment = await update_comment(db, comment_id, user.entity_id, user.id, body.content)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found")
    return _to_response(comment, user)


@router.delete("/{comment_id}", status_code=204)
async def remove_comment(
    comment_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Soft-delete a comment (only by author)."""
    await _require_comment_resource_access(
        db,
        user,
        comment_id=comment_id,
        require_comment=False,
    )
    try:
        ok = await delete_comment(db, comment_id, user.entity_id, user.id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail="Comment not found")


@router.post("/{comment_id}/reactions")
async def toggle_reaction(
    comment_id: str,
    body: ReactionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Toggle a reaction on a comment."""
    await _require_comment_resource_access(
        db,
        user,
        comment_id=comment_id,
        require_comment=True,
    )
    reactions = await add_reaction(db, comment_id, user.entity_id, user.id, body.reaction)
    if reactions is None:
        raise HTTPException(status_code=404, detail="Comment not found")
    return {"reactions": reactions}


@router.get("/count", response_model=CommentCountResponse)
async def count_comments(
    resource_type: str = Query(...),
    resource_id: str = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get comment count for a resource."""
    resource_type = normalize_comment_resource_type(resource_type)
    await _require_resource_access(
        db,
        user,
        resource_type=resource_type,
        resource_id=resource_id,
        require_comment=False,
    )
    count = await get_comment_count(db, user.entity_id, resource_type, resource_id)
    return {"count": count}


# ── Helpers ──

_TASK_RESOURCE = "task"
_WORKSPACE_RESOURCE = "workspace"


def _is_document_resource(resource_type: str) -> bool:
    return normalize_comment_resource_type(resource_type) == ResourceType.DOCUMENT


async def _readable_parent_workspace_id(
    db: AsyncSession,
    user: User,
    *,
    resource_type: str,
    resource_id: str,
) -> str | None:
    """The Workspace a Task or Workspace comment belongs to, when ``user`` may read it.

    An unreadable parent answers 404, the same as one that does not exist. A
    Task outside any Workspace is a company-level Task: readable by the
    company, as on the Tasks API.
    """
    if resource_type == _TASK_RESOURCE:
        task = await get_task(db, resource_id, user.entity_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        workspace_id = task.workspace_id
        not_found = "Task not found"
    else:
        workspace = await get_workspace(
            db, resource_id, user.entity_id, initialize_artifact_folder=False,
        )
        if workspace is None:
            raise HTTPException(status_code=404, detail="Workspace not found")
        workspace_id = workspace.id
        not_found = "Workspace not found"
    try:
        await require_workspace_readable(db, user, workspace_id)
    except HTTPException as exc:
        raise HTTPException(status_code=404, detail=not_found) from exc
    return workspace_id


async def _user_is_document_manager(
    db: AsyncSession,
    user: User,
    doc,
) -> bool:
    if await effective_user_has_permission(db, user, Permission.DOCS_MANAGE_ALL):
        return True
    if getattr(doc, "owner_id", None) == user.id:
        return True
    return getattr(doc, "created_by", None) == user.id


async def _require_resource_access(
    db: AsyncSession,
    user: User,
    *,
    resource_type: str,
    resource_id: str,
    require_comment: bool,
) -> None:
    """Authorize a comment read or write through the parent resource.

    A comment is as private as what it is about. Documents use the document
    ACL (read to see, the comment capability to write); Tasks and Workspaces
    use the Workspace gate (read to see, write to comment). Any other type has
    no parent the server can check, so it is refused instead of being open to
    the whole company.
    """
    resource_type = normalize_comment_resource_type(resource_type)
    if resource_type in (_TASK_RESOURCE, _WORKSPACE_RESOURCE):
        workspace_id = await _readable_parent_workspace_id(
            db, user, resource_type=resource_type, resource_id=resource_id,
        )
        if require_comment:
            await require_workspace_writable(db, user, workspace_id)
        return
    if not _is_document_resource(resource_type):
        raise HTTPException(
            status_code=400,
            detail="Comments are supported on documents, tasks and workspaces only",
        )

    if require_comment:
        # Document hard-delete paths take this same row lock before removing
        # comments. Whichever transaction arrives first therefore completes
        # atomically: a committed comment is cleaned by the deleter, or a
        # completed delete makes this mutation return 404.
        doc = await get_document_for_update(db, resource_id, user.entity_id)
        can_read = await user_can_read_document(
            db,
            doc,
            entity_id=user.entity_id,
            user_id=user.id,
            role=user.role,
        )
        if not can_read:
            doc = None
    else:
        doc = await get_visible_document(
            db,
            resource_id,
            user.entity_id,
            user_id=user.id,
            role=user.role,
        )
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    if not require_comment:
        return
    if await _user_is_document_manager(db, user, doc):
        return

    capabilities = await effective_document_capabilities_for_user(
        db,
        document=doc,
        user_id=user.id,
        role=user.role,
    )
    if Capability.COMMENT not in capabilities:
        raise HTTPException(
            status_code=403,
            detail="Only users with comment access can comment on this document",
        )


async def _require_comment_resource_access(
    db: AsyncSession,
    user: User,
    *,
    comment_id: str,
    require_comment: bool,
) -> None:
    result = await db.execute(
        select(Comment).where(
            Comment.id == comment_id,
            Comment.entity_id == user.entity_id,
        )
    )
    comment = result.scalar_one_or_none()
    if not comment or normalize_comment_resource_type(comment.resource_type) not in (
        ResourceType.DOCUMENT, _TASK_RESOURCE, _WORKSPACE_RESOURCE,
    ):
        # A comment on a type without an authorizable parent is not served.
        raise HTTPException(status_code=404, detail="Comment not found")
    await _require_resource_access(
        db,
        user,
        resource_type=comment.resource_type,
        resource_id=comment.resource_id,
        require_comment=require_comment,
    )


def _user_display_name(user: User | None) -> str | None:
    if not user:
        return None
    full_name = " ".join(
        part.strip()
        for part in (user.first_name or "", user.last_name or "")
        if part and part.strip()
    )
    return user.display_name or full_name or None


def _to_response(c, author: User | None = None) -> dict:
    display_name = _user_display_name(author)
    return {
        "id": c.id,
        "entity_id": c.entity_id,
        "resource_type": c.resource_type,
        "resource_id": c.resource_id,
        "parent_id": c.parent_id,
        "user_id": c.user_id,
        "user_email": c.user_email,
        "display_name": display_name,
        "user_display_name": display_name,
        "user_avatar_url": author.avatar_url if author else None,
        "content": c.content,
        "mentions": c.mentions,
        "anchor": c.anchor or {},
        "reactions": c.reactions,
        "is_edited": c.is_edited,
        "status": c.status,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        "replies": [],
    }
