"""Structured logging for every LLM chat request lifecycle.

Logs a structured JSON line at each phase:
  - chat.request   — incoming request with user/entity/agent context
  - chat.context    — resolved prompt, tools, history
  - chat.llm_call   — each LLM API call (round N)
  - chat.tool_exec  — each tool execution
  - chat.complete   — final result with usage/timing
  - chat.error      — any failure

All log entries share a `trace_id` for correlation.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from packages.core.services.run_capture import schedule_tool_capture
from packages.core.services.sensitive_data import (
    sanitize_approval_credentials,
    sanitize_sensitive_payload,
)

logger = logging.getLogger("manor.chat")

# A loop's rows default to its billing source ("chat", "workflow", "skill", ...);
# these are the sources a host sets explicitly.
DELEGATION_TOOL_CALL_SOURCE = "delegation"
"""``tool_call_logs.source`` for rows written from a delegated child Agent."""

WORKFLOW_TOOL_STEP_SOURCE = "workflow_tool"
"""``tool_call_logs.source`` for a workflow ``tool`` step (no agent loop)."""

TASK_TOOL_CALL_SOURCE = "task"
"""``tool_call_logs.source`` for a Task agent loop's calls."""


@dataclass(frozen=True)
class ToolCallLogTarget:
    """Who a loop's tool calls belong to; the run, step and Task come from the execution scope."""

    entity_id: str
    source: str
    workspace_id: str | None = None
    agent_id: str | None = None
    user_id: str | None = None
    conversation_id: str | None = None


_TOOL_ARG_PREVIEW_CHARS = 200


