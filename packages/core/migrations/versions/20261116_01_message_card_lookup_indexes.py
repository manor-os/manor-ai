"""Let the Workspace list find open decision cards without reading every message.

The open-card count's filter is opaque to the planner: it estimated nearly
every message matched, so it scanned all messages and their metadata (TOAST
included) even with ``ix_messages_open_cards`` present, about 0.75 s per
Workspace list in production. An index on the condition itself gives ANALYZE
statistics for it, and the query filters with ``IS TRUE`` so the planner uses
them. The pending request_input question lookup filtered metadata with bound
JSON keys and no index; it gets a partial index on its literal key.

ANALYZE runs here because a new expression index has no statistics until it
does, and the planner would keep its old estimate until autovacuum analyzes.

Revision ID: 20261116_01
Revises: 20261111_05
"""

from alembic import op
import sqlalchemy as sa

from packages.core.migrations.helpers import table_exists


revision = "20261116_01"
down_revision = "20261111_03"
branch_labels = None
depends_on = None


_OPEN_CARD_INDEX = "ix_messages_open_card_flag"
_QUESTION_INDEX = "ix_messages_runtime_input_questions"
# Frozen copies of packages.core.models.task.MESSAGE_OPEN_CARD_CONDITION,
# MESSAGE_RUNTIME_INPUT_REQUEST_ID and MESSAGE_RUNTIME_INPUT_QUESTION_CONDITION.
_OPEN_CARD_CONDITION = (
    "((messages.resolved_at IS NULL AND (messages.pending_action ->> 'kind') IS NOT NULL)"
    " OR jsonb_path_exists(messages.metadata,"
    " '$.hitl_requests[*] ? (exists(@.id) && (!exists(@.resolved) || @.resolved == false))'::jsonpath))"
)
_RUNTIME_INPUT_REQUEST_ID = "(messages.metadata ->> 'runtime_input_request_id')"
_RUNTIME_INPUT_QUESTION_CONDITION = "((messages.metadata ->> 'runtime_input_role') = 'question')"


def _invalid_index(name: str) -> bool:
    result = op.get_bind().execute(sa.text("""
        SELECT NOT index_state.indisvalid
        FROM pg_catalog.pg_index AS index_state
        JOIN pg_catalog.pg_class AS index_relation
          ON index_relation.oid = index_state.indexrelid
        JOIN pg_catalog.pg_namespace AS index_namespace
          ON index_namespace.oid = index_relation.relnamespace
        WHERE index_relation.relname = :index_name
          AND index_namespace.nspname = current_schema()
    """), {"index_name": name})
    return result.scalar_one_or_none() is True


def upgrade() -> None:
    if not table_exists("messages"):
        return
    with op.get_context().autocommit_block():
        for name in (_OPEN_CARD_INDEX, _QUESTION_INDEX):
            if _invalid_index(name):
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
        op.execute(sa.text(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_OPEN_CARD_INDEX} "
            f"ON messages (({_OPEN_CARD_CONDITION}))"
        ))
        op.execute(sa.text(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_QUESTION_INDEX} "
            f"ON messages ({_RUNTIME_INPUT_REQUEST_ID}) WHERE {_RUNTIME_INPUT_QUESTION_CONDITION}"
        ))
        op.execute(sa.text("ANALYZE messages"))


def downgrade() -> None:
    if not table_exists("messages"):
        return
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_QUESTION_INDEX}"))
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_OPEN_CARD_INDEX}"))
