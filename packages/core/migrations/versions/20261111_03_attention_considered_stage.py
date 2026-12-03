"""Attention items remember which stage a review was woken for.

Revision ID: 20261111_03
Revises: 20261111_02
"""
from alembic import op
import sqlalchemy as sa

from packages.core.migrations.helpers import add_column_if_not_exists, column_exists

revision = "20261111_03"
down_revision = "20261111_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_not_exists("attention_items", sa.Column("considered_stage", sa.Integer(), nullable=True))
    add_column_if_not_exists("attention_items", sa.Column("considered_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for column in ("considered_at", "considered_stage"):
        if column_exists("attention_items", column):
            op.drop_column("attention_items", column)
