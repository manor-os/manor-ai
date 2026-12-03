"""Require explicit room AI sharing and retain failed Apple revocations briefly."""
from alembic import op
import sqlalchemy as sa

revision = "20261201_01"
down_revision = "20261130_02"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("chat_room_messages", sa.Column("ai_context_allowed", sa.Boolean(), nullable=False, server_default=sa.false()))
    # A frozen pre-upgrade run cannot be resumed under the new history policy.
    # Retire its wait instead of leaving members with an unfulfillable approval.
    op.execute("""
        UPDATE chat_room_tool_approvals SET status = 'invalidated', finished_at = now()
        WHERE status IN ('pending', 'approved') AND run_id IN (
            SELECT id FROM chat_room_agent_runs WHERE status IN ('pending', 'running', 'waiting_approval')
        )
    """)
    op.execute("""
        UPDATE chat_room_agent_runs SET status = 'interrupted', error_code = 'scope_changed',
            completed_at = now(), checkpoint = NULL
        WHERE status IN ('pending', 'running', 'waiting_approval')
    """)


def downgrade():
    op.drop_column("chat_room_messages", "ai_context_allowed")
