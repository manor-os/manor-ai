"""The Workspace change log: what changed, from what, and who asked.

automation_revisions gains operation/before/after/source/actor_client/
draft_id/reverts_change_id/context/summary, a newest-first index per
Workspace and two partial lookup indexes. Rows that predate it keep NULLs.
workspace_id is backfilled from each target row that has a home Workspace.
workspace_operation_drafts gains origin; drafts that recorded their chat get
origin.context.conversation_id.

Revision ID: 20261123_02
Revises: 20261123_03
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from packages.core.migrations.helpers import (
    add_column_if_not_exists, column_exists, drop_column_if_exists, table_exists,
)


revision = "20261123_02"
down_revision = "20261123_03"
branch_labels = None
depends_on = None

_TABLE = "automation_revisions"
_COLUMNS = (
    ("operation", sa.String(10)),
    ("before", postgresql.JSONB()),
    ("after", postgresql.JSONB()),
    ("source", sa.String(20)),
    ("actor_client", sa.String(160)),
    ("draft_id", sa.String(26)),
    ("reverts_change_id", sa.String(26)),
    ("context", postgresql.JSONB()),
    ("summary", sa.String(300)),
)
# packages/core/revisions.py TARGET_KIND_BY_TABLE
_TARGET_TABLES = {
    "scheduled_jobs": "scheduled_job",
    "agent_initiatives": "agent_initiative",
    "workflow_bindings": "workflow_binding",
    "workflow_definitions": "workflow_definition",
    "goals": "goal",
    "agents": "agent",
    "skills": "skill",
}
_INDEXES = (
    ("ix_automation_revisions_ws_created", "(workspace_id, created_at, id)", ""),
    ("ix_automation_revisions_draft", "(draft_id)", " WHERE draft_id IS NOT NULL"),
    ("ix_automation_revisions_reverts", "(reverts_change_id)", " WHERE reverts_change_id IS NOT NULL"),
)


def upgrade() -> None:
    if table_exists(_TABLE):
        for name, column_type in _COLUMNS:
            add_column_if_not_exists(_TABLE, sa.Column(name, column_type, nullable=True))
        for table, kind in _TARGET_TABLES.items():
            if not (table_exists(table) and column_exists(table, "workspace_id")):
                continue
            op.execute(sa.text(f"""
                UPDATE {_TABLE} AS r SET workspace_id = t.workspace_id
                FROM {table} AS t
                WHERE r.target_kind = :kind AND r.target_id = t.id
                  AND r.workspace_id IS NULL AND t.workspace_id IS NOT NULL
            """).bindparams(kind=kind))
        # After the backfill, so its updates do not maintain the new indexes.
        for name, columns, where in _INDEXES:
            op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {name} ON {_TABLE} {columns}{where}"))
    if table_exists("workspace_operation_drafts"):
        add_column_if_not_exists(
            "workspace_operation_drafts", sa.Column("origin", postgresql.JSONB(), nullable=True),
        )
        if column_exists("workspace_operation_drafts", "origin_conversation_id"):
            op.execute(sa.text("""
                UPDATE workspace_operation_drafts
                SET origin = jsonb_build_object(
                    'context', jsonb_build_object('conversation_id', origin_conversation_id))
                WHERE origin IS NULL AND origin_conversation_id IS NOT NULL
            """))


def downgrade() -> None:
    if table_exists("workspace_operation_drafts"):
        drop_column_if_exists("workspace_operation_drafts", "origin")
    if table_exists(_TABLE):
        for name, _columns, _where in _INDEXES:
            op.execute(sa.text(f"DROP INDEX IF EXISTS {name}"))
        for name, _type in reversed(_COLUMNS):
            drop_column_if_exists(_TABLE, name)
