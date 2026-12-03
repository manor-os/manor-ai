"""A Workspace's independent server: the release in use and the releases made.

``workspace_servers`` keeps, per Workspace, the version in use, where it runs
and its environment (values encrypted through the credential service, names
listed). ``workspace_server_releases`` keeps each released version: the build
and image, and how it runs.

Revision ID: 20261128_02
Revises: 20261128_01
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from packages.core.migrations.helpers import table_exists

revision: str = "20261128_02"
down_revision: Union[str, None] = "20261128_01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not table_exists("workspace_servers"):
        op.create_table(
            "workspace_servers",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("version", sa.Integer),
            sa.Column("instance", postgresql.JSONB(none_as_null=True)),
            sa.Column("env_names", postgresql.JSONB, nullable=False, server_default="[]"),
            sa.Column("credential_ref", sa.Text),
            sa.Column("credential_scheme", sa.String(40)),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("uq_workspace_servers_workspace", "workspace_servers", ["workspace_id"], unique=True)
    if not table_exists("workspace_server_releases"):
        op.create_table(
            "workspace_server_releases",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("version", sa.Integer, nullable=False),
            sa.Column("build_id", sa.String(26), nullable=False),
            sa.Column("image", sa.String(300), nullable=False),
            sa.Column("settings", postgresql.JSONB, nullable=False),
            sa.Column("note", sa.Text),
            sa.Column("created_by", sa.String(26)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("uq_workspace_server_releases_version", "workspace_server_releases",
                        ["workspace_id", "version"], unique=True)


def downgrade() -> None:
    if table_exists("workspace_server_releases"):
        op.drop_index("uq_workspace_server_releases_version", table_name="workspace_server_releases")
        op.drop_table("workspace_server_releases")
    if table_exists("workspace_servers"):
        op.drop_index("uq_workspace_servers_workspace", table_name="workspace_servers")
        op.drop_table("workspace_servers")
