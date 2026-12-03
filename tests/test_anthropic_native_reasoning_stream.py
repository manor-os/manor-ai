"""A native Anthropic call keeps streaming while Claude reasons, through a relay too.

Claude Opus 5.5 reasons on every request. Without ``display: "summarized"``
the Messages stream sends only keep-alive pings while it thinks, so a long
think read as a stalled stream; and a call nobody watched was one buffered
request, which a relay behind Cloudflare cuts after 100 s.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from packages.core.ai import llm_client

SUMMARIZED = {"type": "adaptive", "display": "summarized"}


def test_models_that_always_reason_are_asked_for_their_reasoning_summary() -> None:
    for model in ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"):
        assert llm_client._anthropic_thinking(model) == SUMMARIZED
    # Models that reason only when asked keep their default: nothing is turned on.
    for model in ("claude-opus-4-8", "claude-opus-4-7", "claude-sonnet-4-6", "claude-haiku-4-5"):
        assert llm_client._anthropic_thinking(model) is None


@pytest.mark.asyncio
async def test_a_long_think_streams_through_a_short_idle_deadline(monkeypatch) -> None:
    thinking = [
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": f"step {i}. "}}
        for i in range(6)
    ]
    events = [
        {"type": "message_start", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 5}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        *thinking,
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "640"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}},
        {"type": "message_stop"},
    ]
    sent: dict = {}

    class Response:
        def raise_for_status(self) -> None:
            pass

        async def aiter_lines(self):
            for event in events:
                if event in thinking:
                    await asyncio.sleep(0.03)
                yield "event: " + event["type"]
                yield "data: " + json.dumps(event)
                yield ""

    class Client:
        @asynccontextmanager
        async def stream(self, _method, url, **kwargs):
            sent.update(url=url, json=kwargs["json"])
            yield Response()

    monkeypatch.setenv("LLM_STREAM_FIRST_TOKEN_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setenv("LLM_STREAM_IDLE_TIMEOUT_SECONDS", "0.1")
    monkeypatch.delenv("LLM_STREAM_TRANSPORT", raising=False)
    monkeypatch.setattr(llm_client, "get_llm_client", AsyncMock(return_value=Client()))
    monkeypatch.setattr(llm_client, "_record_llm_call", lambda **_kwargs: None)

    content, tool_calls, _usage = await llm_client._anthropic_messages_completion(
        api_key="sk-ant-test-key-1234567890", base_url="https://api.anthropic.com/v1",
        model="anthropic/claude-opus-5.5", messages=[{"role": "user", "content": "a(40)?"}],
        temperature=0, max_tokens=8000,
    )

    # Nobody watches the tokens, and the call still streams, asking for the summary.
    assert sent["url"].endswith("/messages") and sent["json"]["stream"] is True
    assert sent["json"]["thinking"] == SUMMARIZED
    # 0.18 s of streamed reasoning is progress, not a stall under a 0.1 s idle limit.
    assert content == "640" and tool_calls is None
