"""Record the provider subject explicitly confirmed with a Manor second factor."""
from alembic import op
import sqlalchemy as sa

revision = "20261130_02"
down_revision = "20261130_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("oauth_accounts", sa.Column("mfa_confirmed_subject", sa.String(255)))


def downgrade():
    op.drop_column("oauth_accounts", "mfa_confirmed_subject")
