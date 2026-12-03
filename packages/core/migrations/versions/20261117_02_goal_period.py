"""Recurring Goals: a Goal's target can restart every calendar period."""
import sqlalchemy as sa

from packages.core.migrations.helpers import add_column_if_not_exists, column_exists
from alembic import op

revision = "20261117_02"
down_revision = "20261117_01"
branch_labels = None
depends_on = None


def upgrade():
    add_column_if_not_exists("goals", sa.Column("period", sa.String(16), nullable=True))


def downgrade():
    if column_exists("goals", "period"):
        op.drop_column("goals", "period")
