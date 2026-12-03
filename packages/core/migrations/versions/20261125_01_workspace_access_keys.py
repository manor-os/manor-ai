"""An access token may be limited to one Workspace.

``personal_access_tokens.workspace_id`` set: the token reaches only that
Workspace's routes (a deploy key for CI). Null: every Workspace its user can
reach, as before.

Revision ID: 20261125_01
Revises: 20261124_01
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from packages.core.migrations.helpers import add_column_if_not_exists, drop_column_if_exists

revision: str = "20261125_01"
down_revision: Union[str, None] = "20261124_01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    add_column_if_not_exists("personal_access_tokens", sa.Column("workspace_id", sa.String(26), nullable=True))


def downgrade() -> None:
    drop_column_if_exists("personal_access_tokens", "workspace_id")
