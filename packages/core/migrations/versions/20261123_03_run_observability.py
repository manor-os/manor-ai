"""Tie public usage, tool calls and runs together for run observability.

Revision ID: 20261123_03
Revises: 20261117_02
"""
from alembic import op

revision = "20261123_03"
down_revision = "20261117_02"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("tool_call_logs", "workflow_run_id", "VARCHAR(26)"),
    ("tool_call_logs", "step_id", "VARCHAR(100)"),
    ("tool_call_logs", "task_id", "VARCHAR(26)"),
    ("tool_call_logs", "test_run_id", "VARCHAR(26)"),
    ("token_usage_logs", "workflow_run_id", "VARCHAR(26)"),
    ("token_usage_logs", "step_id", "VARCHAR(100)"),
    ("token_usage_logs", "test_run_id", "VARCHAR(26)"),
    ("workflow_runs", "usage_summary", "JSONB"),
    ("workflow_runs", "capture_expires_at", "TIMESTAMPTZ"),
    ("workflow_runs", "execution_mode", "VARCHAR(16) NOT NULL DEFAULT 'live'"),
    ("workflow_runs", "test_run_id", "VARCHAR(26)"),
    ("webhook_endpoints", "workspace_ids", "VARCHAR(26)[] NOT NULL DEFAULT '{}'"),
)
_INDEXES = (
    ("ix_tool_call_run_step", "tool_call_logs",
     "(workflow_run_id, step_id, created_at) WHERE workflow_run_id IS NOT NULL"),
    ("ix_tool_call_task", "tool_call_logs", "(task_id, created_at) WHERE task_id IS NOT NULL"),
    ("ix_tool_call_test_run", "tool_call_logs", "(test_run_id) WHERE test_run_id IS NOT NULL"),
    ("ix_token_usage_run_step", "token_usage_logs",
     "(workflow_run_id, step_id) WHERE workflow_run_id IS NOT NULL"),
    ("ix_token_usage_test_run", "token_usage_logs", "(test_run_id) WHERE test_run_id IS NOT NULL"),
    ("ix_workflow_runs_workspace_created", "workflow_runs", "(workspace_id, created_at, id)"),
    ("ix_workflow_runs_capture_due", "workflow_runs",
     "(capture_expires_at) WHERE capture_expires_at IS NOT NULL"),
    ("ix_workflow_runs_test_run", "workflow_runs", "(test_run_id) WHERE test_run_id IS NOT NULL"),
)


def upgrade() -> None:
    for table, column, ddl in _COLUMNS:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}")
    for name, table, definition in _INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} {definition}")


def downgrade() -> None:
    for name, _table, _definition in reversed(_INDEXES):
        op.execute(f"DROP INDEX IF EXISTS {name}")
    for table, column, _ddl in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")
