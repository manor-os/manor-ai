"""A durable turn that parks and resumes keeps one reply across its streams.

Staging 11-20: a Workspace turn delegated to Claude (files came back), parked
on a second delegation, and the second one's sandbox failed. The resumed
stream started from an empty reply, so the final save kept only the last
segment: the first delegation's tool call and file cards were gone and the
reply read "Sorry, the request failed".
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from packages.core.ai.agentic_loop import AgenticResult
from packages.core.ai.runtime import ChatSurface
from packages.core.ai.runtime.output_policy import PUBLIC_PARTIAL_RESULT_MESSAGE, PUBLIC_REQUEST_FAILURE_MESSAGE
from packages.core.services import chat_service
from packages.core.services.chat_service import stream_chat_response

pytestmark = pytest.mark.asyncio

FIRST = {"brief": "make the csv and chart"}
SECOND = {"brief": "write the summary"}


def _context():
    async def fake_context(*_args, **_kwargs):
        return "system", [], [], SimpleNamespace(
            workspace_id=None, task_id=None, runtime_envelope=None,
            tool_profile=None, allowed_tool_names=None, user=None, entity=None,
        )
    return fake_context


async def _first_segment(**kwargs):
    """Delegates once (files come back), says so, then parks on a second delegation."""
    kwargs["on_tool_start"]("delegate_to_external_agent", FIRST)
    kwargs["on_tool_end"]("delegate_to_external_agent", '{"files": ["coffee-sales.csv"]}', 900, FIRST)
    await kwargs["stream_handler"](
        "text_delta", {"content": "The data and chart are done; the summary comes next."},
    )
    kwargs["on_tool_start"]("delegate_to_external_agent", SECOND)
    return AgenticResult(
        content="", messages=[], usage={}, rounds=2,
        tool_calls_made=["delegate_to_external_agent", "delegate_to_external_agent"],
        stop_reason="waiting_resource", control={},
    )


async def _failed_resume(**kwargs):
    """The queue answered the parked call with a sandbox failure; the summary came back empty."""
    kwargs["on_tool_end"]("delegate_to_external_agent", '{"status": "error", "error": "sandbox_allocation_failed"}', 0, SECOND)
    return AgenticResult(
        content="", messages=[], usage={}, rounds=3,
        tool_calls_made=["delegate_to_external_agent", "delegate_to_external_agent"],
        stop_reason="error", error="sandbox_allocation_failed",
    )


async def _attachments(tool_results, **_kwargs):
    return [{"name": "coffee-sales.csv"}] if any(
        "coffee-sales.csv" in str(item.get("result") or "") for item in tool_results
    ) else []


async def _stream(loop, saves, *, checkpoint=None, prior=None):
    async def fake_save(**kwargs):
        saves.append(kwargs)
        return "msg_1"

    with (
        patch("packages.core.services.chat_service.resolve_runtime_chat_context", new=_context()),
        patch("packages.core.services.chat_service.runtime_execute_chat_agent_loop", new=loop),
        patch("packages.core.services.chat_service.save_or_update_assistant_stream_message", new=fake_save),
        patch("packages.core.services.chat_service.runtime_persist_chat_stream_runtime_events", new=AsyncMock()),
        patch("packages.core.services.chat_service.chat_turn_attachments", new=_attachments),
        patch("packages.core.services.chat_service._runtime_run_started_at_ms", new=AsyncMock(return_value=None)),
        patch("packages.core.services.chat_service._resumed_reply_state", new=AsyncMock(return_value=prior or ([], [], [], ""))),
        patch("packages.core.services.runtime_run_service.persist_runtime_run_suspension", new=AsyncMock(return_value=SimpleNamespace())),
        patch("packages.core.services.runtime_run_service.project_runtime_run_status", new=AsyncMock(
            return_value={"status": "waiting_resource", "status_reason": "sandbox_queued", "queue": None},
        )),
        patch("packages.core.cache._get_redis", new=AsyncMock(return_value=None)),
    ):
        async for _raw in stream_chat_response(
            "make the analysis", "conv_1", entity_id="ent_1", user_id="user_1", agent_id=None,
            assistant_message_id="msg_1", persist_messages=True, runtime_surface=ChatSurface.GLOBAL_OWNER_CHAT,
            runtime_run_id="run_1", runtime_checkpoint=checkpoint,
        ):
            pass
        pending = list(chat_service._SNAPSHOT_PUBLISH_TASKS)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def _steps(meta):
    return [step for block in meta.get("assistant_blocks") or () if block.get("type") == "process"
            for step in block.get("steps") or ()]


@pytest.mark.parametrize(("restart_call", "nested_events"), [
    (False, False), (True, False), (True, True),
], ids=["stored-result", "restarted-call", "nested-restarted-call"])
async def test_a_parked_turn_saves_what_it_showed_and_the_resume_continues_it(restart_call, nested_events, db_session):
    def callbacks(kwargs):
        if not nested_events:
            return kwargs
        from packages.core.ai.runtime.streams import runtime_tool_stream_sink_var

        sink = runtime_tool_stream_sink_var.get()
        assert sink is not None
        return {**kwargs, "on_tool_start": sink.emit_tool_start,
                "on_tool_end": lambda name, result, duration, args: sink.emit_tool_end(
                    name, result, duration_ms=duration, args=args,
                )}

    async def initial_segment(**kwargs):
        return await _first_segment(**callbacks(kwargs))

    parked_saves: list[dict] = []
    await _stream(initial_segment, parked_saves)
    parked = parked_saves[-1]
    # The park itself writes the reply: tool calls and steps, not only text.
    assert [call["name"] for call in parked["tool_calls"]] == ["delegate_to_external_agent"] * 2
    assert [step["status"] for step in _steps(parked["meta"])] == ["success", "running"]

    resumed_saves: list[dict] = []
    prior = (parked["tool_calls"], parked["meta"]["assistant_blocks"], [], parked["content"])

    async def resumed_segment(**kwargs):
        kwargs = callbacks(kwargs)
        if restart_call:
            kwargs["on_tool_start"]("delegate_to_external_agent", SECOND)
        return await _failed_resume(**kwargs)

    await _stream(resumed_segment, resumed_saves, checkpoint={"messages": [{"role": "user", "content": "x"}]}, prior=prior)
    final = resumed_saves[-1]

    # Both delegations, the first one's file and both steps survive the resume.
    assert len(final["tool_calls"]) == 2 and final["tool_calls"][1]["status"] == "error"
    assert final["attachments"] == [{"name": "coffee-sales.csv"}]
    assert [step["status"] for step in _steps(final["meta"])] == ["success", "error"]
    # The reply says part of it finished instead of only "the request failed".
    assert final["content"] == PUBLIC_PARTIAL_RESULT_MESSAGE


@pytest.mark.parametrize("restart_call", [False, True])
async def test_a_fresh_identical_call_after_the_resumed_call_stays_distinct(restart_call, db_session):
    parked_saves: list[dict] = []
    await _stream(_first_segment, parked_saves)
    parked = parked_saves[-1]
    prior = (parked["tool_calls"], parked["meta"]["assistant_blocks"], [], parked["content"])

    async def resumed_segment(**kwargs):
        if restart_call:
            kwargs["on_tool_start"]("delegate_to_external_agent", SECOND)
        kwargs["on_tool_end"]("delegate_to_external_agent", '{"result": "done"}', 40, SECOND)
        kwargs["on_tool_start"]("delegate_to_external_agent", SECOND)
        kwargs["on_tool_end"]("delegate_to_external_agent", '{"result": "done"}', 40, SECOND)
        return AgenticResult(content="Done.", messages=[], usage={}, rounds=4,
                             tool_calls_made=["delegate_to_external_agent"] * 3)

    saves: list[dict] = []
    await _stream(resumed_segment, saves, checkpoint={"messages": [{"role": "user", "content": "x"}]}, prior=prior)
    final = saves[-1]
    assert [call["status"] for call in final["tool_calls"]] == ["success"] * 3
    assert [step["status"] for step in _steps(final["meta"])] == ["success"] * 3
    assert final["attachments"] == [{"name": "coffee-sales.csv"}]


async def test_a_failed_turn_without_files_keeps_the_generic_failure(db_session):
    saves: list[dict] = []
    await _stream(_failed_resume, saves, checkpoint={"messages": [{"role": "user", "content": "x"}]})
    assert saves[-1]["content"] == PUBLIC_REQUEST_FAILURE_MESSAGE
    assert not saves[-1]["attachments"]


async def test_saved_reply_state_is_loaded_only_for_its_conversation(db_session):
    from packages.core.models.base import generate_ulid
    from packages.core.models.task import Conversation
    from packages.core.models.user import Entity

    entity_id, conversation_id = generate_ulid(), generate_ulid()
    db_session.add(Entity(id=entity_id, name="Parked reply test"))
    db_session.add(Conversation(id=conversation_id, entity_id=entity_id))
    await db_session.commit()
    calls = [{"name": "delegate_to_external_agent", "arguments": FIRST,
              "status": "success", "result": '{"files": ["coffee-sales.csv"]}'}]
    blocks = [{"id": "blk_text_1", "type": "text", "phase": "progress", "text": "Files ready."}]
    events = [{"run_id": "child_1", "status": "completed"}]
    message_id = await chat_service.save_or_update_assistant_stream_message(
        conversation_id=conversation_id, entity_id=entity_id, workspace_id=None, agent_id=None,
        content="Files ready.", tool_calls=calls,
        meta={"assistant_blocks": blocks, "sub_agent_events": events, "stream_status": "streaming"},
    )
    assert message_id
    assert await chat_service._resumed_reply_state(conversation_id, message_id) == (
        calls, blocks, events, "Files ready.",
    )
    assert await chat_service._resumed_reply_state(generate_ulid(), message_id) == ([], [], [], "")
