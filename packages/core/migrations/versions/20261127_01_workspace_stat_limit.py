"""A Workspace Stat may carry the limit its value must stay within.

``workspace_stats.value_limit`` is ``{"at_least": n}`` or ``{"at_most": n}`` (null
when the Stat has none): a cost ceiling, a revision-rate ceiling, a completion
floor. Readers say whether the current value keeps it; a Blueprint carries it.

Revision ID: 20261127_01
Revises: 20261125_01
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from packages.core.migrations.helpers import add_column_if_not_exists, drop_column_if_exists

revision: str = "20261127_01"
down_revision: Union[str, None] = "20261125_01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    add_column_if_not_exists("workspace_stats", sa.Column("value_limit", postgresql.JSONB, nullable=True))


def downgrade() -> None:
    drop_column_if_exists("workspace_stats", "value_limit")
