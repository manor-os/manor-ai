"""What a site serves, and who may open it.

``sites.target`` is ``files`` (a published snapshot, every site so far) or
``workspace_server`` (requests passed to the Workspace's independent server).
``sites.access`` is ``public`` (every site so far) or ``members`` (signed-in
people who may read its Workspace, or its company when it has none).

Revision ID: 20261128_03
Revises: 20261128_02
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from packages.core.migrations.helpers import column_exists

revision: str = "20261128_03"
down_revision: Union[str, None] = "20261128_02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not column_exists("sites", "target"):
        op.add_column("sites", sa.Column("target", sa.String(24), nullable=False, server_default="files"))
    if not column_exists("sites", "access"):
        op.add_column("sites", sa.Column("access", sa.String(16), nullable=False, server_default="public"))


def downgrade() -> None:
    if column_exists("sites", "access"):
        op.drop_column("sites", "access")
    if column_exists("sites", "target"):
        op.drop_column("sites", "target")
