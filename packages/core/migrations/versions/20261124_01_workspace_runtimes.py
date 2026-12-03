"""A Workspace's own runtime: its database, the structure changes that ran, its service releases.

``workspace_runtimes`` holds one row per Workspace that has its own database
(schema name, structure version). ``workspace_runtime_migrations`` keeps each
applied structure change with the statements that undo it. The Workspace's
business tables are not in this database's public schema.

Revision ID: 20261124_01
Revises: 20261123_02
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from packages.core.migrations.helpers import table_exists

revision: str = "20261124_01"
down_revision: Union[str, None] = "20261123_02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not table_exists("workspace_runtimes"):
        op.create_table(
            "workspace_runtimes",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("level", sa.Integer, nullable=False, server_default="1"),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("status_detail", sa.Text),
            sa.Column("schema_name", sa.String(63), nullable=False),
            sa.Column("schema_version", sa.Integer, nullable=False, server_default="0"),
            sa.Column("credential_rotation", sa.Integer, nullable=False, server_default="0"),
            sa.Column("service_version", sa.Integer),
            sa.Column("service_instance", postgresql.JSONB),
            sa.Column("service_starting_at", sa.DateTime(timezone=True)),
            sa.Column("rehearsal_of", sa.String(26)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True)),
        )
        op.create_index("uq_workspace_runtimes_workspace", "workspace_runtimes", ["workspace_id"], unique=True)
        op.create_index("ix_workspace_runtimes_entity", "workspace_runtimes", ["entity_id"])
    if not table_exists("workspace_runtime_migrations"):
        op.create_table(
            "workspace_runtime_migrations",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("version", sa.Integer, nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("up_sql", sa.Text, nullable=False),
            sa.Column("down_sql", sa.Text, nullable=False),
            sa.Column("checksum", sa.String(64), nullable=False),
            sa.Column("applied_by", sa.String(26)),
            sa.Column("applied_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index(
            "uq_workspace_runtime_migrations_version",
            "workspace_runtime_migrations",
            ["workspace_id", "version"],
            unique=True,
        )

    if not table_exists("workspace_service_releases"):
        op.create_table(
            "workspace_service_releases",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("version", sa.Integer, nullable=False),
            sa.Column("spec", postgresql.JSONB, nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("note", sa.Text),
            sa.Column("created_by", sa.String(26)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index(
            "uq_workspace_service_releases_version",
            "workspace_service_releases",
            ["workspace_id", "version"],
            unique=True,
        )
    if not table_exists("workspace_service_logs"):
        op.create_table(
            "workspace_service_logs",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("version", sa.Integer),
            sa.Column("at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("event", sa.String(40), nullable=False),
            sa.Column("endpoint", sa.String(60)),
            sa.Column("status", sa.Integer),
            sa.Column("duration_ms", sa.Float),
            sa.Column("run", sa.String(80)),
            sa.Column("text", sa.Text),
        )
        op.create_index("ix_workspace_service_logs_workspace_at", "workspace_service_logs", ["workspace_id", "at"])
    if not table_exists("workspace_rehearsals"):
        op.create_table(
            "workspace_rehearsals",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("cause", sa.String(40), nullable=False),
            sa.Column("passed", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("with_data", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("steps", postgresql.JSONB, nullable=False, server_default="[]"),
            sa.Column("requested_by", sa.String(26)),
            sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True)),
        )
        op.create_index(
            "ix_workspace_rehearsals_workspace_started", "workspace_rehearsals", ["workspace_id", "started_at"],
        )


def downgrade() -> None:
    if table_exists("workspace_rehearsals"):
        op.drop_table("workspace_rehearsals")
    if table_exists("workspace_service_logs"):
        op.drop_table("workspace_service_logs")
    if table_exists("workspace_service_releases"):
        op.drop_table("workspace_service_releases")
    if table_exists("workspace_runtime_migrations"):
        op.drop_table("workspace_runtime_migrations")
    if table_exists("workspace_runtimes"):
        op.drop_table("workspace_runtimes")
