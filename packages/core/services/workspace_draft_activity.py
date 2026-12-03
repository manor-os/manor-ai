"""What a Workspace Architect turn is doing, for a page that follows it.

A turn the person sends streams its steps over the request that sent it. A
turn that runs elsewhere (the build after Create, a turn recovered by a
worker, a page reloaded mid-turn) has no such request, so the page saw "…"
for as long as the build took: fifteen minutes on 2026-11-19 while one
designer hung. Each step of every turn is appended to the turn's Runtime
event stream instead, and the draft read returns them while the turn runs.

A step is the lead's tool call (``name``, ``ok`` once it returns, a small
``summary``) or a part designer's (``part`` set): designers run at once, so
the read keeps one row per part with what it is doing now.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# The turn request's key naming the run its steps are appended to.
ACTIVITY_RUN_KEY = "activity_run"
_EVENT = "activity"
# What a step's summary may carry from a lead tool's result.
_SUMMARY_KEYS = ("service_key", "goal_key", "rule_key", "automation_key", "agent_id", "agent_name", "role",
                 "channel_type", "p0", "p1", "ready")
_READ_TIMEOUT_SECONDS = 1.0
_CLOSE_TIMEOUT_SECONDS = 2.0


def activity_run_id(draft_id: str, run: str) -> str:
    return f"workspace-draft:{draft_id}:{run}"


def tool_event_summary(result: str) -> tuple[bool, dict[str, Any]]:
    """Whether a lead tool call succeeded, and the little of its result a person sees."""
    ok, summary = True, {}
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        return ok, summary
    if not isinstance(parsed, dict):
        return ok, summary
    ok = bool(parsed.get("ok", True))
    summary = {key: parsed[key] for key in _SUMMARY_KEYS if key in parsed}
    if not ok:
        summary["error"] = parsed.get("error", "tool error")
    return ok, summary


class TurnActivity:
    """Appends a turn's steps to its event stream, in order, without ever holding the turn up."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self._step = 0
        self._open: dict[str, int] = {}
        self._queue: Optional[asyncio.Queue] = None
        self._writer: Optional[asyncio.Task] = None

    def tool_start(self, name: str, _args: Any = None) -> None:
        self._step += 1
        self._open[name] = self._step
        self._put({"step": self._step, "name": name})

    def tool_end(self, name: str, result: str, *_rest: Any) -> None:
        ok, summary = tool_event_summary(result)
        self._put({"step": self._open.pop(name, self._step), "name": name, "ok": ok, "summary": summary})

    def designer(self, event: dict[str, Any]) -> None:
        self._step += 1
        self._put({"step": self._step, **event})

    def _put(self, event: dict[str, Any]) -> None:
        try:
            if self._queue is None:
                self._queue = asyncio.Queue()
                self._writer = asyncio.get_running_loop().create_task(self._write(self._queue))
            self._queue.put_nowait(event)
        except RuntimeError:  # no running loop: nobody to follow along
            return

    async def _write(self, queue: asyncio.Queue) -> None:
        from packages.core.services.runtime_event_stream import append_runtime_sse_event

        while True:
            event = await queue.get()
            try:
                payload = json.dumps(event, ensure_ascii=False, default=str)
                await append_runtime_sse_event(self.run_id, f"event: {_EVENT}\ndata: {payload}\n\n")
            except Exception:  # noqa: BLE001 - following along must never stop the turn
                logger.debug("could not append Architect activity to %s", self.run_id, exc_info=True)
            finally:
                queue.task_done()

    async def close(self) -> None:
        if self._writer is None or self._queue is None:
            return
        with contextlib.suppress(Exception):  # a slow store loses the last steps, never the turn
            await asyncio.wait_for(self._queue.join(), timeout=_CLOSE_TIMEOUT_SECONDS)
        self._writer.cancel()
        await asyncio.gather(self._writer, return_exceptions=True)


def with_activity(record: Callable[..., None], forward: Optional[Callable[..., Any]]) -> Callable[..., None]:
    """A tool callback that records the step, then calls the caller's own one (if any) as the loop would."""

    def callback(name: str, value: Any, *rest: Any) -> None:
        record(name, value, *rest)
        if forward is None:
            return
        try:
            forward(name, value, *rest)
        except TypeError:
            forward(name, value)

    return callback


async def read_activity(run_id: str) -> list[dict[str, Any]]:
    """The steps of a run so far, one row per lead step and one per part designer."""
    from packages.core.config import get_settings
    from packages.core.services.runtime_event_stream import parse_sse_frame, read_runtime_sse_events

    try:
        async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
            frames = await read_runtime_sse_events(
                run_id, block_ms=None, count=get_settings().RUNTIME_EVENT_STREAM_MAX_EVENTS)
    except Exception:  # noqa: BLE001 - a page without the steps still shows the build going
        logger.debug("could not read Architect activity of %s", run_id, exc_info=True)
        return []
    rows: dict[Any, dict[str, Any]] = {}
    for _, frame in frames:
        event, payload = parse_sse_frame(frame)
        try:
            step = json.loads(payload) if event == _EVENT else None
        except ValueError:
            step = None
        if not isinstance(step, dict):
            continue
        if step.get("part"):
            # A part's row is what its designer does now, in the place it started.
            key = ("part", step["part"])
            rows[key] = {**step, "step": rows[key]["step"]} if key in rows else dict(step)
        else:
            key = ("step", step.get("step"))
            rows[key] = {**rows.get(key, {}), **step}
    return sorted(rows.values(), key=lambda row: row.get("step") or 0)

