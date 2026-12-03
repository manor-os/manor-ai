"""Builds of a Workspace's independent code server.

``workspace_server_builds`` keeps one row per build: where the code came from
(a GitHub repository at a commit, or a Manor code project), how far it got,
the image it made or why it did not, and the end of its log.

Revision ID: 20261128_01
Revises: 20261127_01
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from packages.core.migrations.helpers import table_exists

revision: str = "20261128_01"
down_revision: Union[str, None] = "20261127_01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not table_exists("workspace_server_builds"):
        op.create_table(
            "workspace_server_builds",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("source", postgresql.JSONB, nullable=False),
            sa.Column("dockerfile", sa.String(300), nullable=False, server_default="Dockerfile"),
            sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
            sa.Column("image", postgresql.JSONB(none_as_null=True)),
            sa.Column("error", sa.Text),
            sa.Column("error_code", sa.String(60)),
            sa.Column("refused", postgresql.JSONB(none_as_null=True)),
            sa.Column("log_tail", sa.Text),
            sa.Column("generated_dockerfile", sa.Text),
            sa.Column("requested_by", sa.String(26)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True)),
            sa.Column("finished_at", sa.DateTime(timezone=True)),
        )
        op.create_index(
            "ix_workspace_server_builds_workspace_created", "workspace_server_builds", ["workspace_id", "created_at"],
        )


def downgrade() -> None:
    if table_exists("workspace_server_builds"):
        op.drop_index("ix_workspace_server_builds_workspace_created", table_name="workspace_server_builds")
        op.drop_table("workspace_server_builds")
