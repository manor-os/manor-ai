"""The GitHub repository a Workspace deploys from, and each commit deployed.

``workspace_repositories`` keeps, per Workspace, the repository, branch and
folder it deploys from, who linked it (deploys run with that person's
rights), the newest commit GitHub announced, when its push signal last
arrived, and the webhook Manor added on GitHub (or why it could not). ``workspace_repository_deploys`` keeps
each deploy: the commit, what it held, each step, and the server and
Blueprint versions it made.

Revision ID: 20261130_01
Revises: 20261128_04
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from packages.core.migrations.helpers import table_exists

revision: str = "20261130_01"
down_revision: Union[str, None] = "20261128_04"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not table_exists("workspace_repositories"):
        op.create_table(
            "workspace_repositories",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("repo", sa.String(160), nullable=False),
            sa.Column("branch", sa.String(200), nullable=False, server_default=""),
            sa.Column("path", sa.String(300), nullable=False, server_default=""),
            sa.Column("linked_by", sa.String(26), nullable=False),
            sa.Column("auto", sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column("last_seen_sha", sa.String(40)),
            sa.Column("last_signal_at", sa.DateTime(timezone=True)),
            sa.Column("hook_id", sa.String(30)),
            sa.Column("hook_problem", sa.String(40)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("uq_workspace_repositories_workspace", "workspace_repositories", ["workspace_id"],
                        unique=True)
    if not table_exists("workspace_repository_deploys"):
        op.create_table(
            "workspace_repository_deploys",
            sa.Column("id", sa.String(26), primary_key=True),
            sa.Column("entity_id", sa.String(26), nullable=False),
            sa.Column("workspace_id", sa.String(26), nullable=False),
            sa.Column("repo", sa.String(160), nullable=False),
            sa.Column("branch", sa.String(200), nullable=False, server_default=""),
            sa.Column("path", sa.String(300), nullable=False, server_default=""),
            sa.Column("sha", sa.String(40), nullable=False),
            sa.Column("trigger", sa.String(20), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("commit", postgresql.JSONB(none_as_null=True)),
            sa.Column("found", postgresql.JSONB(none_as_null=True)),
            sa.Column("steps", postgresql.JSONB, nullable=False, server_default="[]"),
            sa.Column("error", sa.Text),
            sa.Column("error_code", sa.String(60)),
            sa.Column("build_id", sa.String(26)),
            sa.Column("server_version", sa.Integer),
            sa.Column("blueprint_version", sa.String(64)),
            sa.Column("requested_by", sa.String(26)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True)),
            sa.Column("finished_at", sa.DateTime(timezone=True)),
        )
        op.create_index("ix_workspace_repository_deploys_workspace_created", "workspace_repository_deploys",
                        ["workspace_id", "created_at"])


def downgrade() -> None:
    if table_exists("workspace_repository_deploys"):
        op.drop_table("workspace_repository_deploys")
    if table_exists("workspace_repositories"):
        op.drop_table("workspace_repositories")
