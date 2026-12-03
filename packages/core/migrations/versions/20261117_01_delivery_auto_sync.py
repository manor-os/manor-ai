"""Durable, authorized following of delivered Workspace configurations."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from packages.core.migrations.helpers import add_column_if_not_exists, column_exists, table_exists

revision = "20261117_01"
down_revision = "20261116_01"
branch_labels = None
depends_on = None


def upgrade():
    existing_policy = column_exists("client_workspace_deliveries", "auto_sync")
    add_column_if_not_exists("client_workspace_deliveries", sa.Column(
        "auto_sync", postgresql.JSONB(), nullable=False, server_default="{}",
    ))
    # Trial maintenance already authorizes configuration updates. This does
    # not grant ongoing maintenance after acceptance to historical customers.
    if not existing_policy:
        op.execute("""UPDATE client_workspace_deliveries
            SET auto_sync = '{"enabled": true, "consented": false, "state": "idle"}'::jsonb
            WHERE phase IN ('trial', 'awaiting_acceptance')
            AND status IN ('delivered', 'needs_setup')""")
    if table_exists("delivery_sync_updates"):
        return
    op.create_table(
        "delivery_sync_updates",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column("delivery_id", sa.String(26), nullable=False),
        sa.Column("trigger_id", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("source_version", sa.String(64)),
        sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("delivery_version", sa.String(64)),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("delivery_id", "trigger_id", name="uq_delivery_sync_trigger"),
    )
    op.create_index("ix_delivery_sync_due", "delivery_sync_updates", ["next_attempt_at"])
    op.create_index("ix_delivery_sync_delivery", "delivery_sync_updates", ["delivery_id", "created_at"])


def downgrade():
    if table_exists("delivery_sync_updates"):
        op.drop_table("delivery_sync_updates")
    if column_exists("client_workspace_deliveries", "auto_sync"):
        op.drop_column("client_workspace_deliveries", "auto_sync")
