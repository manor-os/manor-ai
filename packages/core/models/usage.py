"""Token usage log model + tool-call log model.

These two append-only tables are the source of truth for per-call
observability. ``TokenUsageLog`` rolls up LLM token spend; ``ToolCallLog``
records every tool execution (timing, success, error). Both are indexed
on ``(entity_id, workspace_id, created_at)`` so admin slicers can group
by workspace cheaply.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    BigInteger, Boolean, DateTime, Index, Integer, JSON, Numeric, String, Text, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, generate_ulid


class TokenUsageLog(Base):
    """Append-only log of LLM token consumption per request."""
    __tablename__ = "token_usage_logs"
    __table_args__ = (
        Index("ix_token_usage_entity", "entity_id", "created_at"),
        Index("ix_token_usage_agent", "entity_id", "agent_id"),
        Index("ix_token_usage_workspace", "entity_id", "workspace_id", "created_at"),
        Index("ix_token_usage_source_created", "source", "created_at"),
        Index("ix_token_usage_operation", "operation_id"),
        Index(
            "ix_token_usage_media_job", "media_job_id",
            postgresql_where=text("media_job_id IS NOT NULL"),
        ),
        Index(
            "ix_token_usage_task", "task_id",
            postgresql_where=text("task_id IS NOT NULL"),
        ),
        Index(
            "ix_token_usage_run_step", "workflow_run_id", "step_id",
            postgresql_where=text("workflow_run_id IS NOT NULL"),
        ),
        Index(
            "ix_token_usage_test_run", "test_run_id",
            postgresql_where=text("test_run_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[Optional[str]] = mapped_column(String(26))
    agent_id: Mapped[Optional[str]] = mapped_column(String(26))
    user_id: Mapped[Optional[str]] = mapped_column(String(26))
    conversation_id: Mapped[Optional[str]] = mapped_column(String(26))
    model: Mapped[Optional[str]] = mapped_column(String(100))
    provider: Mapped[Optional[str]] = mapped_column(String(50))
    """Resolved provider name (anthropic / openai / google / novita / ...).
    Captured from the model-id prefix at log time so fallback routing
    is visible in slice-by-provider reports."""
    prompt_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    completion_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    total_tokens: Mapped[int] = mapped_column(Integer, server_default="0")
    cache_read_tokens: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    """Tokens served from the prompt cache (billed at ~10% of normal
    input). A non-zero value means the cache hit on this request."""
    cache_creation_tokens: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False)
    """Tokens written to the prompt cache (billed at ~125% of normal
    input on the default 5-min TTL). Non-zero only on the *first*
    request that primes a new cache key."""
    context_breakdown: Mapped[Optional[Any]] = mapped_column(JSON)
    """Heuristic prompt-source attribution emitted by the agentic loop.

    Keys include system_tokens, history_tokens, file_tokens,
    tool_schema_tokens, tool_result_tokens, and user_input_tokens. This is
    diagnostic only; provider-reported token totals remain authoritative.
    """
    cost_usd: Mapped[Optional[float]] = mapped_column(Numeric(10, 6))
    duration_ms: Mapped[Optional[int]] = mapped_column(BigInteger)
    rounds: Mapped[Optional[int]] = mapped_column(Integer)
    """Number of LLM calls the agentic loop made for this logical request
    (``AgenticResult.rounds``). Chat-only for now — other sources leave
    this null rather than a fabricated 0."""
    source: Mapped[Optional[str]] = mapped_column(String(50))
    billing_mode: Mapped[Optional[str]] = mapped_column(String(20))
    """Billing route for the call: platform / byok / mixed."""
    operation_id: Mapped[Optional[str]] = mapped_column(String(100))
    """The run that made the call: a Workflow run id or an External Agent run id.
    A media job's own id is ``credit_usage_logs.media_job_id``. Matches
    ``credit_usage_logs.operation_id`` so a BYOK row (no credit row) can still
    be tied back to its run."""
    media_job_id: Mapped[Optional[str]] = mapped_column(String(26))
    """The media job (video) a BYOK row records; ``None`` for every other call."""
    task_id: Mapped[Optional[str]] = mapped_column(String(26))
    """The Task whose execution made the call; ``None`` outside Task work."""
    workflow_run_id: Mapped[Optional[str]] = mapped_column(String(26))
    """The Workflow run whose execution made the call (from the execution scope); never ``operation_id``."""
    step_id: Mapped[Optional[str]] = mapped_column(String(100))
    """The run's step; a parallel sub-step keeps its ``{step}_sub_N`` id."""
    test_run_id: Mapped[Optional[str]] = mapped_column(String(26))
    """The test run (C) the call belongs to; ``None`` for live work."""
    api_key_source: Mapped[Optional[str]] = mapped_column(String(30))
    """Credential source used for the call: platform / byok / legacy."""
    pricing_source: Mapped[Optional[str]] = mapped_column(String(50))
    """LLM rows: the route the call took (openrouter, official, vercel, legacy;
    byok or platform when only the credential source is known; byok_unpriced
    for a BYOK call nothing prices; "" only on rows written before 2026-11-20).
    Media and direct rows:
    the price basis (official_tokens, catalog_per_image, estimated, unpriced,
    …; ``direct`` for a direct charge), or NULL when the caller's ``Price``
    has no basis. The credit row's own pricing_source is always a basis or NULL."""
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ToolCallLog(Base):
    """Append-only log of every tool execution.

    Sibling to ``TokenUsageLog``. Same dimensions (entity/workspace/agent
    /user/conversation) so a single admin query can stitch together
    "what did this agent spend money on AND what did it call". Written
    fire-and-forget from ``chat_logger.schedule_tool_call_log``.
    """
    __tablename__ = "tool_call_logs"
    __table_args__ = (
        Index("ix_tool_call_entity_created", "entity_id", "created_at"),
        Index("ix_tool_call_workspace", "entity_id", "workspace_id", "created_at"),
        Index("ix_tool_call_tool_name", "entity_id", "tool_name", "created_at"),
        Index("ix_tool_call_source_created", "source", "created_at"),
        Index("ix_tool_call_outcome", "outcome", "created_at"),
        Index(
            "ix_tool_call_run_step", "workflow_run_id", "step_id", "created_at",
            postgresql_where=text("workflow_run_id IS NOT NULL"),
        ),
        Index("ix_tool_call_task", "task_id", "created_at", postgresql_where=text("task_id IS NOT NULL")),
        Index("ix_tool_call_test_run", "test_run_id", postgresql_where=text("test_run_id IS NOT NULL")),
    )

    id: Mapped[str] = mapped_column(String(26), primary_key=True, default=generate_ulid)
    entity_id: Mapped[str] = mapped_column(String(26), nullable=False)
    workspace_id: Mapped[Optional[str]] = mapped_column(String(26))
    agent_id: Mapped[Optional[str]] = mapped_column(String(26))
    user_id: Mapped[Optional[str]] = mapped_column(String(26))
    conversation_id: Mapped[Optional[str]] = mapped_column(String(26))
    tool_name: Mapped[str] = mapped_column(String(120), nullable=False)
    source: Mapped[Optional[str]] = mapped_column(String(50))
    round_num: Mapped[Optional[int]] = mapped_column(Integer)
    duration_ms: Mapped[Optional[int]] = mapped_column(BigInteger)
    result_chars: Mapped[Optional[int]] = mapped_column(Integer)
    success: Mapped[bool] = mapped_column(Boolean, server_default="true", nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(String(20), server_default="success", nullable=False)
    """"success" | "error" | "empty_result" — additive detail on top of
    the ``success``/``error`` pair (kept for the shipped /tools/usage
    success/error split). Distinguishes a real tool failure from
    search_tools legitimately finding nothing, which the boolean alone
    cannot: both look like "not an error" today."""
    tool_args: Mapped[Optional[Any]] = mapped_column(JSON)
    workflow_run_id: Mapped[Optional[str]] = mapped_column(String(26))
    step_id: Mapped[Optional[str]] = mapped_column(String(100))
    task_id: Mapped[Optional[str]] = mapped_column(String(26))
    test_run_id: Mapped[Optional[str]] = mapped_column(String(26))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
