"""Document, document group, and integration models."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Index, String, Text, event, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, attributes, mapped_column, object_session

from .base import Base, TimestampMixin, generate_ulid

logger = logging.getLogger(__name__)


class VectorStatus:
    """Canonical vector_status values — single source of truth."""
    PENDING = "pending"
    PROCESSING = "processing"
    GENERATING = "generating"
    READY = "ready"
    INDEXED = "indexed"        # legacy alias for READY
    FAILED = "failed"
    SKIPPED = "skipped"

    # Grouped sets for convenience
    IN_PROGRESS = {PENDING, PROCESSING, GENERATING}
    DONE = {READY, INDEXED, SKIPPED}
    TERMINAL = {READY, INDEXED, FAILED, SKIPPED}


class DocumentGroup(Base, TimestampMixin):
    __tablename__ = "document_groups"

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    workspace_id: Mapped[Optional[str]] = mapped_column(String(26))
    vector_store_id: Mapped[Optional[str]] = mapped_column(String(255))
    settings: Mapped[dict] = mapped_column(JSONB, server_default="{}")


class Document(Base, TimestampMixin):
    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_entity", "entity_id"),
        Index("ix_documents_entity_owner", "entity_id", "owner_id"),
        Index("ix_documents_browse_date", "entity_id", "is_trashed", "created_at", "id"),
        Index("ix_documents_browse_folder_date", "entity_id", "folder_id", "is_trashed", "created_at", "id"),
        Index("ix_documents_name", "entity_id", "name"),
        # Name searches that match file names alone (20261119_02).
        Index("ix_documents_name_trgm", "name", postgresql_using="gin",
              postgresql_ops={"name": "gin_trgm_ops"}),
        Index("ix_documents_fs_path", "fs_path"),
        Index(
            "uq_documents_upload_idempotency",
            "entity_id",
            "owner_id",
            "upload_idempotency_key",
            unique=True,
            postgresql_where=text("upload_idempotency_key IS NOT NULL"),
            sqlite_where=text("upload_idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_documents_entity_fs_path_active",
            "entity_id",
            "fs_path",
            unique=True,
            postgresql_where=text("fs_path IS NOT NULL AND is_trashed = false"),
            sqlite_where=text("fs_path IS NOT NULL AND is_trashed = 0"),
        ),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    fs_path: Mapped[Optional[str]] = mapped_column(String(1000))
    file_url: Mapped[Optional[str]] = mapped_column(String(1000))
    file_size: Mapped[Optional[int]] = mapped_column(BigInteger)
    file_type: Mapped[Optional[str]] = mapped_column(String(20))
    mime_type: Mapped[Optional[str]] = mapped_column(String(100))
    # SHA-256 of the source bytes, when a writer or the display-variant task
    # computed it. Names the content version of signed media URLs
    # (packages/core/services/media_urls.py); null means "not known yet".
    content_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    # pgvector embedding is managed via raw SQL (not in model) to avoid
    # requiring the vector extension at table creation time.
    # The embedding column is added by Alembic migration when pgvector is available.
    vector_status: Mapped[str] = mapped_column(String(20), default="pending")
    source: Mapped[str] = mapped_column(String(20), default="upload")
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, server_default="{}")
    created_by: Mapped[Optional[str]] = mapped_column(String(100))
    folder_id: Mapped[Optional[str]] = mapped_column(String(26))
    # Stable browser-upload receipt. A retry with the same key and fingerprint
    # returns this row instead of creating a second filesystem projection.
    upload_idempotency_key: Mapped[Optional[str]] = mapped_column(String(128))
    upload_request_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))

    # Trash / soft-delete fields
    is_trashed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    trashed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    trashed_by: Mapped[Optional[str]] = mapped_column(String(100))

    # ── Permission-v1 fields (see docs/PERMISSIONS_DESIGN_ZH.md §13) ─────
    visibility: Mapped[str] = mapped_column(String(20), nullable=False, server_default="private")
    # private | workspace | entity | public
    classification: Mapped[str] = mapped_column(String(20), nullable=False, server_default="internal")
    # public | internal | confidential | restricted
    owner_id: Mapped[Optional[str]] = mapped_column(String(26))
    client_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    pii_detected: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    quarantine_status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="clean")
    # clean | pending_scan | quarantined | rejected


@event.listens_for(Document, "before_update")
def _forget_content_sha256_on_new_bytes(_mapper, _connection, document: Document) -> None:
    # Many writers replace a file's bytes and only update its size.
    # A digest they did not refresh in the same flush no longer names the
    # content, so drop it; media_urls falls back to a size/path/mtime version.
    if attributes.get_history(document, "content_sha256").has_changes():
        return
    if any(attributes.get_history(document, key).has_changes() for key in ("file_size", "file_url")):
        document.content_sha256 = None


# What names a Document's bytes for its display variants (media_urls.content_version).
_DISPLAY_SOURCE_KEYS = ("fs_path", "file_url", "file_size", "content_sha256", "mime_type")


def _source_identity_changed(document: Document) -> bool:
    if any(attributes.get_history(document, key).has_changes() for key in _DISPLAY_SOURCE_KEYS):
        return True
    # Same size and path, new bytes: the change pipeline records a new mtime.
    history = attributes.get_history(document, "metadata_")
    if not history.has_changes():
        return False
    before = (history.deleted[0] if history.deleted else None) or {}
    after = (history.added[0] if history.added else None) or {}
    return before.get("file_integrity") != after.get("file_integrity")


def _schedule_display_variants(document: Document) -> None:
    from packages.core.services.media_variants import schedule_display_variants_after_commit

    session = object_session(document)
    if session is None:
        return
    try:
        schedule_display_variants_after_commit(session, document)
    except Exception:  # noqa: BLE001 - a thumbnail must never fail the write
        logger.debug("display variant scheduling failed for %s", document.id, exc_info=True)


# Every writer, not only Knowledge sync: MCP files, generated media, video
# exports and sandbox rows create Documents directly. Dispatch happens after
# commit and only when the current version has no recorded thumb, so the
# worker recording its own result does not schedule again.
@event.listens_for(Document, "after_insert")
def _schedule_display_variants_for_new_document(_mapper, _connection, document: Document) -> None:
    _schedule_display_variants(document)


@event.listens_for(Document, "after_update")
def _schedule_display_variants_for_new_bytes(_mapper, _connection, document: Document) -> None:
    if _source_identity_changed(document):
        _schedule_display_variants(document)


class DocumentChunk(Base):
    """A retrieval-sized slice of one document's extracted text.

    RAG used to embed one whole document into a single averaged vector
    (see index_document's history), which dilutes a long document into one
    point — a fact three pages in gets no more representation than the title.
    Chunks are embedded independently so retrieval finds the paragraph, not
    just the document.

    ``embedding`` (pgvector) is added via raw SQL in the creating migration,
    matching ``Document.embedding`` — see the comment there.
    """
    __tablename__ = "document_chunks"
    __table_args__ = (
        Index("ix_document_chunks_document", "document_id", "chunk_index"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    document_id: Mapped[str] = mapped_column(
        String(26), nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )


class DocumentFolder(Base, TimestampMixin):
    """A folder for organizing documents."""
    __tablename__ = "document_folders"
    __table_args__ = (
        Index("ix_document_folders_entity", "entity_id"),
        Index("ix_document_folders_entity_owner", "entity_id", "owner_id"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_id: Mapped[Optional[str]] = mapped_column(String(26))

    # ── Permission-v1 fields ─────────────────────────────────────────────
    visibility: Mapped[str] = mapped_column(String(20), nullable=False, server_default="private")
    classification: Mapped[str] = mapped_column(String(20), nullable=False, server_default="internal")
    owner_id: Mapped[Optional[str]] = mapped_column(String(26))
    client_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")


Index(
    "uq_document_folders_entity_parent_owner_name",
    DocumentFolder.entity_id,
    func.coalesce(DocumentFolder.parent_id, ""),
    func.coalesce(DocumentFolder.owner_id, ""),
    DocumentFolder.name,
    unique=True,
)


class DocumentGroupMember(Base):
    __tablename__ = "document_group_members"

    document_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Integration(Base, TimestampMixin):
    """User-owned non-OAuth integration credentials.

    ``entity_id`` bounds the connection to one Entity, but never grants
    Entity-wide visibility. The owner may explicitly grant another member
    ``use`` access; the owner remains the only user who can manage or share
    the connection.
    """
    __tablename__ = "integrations"
    __table_args__ = (
        Index("ix_integrations_entity_provider", "entity_id", "provider"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    # Connections are private to the user who created them. Sharing is an
    # explicit ResourceGrant, never an implicit Entity-wide fallback.
    owner_user_id: Mapped[Optional[str]] = mapped_column(String(26))
    # Historical provenance remains distinct from ownership so old rows can be
    # migrated conservatively when their original owner is known.
    created_by_user_id: Mapped[Optional[str]] = mapped_column(String(26))
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active")
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    # Legacy plaintext credentials. Read via CredentialService.lease_integration
    # which transparently routes legacy_jsonb vs vault-encrypted rows. New
    # writes should call CredentialService.store_integration which clears
    # this field and populates credential_ref.
    credentials: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    credential_ref: Mapped[Optional[str]] = mapped_column(Text)
    credential_scheme: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="legacy_jsonb",
    )
    required_permission: Mapped[Optional[str]] = mapped_column(String(64))
    # e.g. "mcp.quickbooks.use". None = any active staff member may use.


class Channel(Base, TimestampMixin):
    """Channel binding — connects a user's messaging channel to an agent
    (or, preferably, an AgentSubscription so the same agent can run
    against different workspaces with per-workspace prompts / tools /
    memory).

    Resolution order used by the gateway:
      1. ``ChannelContact.agent_subscription_id`` — per-sender pin, wins
         over channel default. Lets a single shared bot route customer A
         to Workspace-A and customer B to Workspace-B.
      2. ``Channel.agent_subscription_id`` — channel default.
      3. ``Channel.agent_id`` — legacy single-agent binding, synthesised
         into a stub subscription at dispatch time. Existing deployments
         keep working until the admin promotes the binding via the UI.
    """
    __tablename__ = "channels"
    __table_args__ = (
        Index(
            "ux_channels_active_whatsapp_config",
            text("(config ->> 'channel_config_id')"),
            unique=True,
            postgresql_where=text(
                "type = 'whatsapp' AND status = 'active' "
                "AND config ->> 'channel_config_id' IS NOT NULL"
            ),
            sqlite_where=text(
                "type = 'whatsapp' AND status = 'active' "
                "AND config ->> 'channel_config_id' IS NOT NULL"
            ),
        ),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    user_id: Mapped[Optional[str]] = mapped_column(String(26))
    workspace_id: Mapped[Optional[str]] = mapped_column(String(26))
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(255))
    config: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    agent_id: Mapped[Optional[str]] = mapped_column(String(26))
    agent_subscription_id: Mapped[Optional[str]] = mapped_column(String(26))
    status: Mapped[str] = mapped_column(String(20), default="active")
