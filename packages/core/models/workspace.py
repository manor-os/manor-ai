"""Workspace (operation) and agent models."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from packages.core.constants.workspace_operations import WorkspaceOperationDraftStatus

from .base import Base, SoftDeleteMixin, TimestampMixin, generate_ulid


class Workspace(Base, TimestampMixin, SoftDeleteMixin):
    """A workspace (operation) within an entity."""
    __tablename__ = "workspaces"
    __table_args__ = (
        Index("ix_workspaces_entity", "entity_id"),
        Index("uq_workspaces_artifact_folder_id", "artifact_folder_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # One stable identity shared by the logical Knowledge folder and physical
    # artifact storage. Display names may change without moving files.
    artifact_folder_id: Mapped[Optional[str]] = mapped_column(String(26))
    description: Mapped[Optional[str]] = mapped_column(String)
    category: Mapped[Optional[str]] = mapped_column(String(100))
    address: Mapped[Optional[str]] = mapped_column(String)
    kind: Mapped[Optional[str]] = mapped_column(String(100))  # property, project, campaign, etc.
    operating_context: Mapped[Optional[str]] = mapped_column(String)  # location/context description
    primary_work: Mapped[Optional[str]] = mapped_column(String)  # core responsibilities
    operating_model: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")  # services, goals, rules, automations, evaluation
    operation_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0",
    )
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    status: Mapped[str] = mapped_column(String(20), default="active")

    # ── Extended fields ──────────────────────────────────────────────────────
    longitude: Mapped[Optional[float]] = mapped_column(Numeric(10, 7))
    latitude: Mapped[Optional[float]] = mapped_column(Numeric(10, 7))
    cover_image_url: Mapped[Optional[str]] = mapped_column(String(500))
    attribute_tags: Mapped[list] = mapped_column(ARRAY(String), server_default="{}")
    identity_label: Mapped[Optional[str]] = mapped_column(String(255))
    property_type: Mapped[Optional[str]] = mapped_column(String(50))
    occupancy_status: Mapped[Optional[str]] = mapped_column(String(50))
    pms_property_id: Mapped[Optional[str]] = mapped_column(String(100))
    pms_unit_id: Mapped[Optional[str]] = mapped_column(String(100))
    heartbeat_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    heartbeat_cadence: Mapped[Optional[str]] = mapped_column(String(50))
    last_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # ── Budget tracking (M8) ──────────────────────────────────────────
    # Workspace-level cost cap. Null = no cap. Enforced in
    # Dispatcher.checkout_steps_for_worker — when monthly_spent_usd
    # crosses budget, new leases for this workspace are refused (and
    # if auto_pause_on_budget=True, the workspace is paused until
    # the operator raises the cap).
    monthly_budget_usd: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    monthly_spent_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, default=0, server_default="0",
    )
    budget_reset_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    auto_pause_on_budget: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true",
    )
    budget_alert_state: Mapped[Optional[str]] = mapped_column(String(20))
    # 'normal' | 'warning_80' | 'critical_100' — dedupes chat alerts


class WorkspaceStaff(Base, TimestampMixin):
    """Workspace membership.

    Originally a loose staff↔workspace assignment table; permissions-v1
    promotes it to the canonical workspace membership record. ``user_id``
    is the new direct identity link (preferred for new code); ``staff_id``
    stays for backwards compatibility. ``role`` becomes the workspace-level
    role (owner / editor / contributor / viewer) — see
    docs/PERMISSIONS_DESIGN_ZH.md §5.
    """
    __tablename__ = "workspace_staff"
    __table_args__ = (
        Index(
            "uq_workspace_staff_workspace_user",
            "workspace_id",
            "user_id",
            unique=True,
        ),
        Index("ix_workspace_staff_user", "user_id"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    staff_id: Mapped[Optional[str]] = mapped_column(String(26))
    user_id: Mapped[Optional[str]] = mapped_column(String(26))
    role: Mapped[Optional[str]] = mapped_column(String(50))
    added_by: Mapped[Optional[str]] = mapped_column(String(26))
    added_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="active")
    # Set when the seat is derived from a WorkspaceCollaboration grant; such a
    # seat is rewritten only by external_collaboration_access.sync_external_access.
    collaboration_id: Mapped[Optional[str]] = mapped_column(String(26))


class Agent(Base, TimestampMixin, SoftDeleteMixin):
    """An AI agent (template or entity-owned)."""
    __tablename__ = "agents"
    __table_args__ = (
        Index("ix_agents_entity", "entity_id"),
        Index("ix_agents_tags", "tags", postgresql_using="gin"),
        Index("ix_agents_workspace", "entity_id", "workspace_id"),
        Index("ix_agents_owner", "entity_id", "owner_user_id"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[Optional[str]] = mapped_column(String(26))  # NULL = platform template
    # Ownership triple read by packages/core/services/resource_access.py.
    # NULL owner = pre-migration row (only an entity admin may modify it);
    # workspace_id records the owning/home Workspace for access and lifecycle.
    # Deployment is separate: an explicit subscription may reuse this Agent in
    # other Workspaces, and NULL means it has no home Workspace.
    owner_user_id: Mapped[Optional[str]] = mapped_column(String(26))
    workspace_id: Mapped[Optional[str]] = mapped_column(String(26))
    visibility: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="entity"
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[Optional[str]] = mapped_column(String(100))
    description: Mapped[Optional[str]] = mapped_column(String)
    avatar_url: Mapped[Optional[str]] = mapped_column(String(500))
    system_prompt: Mapped[Optional[str]] = mapped_column(String)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    is_template: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    category: Mapped[Optional[str]] = mapped_column(String(100))
    tags: Mapped[list] = mapped_column(ARRAY(String), server_default="{}")
    source: Mapped[str] = mapped_column(String(20), default="custom")
    status: Mapped[str] = mapped_column(String(20), default="active")
    # Author-managed version label. Mirrors Skill.version so blueprints
    # can reference agents by (slug, min_version) the same way they
    # reference skills. Convention: semver-ish strings ("1.0", "2.1.3");
    # comparison is string-lexicographic — that's fine for the common
    # case where authors stick to N.N.N. Bump on breaking changes to
    # system_prompt / tools / config that downstream blueprints depend
    # on. There is no agent_versions table — to ship a v2, create a new
    # Agent row with a new slug (e.g. ``x-poster-v2``) OR bump the
    # version field and update consumers.
    version: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="1.0",
    )
    # M11 config revision — the machine-owned counterpart of ``version``.
    # Split of duties: ``version`` is the AUTHOR's human label (semver-ish
    # string, referenced by blueprint ``min_version``, bumped by hand and
    # only for releases); ``revision`` is a monotone integer the platform
    # bumps automatically via ``packages.core.revisions.bump_revision`` on
    # every behavior-affecting content change (system_prompt / config /
    # status), with an ``automation_revisions`` audit row. Ledger events
    # stamp ``revision`` into ``config_versions`` so outcome analysis can
    # attribute a run to the exact config that produced it; CAS
    # (``assert_revision``) also runs against it.
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1", default=1,
    )


class AgentSubscription(Base, TimestampMixin):
    """Deployment of an agent into a specific (entity, workspace) pair.

    One ``Agent`` row is the brain (system prompt, avatar, base config);
    each ``AgentSubscription`` is a place that agent is actually running,
    with its own optional overrides — custom system prompt, tool config,
    and eventually memory scope. Channel bindings and conversations
    reference *this* row, not the ``Agent`` directly, so the same agent
    can serve multiple workspaces without cross-talk.
    """
    __tablename__ = "agent_subscriptions"
    __table_args__ = (
        UniqueConstraint(
            "entity_id",
            "agent_id",
            "workspace_id",
            "service_key",
            name="uq_agent_subscriptions_workspace_service_agent",
        ),
        Index(
            "uq_agent_subscriptions_workspace_default_agent",
            "entity_id",
            "agent_id",
            "workspace_id",
            unique=True,
            postgresql_where=text(
                "workspace_id IS NOT NULL AND service_key IS NULL"
            ),
        ),
        Index(
            "uq_agent_subscriptions_personal_owner",
            "entity_id",
            "agent_id",
            "owner_user_id",
            unique=True,
            postgresql_where=text(
                "workspace_id IS NULL AND owner_user_id IS NOT NULL"
            ),
        ),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[Optional[str]] = mapped_column(String(26))
    owner_user_id: Mapped[Optional[str]] = mapped_column(String(26))
    name: Mapped[Optional[str]] = mapped_column(String(255))  # friendly label shown in pickers
    service_key: Mapped[Optional[str]] = mapped_column(String(100))  # which workspace service this agent is bound to
    custom_prompt: Mapped[Optional[str]] = mapped_column(String)
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    status: Mapped[str] = mapped_column(String(20), default="active")


class ToolDefinition(Base, TimestampMixin):
    """Global tool catalog."""
    __tablename__ = "tool_definitions"

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    display_name: Mapped[Optional[str]] = mapped_column(String(200))
    description: Mapped[Optional[str]] = mapped_column(String)
    category: Mapped[Optional[str]] = mapped_column(String(50))
    schema: Mapped[Optional[dict]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(10), default="active")


class AgentToolBinding(Base):
    """Which tools each agent can use."""
    __tablename__ = "agent_tool_bindings"

    agent_id: Mapped[str] = mapped_column(String(26), primary_key=True)
    tool_id: Mapped[str] = mapped_column(String(26), primary_key=True)


class WorkspaceOperationDraft(Base, TimestampMixin):
    """Drafted mutation to a workspace's operating runtime.

    This is the staging area between natural-language workspace chat/API
    requests and durable runtime changes. Callers patch ``current_state`` and
    only apply after validation plus explicit user confirmation.
    """
    __tablename__ = "workspace_operation_drafts"
    __table_args__ = (
        Index("ix_ws_operation_drafts_workspace_status", "workspace_id", "status"),
        Index("ix_ws_operation_drafts_entity_workspace", "entity_id", "workspace_id"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    created_by_user_id: Mapped[Optional[str]] = mapped_column(String(26))
    source_event_id: Mapped[Optional[str]] = mapped_column(String(100))
    # The chat conversation that drafted it, written by the host (never from
    # patches). Tasks the draft materializes carry it as Task.conversation_id.
    origin_conversation_id: Mapped[Optional[str]] = mapped_column(String(26))
    # Who staged it (``ChangeOrigin.as_json()``): source, actor, client and
    # context. ``origin_conversation_id`` is kept one more release for readers
    # that have not moved to ``origin.context.conversation_id``.
    origin: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    base_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False,
        default=WorkspaceOperationDraftStatus.OPEN.value,
        server_default=WorkspaceOperationDraftStatus.OPEN.value,
    )
    current_state: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    # The live state the draft started from (at ``base_revision``). When the
    # Workspace changes before apply, the draft is merged onto the new state
    # field by field instead of being thrown away. Older drafts have none.
    base_state: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    patches: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    validation: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    diff: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    applied_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    discarded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class WorkspaceWorkBatch(Base, TimestampMixin):
    """A cohort of tasks that should complete before Strategist reviews again."""
    __tablename__ = "workspace_work_batches"
    __table_args__ = (
        Index("ix_ws_work_batches_workspace_status", "workspace_id", "status"),
        Index("ix_ws_work_batches_entity_workspace", "entity_id", "workspace_id"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    created_by_user_id: Mapped[Optional[str]] = mapped_column(String(26))
    source_draft_id: Mapped[Optional[str]] = mapped_column(String(26))
    source_kind: Mapped[Optional[str]] = mapped_column(String(50))
    summary: Mapped[Optional[str]] = mapped_column(String)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    task_ids: Mapped[list] = mapped_column(JSONB, nullable=False, server_default="[]")
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class WorkspaceActivity(Base, TimestampMixin):
    """Activity log entry for a workspace."""
    __tablename__ = "workspace_activities"
    __table_args__ = (
        Index("ix_ws_activity_workspace", "workspace_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    summary: Mapped[str] = mapped_column(String, nullable=False)
    details: Mapped[Optional[dict]] = mapped_column(JSONB)
    user_id: Mapped[Optional[str]] = mapped_column(String(26))
    agent_id: Mapped[Optional[str]] = mapped_column(String(26))
