"""How a server build is to be released, and what came of it.

``workspace_server_builds.release_plan``: ``{"settings": {...}, "auto": bool,
"env": [names], "outcome": {...}}``. ``settings`` are the release settings a
release of this build starts from (a deploy's, or a Blueprint's); ``auto``
releases it as soon as it succeeds (a one-command deploy); ``env`` names the
environment variables it expects; ``outcome`` is what that release did.
Null for a plain build.

Revision ID: 20261128_04
Revises: 20261128_03
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from packages.core.migrations.helpers import column_exists

revision: str = "20261128_04"
down_revision: Union[str, None] = "20261128_03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not column_exists("workspace_server_builds", "release_plan"):
        op.add_column("workspace_server_builds", sa.Column("release_plan", postgresql.JSONB(none_as_null=True)))


def downgrade() -> None:
    if column_exists("workspace_server_builds", "release_plan"):
        op.drop_column("workspace_server_builds", "release_plan")
