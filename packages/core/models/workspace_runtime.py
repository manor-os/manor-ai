"""A Workspace's own runtime: today, a database only it can use.

``WorkspaceRuntime`` is the platform's record of where a Workspace's own
data lives and which structure version it is on. The business tables
themselves are not here: they live in the Workspace's own schema in the
Workspace data database, reached with that Workspace's own database roles
(see ``services/workspace_database.py``).
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, generate_ulid


class WorkspaceRuntime(Base, TimestampMixin):
    """At most one per Workspace."""

    __tablename__ = "workspace_runtimes"
    __table_args__ = (
        Index("uq_workspace_runtimes_workspace", "workspace_id", unique=True),
        Index("ix_workspace_runtimes_entity", "entity_id"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)

    # 1 = own database. Higher levels (own service, own server) reuse this row.
    level: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # provisioning | ready | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="provisioning")
    status_detail: Mapped[Optional[str]] = mapped_column(Text)

    schema_name: Mapped[str] = mapped_column(String(63), nullable=False)
    # Number of the newest structure change applied; 0 = none yet.
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Raised to give the Workspace's database roles new passwords.
    credential_rotation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # The release of the Workspace's own service that calls go to; NULL = no service.
    service_version: Mapped[Optional[int]] = mapped_column(Integer)
    # The container running it now: {sandbox_id, workdir, version}; NULL = asleep.
    # none_as_null: "asleep" must be SQL NULL, not a JSON null, or IS NULL never matches it.
    service_instance: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    # Set while one caller starts a container, so others wait instead of starting more.
    service_starting_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Set on a rehearsal copy: the Workspace whose data it copies. A copy lives
    # minutes; one left behind is removed by the nightly sweep.
    rehearsal_of: Mapped[Optional[str]] = mapped_column(String(26))


class WorkspaceServiceRelease(Base):
    """One deployed version of a Workspace's own service. Never changed afterwards."""

    __tablename__ = "workspace_service_releases"
    __table_args__ = (
        Index("uq_workspace_service_releases_version", "workspace_id", "version", unique=True),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)

    version: Mapped[int] = mapped_column(Integer, nullable=False)
    spec: Mapped[dict] = mapped_column(JSONB, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text)

    created_by: Mapped[Optional[str]] = mapped_column(String(26))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WorkspaceRehearsal(Base):
    """One rehearsal of a change on a copy of a Workspace's data, and what it found."""

    __tablename__ = "workspace_rehearsals"
    __table_args__ = (
        Index("ix_workspace_rehearsals_workspace_started", "workspace_id", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    # what was rehearsed: structure_change | service_release
    cause: Mapped[str] = mapped_column(String(40), nullable=False)
    passed: Mapped[bool] = mapped_column(nullable=False, default=False)
    # True when the rows were copied; False: rehearsed on the structure alone.
    with_data: Mapped[bool] = mapped_column(nullable=False, default=False)
    steps: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    requested_by: Mapped[Optional[str]] = mapped_column(String(26))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class WorkspaceServiceLog(Base):
    """One line a Workspace's service logged: a request, printed output, an error.

    Brought back with the call that produced it, so it outlives the container.
    Kept ``SERVICE_LOG_RETENTION`` (services/workspace_service_runner.py).
    """

    __tablename__ = "workspace_service_logs"
    __table_args__ = (
        Index("ix_workspace_service_logs_workspace_at", "workspace_id", "at"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    version: Mapped[Optional[int]] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    endpoint: Mapped[Optional[str]] = mapped_column(String(60))
    status: Mapped[Optional[int]] = mapped_column(Integer)
    duration_ms: Mapped[Optional[float]] = mapped_column(Float)
    run: Mapped[Optional[str]] = mapped_column(String(80))
    text: Mapped[Optional[str]] = mapped_column(Text)


class WorkspaceRuntimeMigration(Base):
    """One structure change applied to a Workspace's database, with its way back."""

    __tablename__ = "workspace_runtime_migrations"
    __table_args__ = (
        Index("uq_workspace_runtime_migrations_version", "workspace_id", "version", unique=True),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)

    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    up_sql: Mapped[str] = mapped_column(Text, nullable=False)
    down_sql: Mapped[str] = mapped_column(Text, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)

    applied_by: Mapped[Optional[str]] = mapped_column(String(26))
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WorkspaceServerBuild(Base):
    """One build of a Workspace's independent code server: a source in, an image out.

    ``source`` says where the code came from (``{"kind": "github", "repo",
    "ref", "sha"}`` or ``{"kind": "project", "project_id", "name"}``); the build
    runs on a build machine (services/workspace_server_builds.py) and leaves the
    image it made, or why it did not.
    """

    __tablename__ = "workspace_server_builds"
    __table_args__ = (
        Index("ix_workspace_server_builds_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    source: Mapped[dict] = mapped_column(JSONB, nullable=False)
    dockerfile: Mapped[str] = mapped_column(String(300), nullable=False, default="Dockerfile")
    # queued | fetching | building | pushing | succeeded | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    image: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    error: Mapped[Optional[str]] = mapped_column(Text)
    error_code: Mapped[Optional[str]] = mapped_column(String(60))
    refused: Mapped[Optional[list]] = mapped_column(JSONB(none_as_null=True))
    log_tail: Mapped[Optional[str]] = mapped_column(Text)
    generated_dockerfile: Mapped[Optional[str]] = mapped_column(Text)
    # How it is to be released and what came of it (a deploy's or a Blueprint's), or None:
    # {"settings": {...}, "auto": bool, "env": [names], "outcome": {...}}.
    release_plan: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    requested_by: Mapped[Optional[str]] = mapped_column(String(26))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class WorkspaceServer(Base):
    """A Workspace's independent code server: the release in use, where it runs, its environment.

    One row per Workspace that has released a server. ``instance`` is the
    running container (``{"base_url", "server_id", "version"}``) or null while
    it sleeps. Environment values are kept encrypted (``credential_ref``, via
    the credential service); ``env_names`` only lists them.
    """

    __tablename__ = "workspace_servers"
    __table_args__ = (
        Index("uq_workspace_servers_workspace", "workspace_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    version: Mapped[Optional[int]] = mapped_column(Integer)
    instance: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    env_names: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    credential_ref: Mapped[Optional[str]] = mapped_column(Text)
    credential_scheme: Mapped[Optional[str]] = mapped_column(String(40))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class WorkspaceServerRelease(Base):
    """One released version of a Workspace's independent server. Never changed afterwards."""

    __tablename__ = "workspace_server_releases"
    __table_args__ = (
        Index("uq_workspace_server_releases_version", "workspace_id", "version", unique=True),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    build_id: Mapped[str] = mapped_column(String(26), nullable=False)
    image: Mapped[str] = mapped_column(String(300), nullable=False)
    # How it runs: {"port", "health_path", "migrate_command", "outbound", "scenarios", "memory", "cpus"}
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_by: Mapped[Optional[str]] = mapped_column(String(26))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )



class WorkspaceRepository(Base):
    """The GitHub repository a Workspace deploys from: each commit GitHub says was pushed to its branch is deployed.

    At most one per Workspace. ``branch`` empty means the repository's default
    branch; ``path`` is the folder the Workspace lives in ("" for the whole
    repository). Deploys run as ``linked_by``, with that person's rights.
    """

    __tablename__ = "workspace_repositories"
    __table_args__ = (
        Index("uq_workspace_repositories_workspace", "workspace_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    repo: Mapped[str] = mapped_column(String(160), nullable=False)
    branch: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    path: Mapped[str] = mapped_column(String(300), nullable=False, default="", server_default="")
    linked_by: Mapped[str] = mapped_column(String(26), nullable=False)
    # Deploy each commit GitHub says was pushed; off = only when someone asks.
    auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # The newest commit GitHub announced (or a deploy read), and when GitHub last sent a signed signal.
    last_seen_sha: Mapped[Optional[str]] = mapped_column(String(40))
    last_signal_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # The webhook Manor added on GitHub for this link (its id there), or why it could not
    # (``github_not_connected``, ``not_admin``, ``repository_archived``, ``address_not_public``,
    # ``github_unreachable``): then a person adds it, where one can.
    hook_id: Mapped[Optional[str]] = mapped_column(String(30))
    hook_problem: Mapped[Optional[str]] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WorkspaceRepositoryDeploy(Base):
    """One commit deployed to a Workspace (or a return to an earlier one): what it found, each step, the outcome.

    ``steps`` is ``[{"key", "status", "detail"?}]`` with key ``read`` | ``build``
    | ``server`` | ``publish`` | ``update`` | ``switch`` and status ``pending``
    | ``running`` | ``done`` | ``skipped`` | ``failed``.
    """

    __tablename__ = "workspace_repository_deploys"
    __table_args__ = (
        Index("ix_workspace_repository_deploys_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(26), nullable=False)
    repo: Mapped[str] = mapped_column(String(160), nullable=False)
    branch: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    path: Mapped[str] = mapped_column(String(300), nullable=False, default="", server_default="")
    sha: Mapped[str] = mapped_column(String(40), nullable=False)
    # link | push | manual | rollback
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)
    # queued | running | deployed | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    commit: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    # What the commit holds: {"blueprint": {"kind", "path"}, "server": {"how", "settings_path"?}}
    found: Mapped[Optional[dict]] = mapped_column(JSONB(none_as_null=True))
    steps: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    error: Mapped[Optional[str]] = mapped_column(Text)
    error_code: Mapped[Optional[str]] = mapped_column(String(60))
    build_id: Mapped[Optional[str]] = mapped_column(String(26))
    server_version: Mapped[Optional[int]] = mapped_column(Integer)
    blueprint_version: Mapped[Optional[str]] = mapped_column(String(64))
    requested_by: Mapped[Optional[str]] = mapped_column(String(26))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
