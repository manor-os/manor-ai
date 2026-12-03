"""A card a run puts in front of a person reads in that person's language.

The card is made at run time from the Flow's text, what code steps built and
what agents wrote, often in different languages; it is translated as it is
made and each viewer reads their own version.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from apps.api.routers.workspace_chat import _to_message
from packages.core.ai.workflow_runner import _with_card_translations
from packages.core.i18n import get_locale, set_locale
from packages.core.models.base import generate_ulid
from packages.core.models.task import Message
from packages.core.services import workspace_translation as wt

SUMMARY = "下周发 3 条 Facebook 图文，品牌方向待你确认。"
NEEDS = "Before these can publish: 2026-W50-post-01: connect a social account."
ASK = "Approving lets each item below be published on its own time."
CARD = f"{SUMMARY}\n\n{NEEDS}\n\n{ASK}"

ZH = {NEEDS: "发布前还需要：2026-W50-post-01：连接一个社交账号。", ASK: "批准后，下面每一条会按时发布。"}
EN = {SUMMARY: "Three Facebook posts next week; the brand direction awaits your confirmation."}


@pytest.fixture
def translating(monkeypatch):
    monkeypatch.setenv("WORKFLOW_CARD_TRANSLATION", "1")
    calls = []

    async def translate(texts, language, *, entity_id, workspace_id, instructions=None):
        calls.append((language, sorted(texts)))
        return {text: (ZH if language == "zh" else EN)[text] for text in texts}

    monkeypatch.setattr(wt, "_translate", translate)
    return calls


@pytest.mark.asyncio
async def test_a_mixed_card_reads_wholly_in_each_viewers_language(translating):
    run = SimpleNamespace(entity_id="e", workspace_id="w")
    result = await _with_card_translations(
        {"status": "paused", "wait_type": "approval", "output": CARD}, run,
    )

    translations = result["output_i18n"]
    assert translations["zh"] == f"{SUMMARY}\n\n{ZH[NEEDS]}\n\n{ZH[ASK]}"
    assert translations["en"] == f"{EN[SUMMARY]}\n\n{NEEDS}\n\n{ASK}"
    # Only paragraphs not already in a language are sent to be translated into it.
    assert sorted(translating) == [("en", [SUMMARY]), ("zh", sorted([NEEDS, ASK]))]
    assert result["output"] == CARD

    message = Message(
        id=generate_ulid(), conversation_id=generate_ulid(), role="system", content=CARD,
        created_at=datetime.now(timezone.utc), message_kind="hitl_request", author_kind="system",
        meta={"content_i18n": translations,
              "hitl_requests": [{"id": "h", "prompt": CARD, "prompt_i18n": translations}]},
        pending_action={"kind": "workflow_approval", "prompt": CARD, "prompt_i18n": translations,
                        "options": ["approve", "skip_week"]},
    )
    previous = get_locale()
    try:
        for locale, expected in (("zh", translations["zh"]), ("en", translations["en"]), ("fr", translations["en"])):
            set_locale(locale)
            shown = _to_message(message)
            assert shown.body == expected
            assert shown.pending_action["prompt"] == expected
            assert "prompt_i18n" not in shown.pending_action
            assert shown.hitl_requests[0]["prompt"] == expected
    finally:
        set_locale(previous)
    assert message.content == CARD


@pytest.mark.asyncio
async def test_a_card_nobody_could_translate_shows_the_text_as_made(monkeypatch):
    monkeypatch.setenv("WORKFLOW_CARD_TRANSLATION", "1")

    async def broken(texts, language, **_):
        if language == "zh":
            raise RuntimeError("provider down")
        return {}

    monkeypatch.setattr(wt, "_translate", broken)
    result = await _with_card_translations(
        {"status": "paused", "wait_type": "approval", "output": CARD}, SimpleNamespace(entity_id="e", workspace_id="w"),
    )
    assert result == {"status": "paused", "wait_type": "approval", "output": CARD}


@pytest.mark.asyncio
async def test_only_a_wait_that_asks_a_person_is_translated(translating):
    run = SimpleNamespace(entity_id="e", workspace_id="w")
    for result in (
        {"status": "paused", "wait_type": "timer", "output": ASK},
        {"status": "completed", "wait_type": "approval", "output": {"choice": "approve"}},
    ):
        assert "output_i18n" not in await _with_card_translations(dict(result), run)
    assert translating == []


@pytest.mark.asyncio
async def test_a_card_is_translated_on_a_working_model_when_the_chosen_one_is_gone(monkeypatch):
    """Staging 2026-12-01: Google retired the translation model for the account's own key."""
    import json

    import packages.core.ai.llm_client as llm_client
    from packages.core.ai.runtime import billing, completions, response_language

    monkeypatch.setenv("WORKFLOW_CARD_TRANSLATION", "1")

    async def route(*, source, model, metadata, **_):
        return model or ("chat-model" if source == completions.RUNTIME_CHAT_SOURCE else "role-model"), metadata, True

    tenantless = response_language.resolve_runtime_response_language

    async def language(**kwargs):
        return await tenantless(**{**kwargs, "entity_id": None, "user_id": None})

    calls: list[str] = []

    async def complete(messages, **kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == wt.TRANSLATION_MODEL:
            return "", {"error": "HTTP 404: model is no longer available to new users"}
        source = json.loads(messages[-1]["content"])
        return json.dumps({key: ZH.get(text, text) for key, text in source.items()}), {}

    reported: list[str | None] = []

    async def report(*, model, **_):
        reported.append(model)

    monkeypatch.setattr(completions, "runtime_resolve_text_completion_route", route)
    monkeypatch.setattr(response_language, "resolve_runtime_response_language", language)
    monkeypatch.setattr(billing, "runtime_ensure_billing_context", lambda *_a, **_k: None)
    monkeypatch.setattr(llm_client, "chat_completion", complete)
    # The report is replaced where the runtime makes it: the module behind it is
    # cloud-only, and this file is part of the public release.
    monkeypatch.setattr(completions, "_report_background_model_failure", report)

    result = await _with_card_translations(
        {"status": "paused", "wait_type": "approval", "output": f"{NEEDS}\n\n{ASK}"},
        SimpleNamespace(entity_id="e", workspace_id="w"),
    )
    assert result["output_i18n"]["zh"] == f"{ZH[NEEDS]}\n\n{ZH[ASK]}"
    assert calls == [wt.TRANSLATION_MODEL, "chat-model"]
    # The operators are told which model stopped answering.
    assert reported == [wt.TRANSLATION_MODEL]
