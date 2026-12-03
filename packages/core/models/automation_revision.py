"""Append-only Workspace change log (M11 revisions, extended by DevOps B).

One row per configuration change of a revisioned row (``target_kind`` +
``target_id`` + ``revision``), an applied operation draft
(``workspace_operation``, ``target_id`` = Workspace id), a Blueprint
upgrade/undo (``blueprint_release``) or a governance edit
(``governance_policy``). ``before``/``after`` hold only the changed fields
(create: before NULL; delete: after NULL), cleaned of credentials and
machine translations. Rows written before the change log have NULL
``source``. No DB-level FKs, matching repo convention.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, generate_ulid


class AutomationRevision(Base):
    __tablename__ = "automation_revisions"
    __table_args__ = (
        Index(
            "uq_automation_revisions_target_rev",
            "target_kind", "target_id", "revision",
            unique=True,
        ),
        # Newest-first listing per Workspace scans this index backwards.
        Index("ix_automation_revisions_ws_created", "workspace_id", "created_at", "id"),
        Index(
            "ix_automation_revisions_draft", "draft_id",
            postgresql_where=text("draft_id IS NOT NULL"),
        ),
        Index(
            "ix_automation_revisions_reverts", "reverts_change_id",
            postgresql_where=text("reverts_change_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[Optional[str]] = mapped_column(String(26), nullable=True)
    workspace_id: Mapped[Optional[str]] = mapped_column(String(26), nullable=True)

    target_kind: Mapped[str] = mapped_column(String(30), nullable=False)
    target_id: Mapped[str] = mapped_column(String(26), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)

    # Field-level change summary ({field: new_value}), never a full dump.
    patch: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)

    # user | agent | system
    changed_by_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="system")
    changed_by_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # e.g. the proposal_item id whose approval caused the change.
    causation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # create | update | delete
    operation: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    before: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    after: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # ui | mcp | agent | blueprint_upgrade | api | system | install
    source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # The OAuth client id or ``pat:<id>`` acting for the user.
    actor_client: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    draft_id: Mapped[Optional[str]] = mapped_column(String(26), nullable=True)
    reverts_change_id: Mapped[Optional[str]] = mapped_column(String(26), nullable=True)
    # {task_id, workflow_run_id, conversation_id, on_behalf_of_user_id,
    #  upgrade_id, install_id, support_session}
    context: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True), nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