def safe_tool_args(tool_args: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop internal context kwargs and truncate large values for storage."""
    if not tool_args:
        return None
    sanitized_args = sanitize_sensitive_payload(
        sanitize_approval_credentials(tool_args)
    )
    if not isinstance(sanitized_args, dict):
        return None
    safe: dict[str, Any] = {}
    for key, value in sanitized_args.items():
        if str(key).startswith("_"):
            continue  # skip internal context keys
        rendered = str(value)
        safe[key] = (
            rendered[:_TOOL_ARG_PREVIEW_CHARS]
            if len(rendered) > _TOOL_ARG_PREVIEW_CHARS
            else value
        )
    return safe


def schedule_tool_call_log(
    *,
    entity_id: str,
    tool_name: str,
    source: str,
    round_num: int | None,
    duration_ms: int,
    result_chars: int,
    success: bool,
    error: str | None,
    workspace_id: str | None = None,
    agent_id: str | None = None,
    user_id: str | None = None,
    conversation_id: str | None = None,
    tool_args: dict[str, Any] | None = None,
    outcome: str = "success",
) -> str:
    """Append one row to ``tool_call_logs``, fire-and-forget, and return its id.

    The single writer for the table. Agent loops reach it through
    ``schedule_loop_tool_call_log`` when a call ends (live or restored), and a
    workflow ``tool`` step calls that too. Best-effort by construction: it
    must never slow or fail its caller.
    """
    from packages.core.execution_scope import current_scope
    from packages.core.models.base import generate_ulid

    # Taken now: the write runs later, after the step may have ended.
    scope = current_scope()
    row_id = generate_ulid()
    snap = {
        "id": row_id,
        "workflow_run_id": scope.workflow_run_id,
        "step_id": scope.step_id,
        "task_id": scope.task_id,
        "test_run_id": scope.test_run_id,
        "entity_id": entity_id,
        "workspace_id": workspace_id,
        "agent_id": agent_id,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "tool_name": tool_name,
        "round_num": round_num,
        "duration_ms": duration_ms,
        "result_chars": result_chars,
        "success": success,
        "error": error,
        "tool_args": tool_args,
        "source": source,
        "outcome": outcome,
    }

    async def _write():
        from packages.core.database import async_session
        from packages.core.services.usage_service import record_tool_call
        async with async_session() as db:
            await record_tool_call(db, **snap)
            await db.commit()

    from packages.core.ai.llm_client import fire_and_forget
    fire_and_forget(_write, label="tool_call_log persist")
    return row_id


def schedule_loop_tool_call_log(
    target: ToolCallLogTarget,
    *,
    name: str,
    result: Any,
    duration_ms: float,
    args: dict[str, Any] | None,
    round_num: int | None,
) -> str:
    """The one writer every agent loop calls when a tool call ends (live or restored from a park)."""
    from packages.core.ai.runtime.streams import runtime_tool_call_error, runtime_tool_call_outcome

    text = result if isinstance(result, str) else ("" if result is None else str(result))
    error = runtime_tool_call_error(result)
    row_id = schedule_tool_call_log(
        entity_id=target.entity_id,
        workspace_id=target.workspace_id,
        agent_id=target.agent_id,
        user_id=target.user_id,
        conversation_id=target.conversation_id,
        tool_name=name,
        round_num=round_num,
        duration_ms=int(duration_ms or 0),
        result_chars=len(text),
        success=error is None,
        error=error,
        tool_args=safe_tool_args(args),
        source=target.source,
        outcome=runtime_tool_call_outcome(name, result),
    )
    schedule_tool_capture(
        target.entity_id, row_id, name=name, args=args, result=result, workspace_id=target.workspace_id,
    )
    return row_id


@dataclass
class ChatTrace:
    """Tracks a single chat request through its lifecycle."""

    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    entity_id: str | None = None
    user_id: str | None = None
    agent_id: str | None = None
    workspace_id: str | None = None
    conversation_id: str | None = None
    started_at: float = field(default_factory=time.time)

    # Turn preparation timing: wall time between consecutive ``mark`` calls,
    # logged once as ``chat.phases`` right before the first LLM call.
    phase_ms: dict[str, int] = field(default_factory=dict)
    _phase_at: float = field(default_factory=time.monotonic, repr=False)
    _started_mono: float = field(default_factory=time.monotonic, repr=False)
    _phases_logged: bool = field(default=False, repr=False)
    # Event-loop stall probe: a phase that awaits nothing but still takes
    # seconds is synchronous work blocking every coroutine in the process.
    _lag_task: Any = field(default=None, repr=False)
    loop_blocked_ms: int = 0
    loop_max_lag_ms: int = 0

    # Accumulated during the request
    tool_names_loaded: list[str] = field(default_factory=list)
    tool_calls_made: list[str] = field(default_factory=list)
    llm_rounds: int = 0
    total_usage: dict[str, Any] = field(default_factory=dict)

    def _base(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "entity_id": self.entity_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "workspace_id": self.workspace_id,
            "conversation_id": self.conversation_id,
        }

    # ── Timing ──

    def mark(self, phase: str) -> None:
        now = time.monotonic()
        self.phase_ms[phase] = self.phase_ms.get(phase, 0) + int((now - self._phase_at) * 1000)
        self._phase_at = now

    def start_loop_probe(
        self,
        *,
        interval: float = 0.05,
        report_ms: int = 250,
        max_seconds: float = 600.0,
    ) -> None:
        if self._lag_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def probe() -> None:
            deadline = loop.time() + max_seconds
            while loop.time() < deadline:
                before = loop.time()
                await asyncio.sleep(interval)
                lag_ms = int((loop.time() - before - interval) * 1000)
                if lag_ms < 20:
                    continue
                self.loop_blocked_ms += lag_ms
                self.loop_max_lag_ms = max(self.loop_max_lag_ms, lag_ms)
                if lag_ms >= report_ms:
                    logger.warning(
                        "chat.loop_blocked trace_id=%s lag_ms=%d after_phase=%s",
                        self.trace_id, lag_ms, next(reversed(self.phase_ms), "request"),
                    )

        self._lag_task = loop.create_task(probe())

    def stop_loop_probe(self) -> None:
        if self._lag_task is not None:
            self._lag_task.cancel()
            self._lag_task = None

    def log_phases(self, label: str = "prepare") -> None:
        if self._phases_logged:
            return
        self._phases_logged = True
        logger.info(
            "chat.phases %s",
            {
                **self._base(),
                "phase": label,
                "total_ms": int((time.monotonic() - self._started_mono) * 1000),
                "phases_ms": dict(self.phase_ms),
                "loop_blocked_ms": self.loop_blocked_ms,
                "loop_max_lag_ms": self.loop_max_lag_ms,
            },
        )

    # ── Lifecycle events ──

    def log_request(
        self, message_preview, has_files: bool = False,
    ) -> None:
        # ``message_preview`` may be a plain str or a multimodal content
        # array (list of {type, text, image_url}) when the user attached
        # images. Coerce to a short string for telemetry, and auto-set
        # has_files when image blocks are present.
        if isinstance(message_preview, list):
            text_bits: list[str] = []
            image_count = 0
            for part in message_preview:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "image_url":
                    image_count += 1
                else:
                    text_bits.append(str(part.get("text") or ""))
            preview = " ".join(text_bits)[:200]
            if image_count:
                preview = f"{preview} [+{image_count} image(s)]".strip()
                has_files = True
        else:
            preview = (message_preview or "")[:200]

        logger.info(
            "chat.request %s",
            {
                **self._base(),
                "phase": "request",
                "message_preview": preview,
                "has_files": has_files,
            },
        )

    def log_context(
        self,
        *,
        agent_name: str | None = None,
        user_name: str | None = None,
        entity_name: str | None = None,
        tool_count: int = 0,
        tool_names: list[str] | None = None,
        history_count: int = 0,
        prompt_length: int = 0,
        agent_files_loaded: dict[str, str] | None = None,
        prompt_source: str | None = None,
        model: str | None = None,
        user_timezone: str | None = None,
    ) -> None:
        self.tool_names_loaded = tool_names or []
        logger.info(
            "chat.context %s",
            {
                **self._base(),
                "phase": "context",
                "agent_name": agent_name,
                "user_name": user_name,
                "entity_name": entity_name,
                "model": model,
                "user_timezone": user_timezone,
                "tool_count": tool_count,
                "tool_names": self.tool_names_loaded,
                "history_messages": history_count,
                "system_prompt_chars": prompt_length,
                "prompt_source": prompt_source,
                "agent_files_loaded": agent_files_loaded,
            },
        )

    def log_llm_call(
        self,
        *,
        round_num: int,
        model: str | None = None,
        message_count: int = 0,
        tool_count: int = 0,
        duration_ms: float = 0,
        usage: dict[str, Any] | None = None,
        finish_reason: str | None = None,
        tool_calls: list[str] | None = None,
    ) -> None:
        self.llm_rounds = round_num
        logger.info(
            "chat.llm_call %s",
            {
                **self._base(),
                "phase": "llm_call",
                "round": round_num,
                "model": model,
                "message_count": message_count,
                "tool_count": tool_count,
                "duration_ms": round(duration_ms, 1),
                "usage": usage or {},
                "finish_reason": finish_reason,
                "tool_calls_requested": tool_calls or [],
            },
        )

    def log_tool_exec(
        self,
        *,
        round_num: int,
        tool_name: str,
        duration_ms: float = 0,
        result_length: int = 0,
        result_preview: str | None = None,
        success: bool = True,
        error: str | None = None,
        tool_args: dict[str, Any] | None = None,
        outcome: str = "success",
    ) -> None:
        self.tool_calls_made.append(tool_name)
        level = logging.INFO if success else logging.WARNING
        extra: dict[str, Any] = {}
        # Capture skill name for invoke_skill calls
        if tool_name == "invoke_skill" and tool_args:
            extra["skill_name"] = tool_args.get("skill", "")
        # Include args (truncate large values for readability)
        safe_args = safe_tool_args(tool_args)
        if safe_args is not None:
            extra["tool_args"] = safe_args
        logger.log(
            level,
            "chat.tool_exec %s",
            {
                **self._base(),
                "phase": "tool_exec",
                "round": round_num,
                "tool_name": tool_name,
                "duration_ms": round(duration_ms, 1),
                "result_chars": result_length,
                "result_preview": (result_preview or "")[:300] if result_preview else None,
                "success": success,
                "error": error,
                **extra,
            },
        )

        # The row in ``tool_call_logs`` is written by the agent loop itself
        # (``schedule_loop_tool_call_log``); this keeps the structured log line.

    def log_complete(self, *, result: Any = None) -> None:
        self.stop_loop_probe()
        elapsed_ms = (time.time() - self.started_at) * 1000
        logger.info(
            "chat.complete %s",
            {
                **self._base(),
                "phase": "complete",
                "elapsed_ms": round(elapsed_ms, 1),
                "loop_blocked_ms": self.loop_blocked_ms,
                "loop_max_lag_ms": self.loop_max_lag_ms,
                "rounds": self.llm_rounds,
                "tools_loaded": len(self.tool_names_loaded),
                "tool_calls_made": self.tool_calls_made,
                "total_tool_calls": len(self.tool_calls_made),
                "usage": self.total_usage,
                "stop_reason": getattr(result, "stop_reason", None),
                "response_chars": len(getattr(result, "content", "") or ""),
            },
        )

    def log_error(self, error: str, *, phase: str = "unknown") -> None:
        self.stop_loop_probe()
        elapsed_ms = (time.time() - self.started_at) * 1000
        logger.error(
            "chat.error %s",
            {
                **self._base(),
                "phase": phase,
                "elapsed_ms": round(elapsed_ms, 1),
                "error": error,
            },
        )
