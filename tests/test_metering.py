"""One metering layer: every LLM, media and direct charge is priced, attributed and written in one place.

Tests that need the Cloud implementation (credit ledger, holds, grants) live in test_metering_cloud.py.
"""
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from packages.core.ai.llm_client import llm_billing_context
from packages.core.models.base import generate_ulid
from packages.core.models.billing import CreditUsageLog
from packages.core.models.usage import TokenUsageLog
from packages.core.models.user import Entity
from packages.core.services import metering
from packages.core.services.metering import (
    Price,
    ReservationRef,
    UsageEvent,
    UsageScope,
    UsageScopeMissing,
    VideoInputs,
    meter_usage,
    price_usage,
)


def test_an_archived_scope_never_moves_the_holds_owner_payer_or_workspace():
    # Catches: an archive naming another entity, payer or Workspace re-attributing
    # a hold's charge (the hold pins all three).
    base = UsageScope(entity_id="owner", payer_entity_id="payer", workspace_id="ws_hold", operation_id="run_hold")
    archived = {
        "entity_id": "intruder", "payer_entity_id": "other_payer", "workspace_id": "ws_other",
        "task_id": "task_a", "operation_id": "run_a",
    }
    assert metering.overlay_archived_scope(base, archived) == UsageScope(
        entity_id="owner", payer_entity_id="payer", workspace_id="ws_hold", operation_id="run_a", task_id="task_a",
    )


def test_scope_round_trips_through_params_and_drops_empty_fields():
    scope = UsageScope(entity_id="ent", workspace_id="ws", operation_id="run", task_id="task")
    params = scope.to_params()
    assert params == {"entity_id": "ent", "workspace_id": "ws", "operation_id": "run", "task_id": "task"}
    assert UsageScope.from_params(params) == scope


def test_archived_scope_without_an_entity_is_refused():
    with pytest.raises(UsageScopeMissing):
        UsageScope.from_params({"workspace_id": "ws"})


@pytest.mark.asyncio
async def test_current_scope_is_the_bound_billing_context():
    assert metering.current_usage_scope() is None
    async with llm_billing_context(
        "ent", workspace_id="ws", user_id="u", agent_id="a", conversation_id="c",
        operation_id="run", task_id="task", payer_entity_id="payer",
    ):
        assert metering.current_usage_scope() == UsageScope(
            entity_id="ent", payer_entity_id="payer", workspace_id="ws", user_id="u",
            agent_id="a", conversation_id="c", operation_id="run", task_id="task",
        )


def test_image_is_priced_on_its_tokens_and_flare_without_tokens_is_unpriced(monkeypatch):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "image_call_cost_usd", lambda model, usage, size="": (0.04, "official_per_image"))
    assert price_usage(UsageEvent(kind="image", model="openai/gpt-image-2", size="1024x1024")) == Price(0.04, "official_per_image")
    assert price_usage(UsageEvent(kind="image", model="openai/gpt-image-2.6-flare")) == Price(None, "unpriced")


@pytest.mark.parametrize(
    ("basis", "units", "expected"),
    [
        # A per-picture price is charged once per billed picture; a token price already sums them.
        ("official_per_image", 4, 0.16),
        ("catalog_per_image", 4, 0.16),
        ("official_per_image", 0, 0.04),
        ("official_tokens", 4, 0.04),
        ("catalog_tokens", 4, 0.04),
    ],
)
def test_a_per_picture_price_is_charged_per_billed_picture(monkeypatch, basis, units, expected):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "image_call_cost_usd", lambda model, usage, size="": (0.04, basis))
    price = price_usage(UsageEvent(kind="image", model="openai/gpt-image-2", size="1024x1024", units=units))
    assert price.basis == basis
    assert price.cost_usd == pytest.approx(expected)


def test_audio_falls_back_to_the_gateway_cost_only_without_a_price(monkeypatch):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "audio_call_cost_usd", lambda model, **_: (None, "unpriced"))
    event = UsageEvent(kind="tts", model="acme/voice", characters=20, provider_cost_usd=0.003)
    assert price_usage(event) == Price(0.003, "gateway_cost_fallback")
    assert price_usage(UsageEvent(kind="tts", model="acme/voice", characters=20)) == Price(None, "unpriced")


def test_whisper_and_embedding_with_no_cost_are_unpriced(monkeypatch):
    from packages.core.services import model_pricing_gateway
    from packages.core.services.voice import whisper

    monkeypatch.setattr(whisper, "whisper_cost_usd", lambda seconds, model="", usage=None: 0.006 * seconds / 60)
    monkeypatch.setattr(model_pricing_gateway, "embedding_cost_usd", lambda model, tokens: 0.0)
    assert price_usage(UsageEvent(kind="whisper", model="whisper-1", seconds=60)) == Price(0.006, "official_seconds")
    assert price_usage(UsageEvent(kind="embedding", model="e", prompt_tokens=10)) == Price(None, "unpriced")


def test_direct_charge_carries_its_provider_cost_as_is():
    assert price_usage(UsageEvent(kind="direct", model="m", credits=25, provider_cost_usd=0.02)) == Price(0.02, "direct")


def test_video_job_prices_tokens_first_then_the_list_estimate(monkeypatch):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "video_cost_from_tokens", lambda model, tokens, resolution, has_video_input=False: (0.12 if tokens else None))
    inputs = VideoInputs(resolution="720p", list_cost_usd=0.5, list_pricing_source="estimated")
    assert metering.price_video_job("m", {"completion_tokens": 10_000}, inputs) == Price(0.12, "official_tokens")
    assert metering.price_video_job("m", {}, inputs) == Price(0.5, "estimated")
    assert metering.price_video_job("m", {}, VideoInputs(failed=True)) == Price(None, "unknown")


async def _entity(db_session):
    entity_id = generate_ulid()
    db_session.add(Entity(id=entity_id, name="Metering Org", settings={}))
    await db_session.flush()
    return entity_id


@pytest.mark.asyncio
async def test_byok_media_writes_only_a_token_row_with_its_estimate(db_session):
    entity_id = await _entity(db_session)
    result = await meter_usage(
        db_session, UsageEvent(kind="image", model="m", byok=True),
        scope=UsageScope(entity_id=entity_id), price=Price(None, "official_per_image", estimate_usd=0.04),
    )
    await db_session.flush()

    assert not result.recorded and not result.charged
    assert (await db_session.execute(select(CreditUsageLog).where(CreditUsageLog.entity_id == entity_id))).first() is None
    token = (await db_session.execute(select(TokenUsageLog).where(TokenUsageLog.entity_id == entity_id))).scalar_one()
    assert token.billing_mode == "byok" and float(token.cost_usd) == pytest.approx(0.04)


@pytest.mark.asyncio
async def test_a_charge_with_no_context_and_no_scope_is_refused():
    with pytest.raises(UsageScopeMissing):
        await meter_usage(None, UsageEvent(kind="image", model="m"), strict=True)


async def _credit_rows(db_session, entity_id):
    return (await db_session.execute(select(CreditUsageLog).where(CreditUsageLog.entity_id == entity_id))).scalars().all()


async def _token_rows(db_session, entity_id):
    return (await db_session.execute(select(TokenUsageLog).where(TokenUsageLog.entity_id == entity_id))).scalars().all()


def _llm(**overrides):
    return UsageEvent(**{"kind": "llm", "model": "m", "source": "chat", "prompt_tokens": 100,
                         "completion_tokens": 20, **overrides})


@pytest.mark.asyncio
async def test_a_workspace_charge_accumulates_its_budget_in_usd(db_session, cloud, monkeypatch):
    from packages.core import budget
    from packages.core.services.credit_service import credits_to_usd

    calls = []

    async def recorder(db, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(budget, "accumulate_workspace_ai_cost", recorder)
    entity_id = await _entity(db_session)
    result = await meter_usage(
        db_session, UsageEvent(kind="image", model="m"),
        scope=UsageScope(entity_id=entity_id, payer_entity_id=entity_id, workspace_id="ws_1"), price=Price(0.04, "x"),
    )

    assert calls == [{"workspace_id": "ws_1", "cost_usd": credits_to_usd(result.credits)}]


async def _failing_counters(db, entity_id, increments, **_):
    from sqlalchemy import text

    await db.execute(text("select * from table_that_does_not_exist"))


@pytest.mark.asyncio
async def test_a_failing_side_effect_raises_when_strict(db_session, cloud, monkeypatch):
    from packages.core.services import entity_settings, plan_enforcement

    async def no_ai_cost(*args, **kwargs):
        return None

    monkeypatch.setattr(entity_settings, "increment_entity_settings_counters", _failing_counters)
    # record_ai_cost bumps counters too: keep it out so the counters step is the one that raises.
    monkeypatch.setattr(plan_enforcement, "record_ai_cost", no_ai_cost)
    entity_id = await _entity(db_session)
    with pytest.raises(Exception, match="table_that_does_not_exist"):
        await meter_usage(
            db_session, UsageEvent(kind="image", model="m"),
            scope=UsageScope(entity_id=entity_id, payer_entity_id=entity_id), price=Price(0.04, "x"), strict=True,
        )


@pytest.mark.asyncio
async def test_a_direct_charge_to_a_missing_payer_is_refused(db_session, cloud):
    with pytest.raises(ValueError, match="not found"):
        await meter_usage(
            db_session, UsageEvent(kind="direct", model="m", source="apify_collection", credits=5),
            scope=UsageScope(entity_id=generate_ulid()), strict=True,
        )


@pytest.mark.asyncio
async def test_a_direct_charge_without_credits_is_refused_before_anything_is_written(db_session):
    entity_id = await _entity(db_session)
    with pytest.raises(ValueError, match="positive credits"):
        await meter_usage(
            db_session, UsageEvent(kind="direct", model="m", source="apify_collection", credits=0),
            scope=UsageScope(entity_id=entity_id),
        )
    assert await _token_rows(db_session, entity_id) == []


def test_a_byok_call_keeps_its_price_as_an_estimate_only(monkeypatch):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "image_call_cost_usd", lambda model, usage, size="": (0.04, "x"))
    assert price_usage(UsageEvent(kind="image", model="m", byok=True)) == Price(None, "x", estimate_usd=0.04)


@pytest.mark.parametrize(
    ("usage", "token_price", "completed", "list_source", "expected"),
    [
        ({"prompt_tokens": 5, "completion_tokens": 900}, 0.3, True, "estimated", (Price(None, "byok_estimate", estimate_usd=0.3), 5, 900)),
        ({"completion_tokens": 900}, None, True, "estimated", (Price(None, "provider_usage"), 0, 900)),
        ({}, None, True, "unpriced", (Price(None, "unpriced"), 0, 1200)),
        ({}, None, False, "estimated", (Price(None, "unknown"), 0, 0)),
    ],
    ids=["tokens-priced", "tokens-unpriced", "completed-without-tokens", "not-completed"],
)
def test_own_key_video_keeps_provider_tokens_else_the_catalog_estimate(monkeypatch, usage, token_price, completed, list_source, expected):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "video_cost_from_tokens", lambda model, tokens, resolution, has_video_input=False: token_price)
    inputs = VideoInputs(list_pricing_source=list_source)
    assert metering.price_own_key_video("m", usage, inputs, completed=completed, list_completion_tokens=1200) == expected


@pytest.mark.parametrize("kind", ["image", "audio"])
def test_a_zero_computed_cost_is_unpriced_not_a_free_charge(monkeypatch, kind):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "image_call_cost_usd", lambda model, usage, size="": (0.0, "official_tokens"))
    monkeypatch.setattr(model_pricing_gateway, "audio_call_cost_usd", lambda model, **_kw: (0.0, "official_asset"))
    assert price_usage(UsageEvent(kind=kind, model="m")) == Price(None, "unpriced")


def test_a_zero_official_audio_price_falls_through_to_the_gateway_cost(monkeypatch):
    from packages.core.services import model_pricing_gateway

    monkeypatch.setattr(model_pricing_gateway, "audio_call_cost_usd", lambda model, **_kw: (0.0, "official_asset"))
    assert price_usage(UsageEvent(kind="audio", model="m", provider_cost_usd=0.02)) == Price(0.02, "gateway_cost_fallback")


class _FakeSession:
    def __init__(self):
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def commit(self):
        self.committed = True


@pytest.fixture
def metered(monkeypatch):
    calls: list = []
    session = _FakeSession()

    async def record(db, event, *, scope=None, **_kwargs):
        calls.append((event, scope))

    monkeypatch.setattr(metering, "meter_usage", record)
    monkeypatch.setattr("packages.core.database.async_session", lambda: session)
    return calls, session


async def _meter_tool_media(**overrides):
    from packages.core.ai.tools.extended_tools import _meter_media

    fields = {"entity_id": "ent", "workspace_id": "ws_tool", "user_id": "u_tool"} | overrides
    await _meter_media(UsageEvent(kind="image", model="m", source="tool:image", units=1), **fields)


@pytest.mark.asyncio
async def test_tool_media_bills_the_bound_context_and_fills_only_its_gaps(metered):
    calls, session = metered
    async with llm_billing_context("ent", workspace_id="ws_ctx", operation_id="run_1", task_id="task_1"):
        await _meter_tool_media()
    [(event, scope)] = calls
    assert event.kind == "image" and session.committed
    assert (scope.entity_id, scope.workspace_id, scope.operation_id, scope.task_id) == ("ent", "ws_ctx", "run_1", "task_1")
    assert scope.user_id == "u_tool"  # the context left it unset


@pytest.mark.asyncio
async def test_tool_media_ignores_another_entitys_context(metered, caplog):
    calls, _session = metered
    async with llm_billing_context("other_entity", workspace_id="ws_ctx", operation_id="run_1"):
        with caplog.at_level("WARNING"):
            await _meter_tool_media()
    [(_event, scope)] = calls
    assert (scope.entity_id, scope.workspace_id, scope.operation_id) == ("ent", "ws_tool", None)
    assert "metering.scope_mismatch" in caplog.text


@pytest.mark.asyncio
async def test_tool_media_without_a_context_uses_its_own_scope_and_logs_it(metered, caplog):
    calls, _session = metered
    with caplog.at_level("WARNING"):
        await _meter_tool_media()
    [(_event, scope)] = calls
    assert (scope.entity_id, scope.workspace_id, scope.user_id) == ("ent", "ws_tool", "u_tool")
    assert "metering.unbound_context" in caplog.text


@pytest.mark.asyncio
async def test_tool_scope_gap_fill_drops_a_payer_pinned_without_a_workspace(metered):
    calls, _session = metered
    async with llm_billing_context("ent", payer_entity_id="payer_x", operation_id="run_1"):
        await _meter_tool_media()
    [(_event, scope)] = calls
    assert scope.workspace_id == "ws_tool" and scope.payer_entity_id is None
    assert scope.operation_id == "run_1"


@pytest.mark.asyncio
async def test_tool_scope_keeps_the_payer_when_the_context_has_a_workspace(metered):
    calls, _session = metered
    async with llm_billing_context("ent", workspace_id="ws_ctx", payer_entity_id="payer_x"):
        await _meter_tool_media()
    [(_event, scope)] = calls
    assert (scope.workspace_id, scope.payer_entity_id) == ("ws_ctx", "payer_x")


@pytest.mark.asyncio
async def test_a_failing_scope_lookup_never_fails_the_tool(monkeypatch):
    def boom():
        raise RuntimeError("context lookup failed")

    monkeypatch.setattr(metering, "current_usage_scope", boom)
    await _meter_tool_media()


@pytest.mark.asyncio
async def test_a_metering_failure_never_fails_the_tool(monkeypatch):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(metering, "meter_usage", boom)
    monkeypatch.setattr("packages.core.database.async_session", lambda: _FakeSession())
    await _meter_tool_media()


def test_whisper_is_priced_on_seconds_unmocked_and_a_byok_call_keeps_only_an_estimate():
    event = UsageEvent(kind="whisper", model="openai/whisper-1", seconds=30.0)
    price = price_usage(event)
    assert price.basis == "official_seconds" and price.cost_usd == pytest.approx(0.003)
    byok = price_usage(UsageEvent(kind="whisper", model="openai/whisper-1", seconds=30.0, byok=True))
    assert byok.cost_usd is None and byok.basis == "official_seconds"
    assert byok.estimate_usd == pytest.approx(0.003)


def test_whisper_on_a_model_nothing_prices_is_labelled_estimated():
    price = price_usage(UsageEvent(kind="whisper", model="some/unknown-stt", seconds=30.0))
    assert price.basis == "estimated" and price.cost_usd == pytest.approx(0.003)


def test_whisper_priced_on_provider_tokens_is_labelled_official_tokens(monkeypatch):
    from packages.core.services import model_pricing

    monkeypatch.setattr(
        model_pricing, "estimate_token_cost_usd",
        lambda *_args, require_price=False, **_kwargs: 0.002 if require_price else None,
    )
    price = price_usage(UsageEvent(
        kind="whisper", model="openai/gpt-4o-audio-preview", seconds=30.0, provider_usage={"prompt_tokens": 100},
    ))
    assert price.basis == "official_tokens" and price.cost_usd == pytest.approx(0.002)


@asynccontextmanager
async def _null_context():
    yield


@pytest.mark.parametrize(
    "cfg,usage,suppress,entity",
    [({"api_key": "k"}, {"total_tokens": 100}, True, "ent"),
     ({"api_key": "ollama"}, {"total_tokens": 100}, False, "ent"),
     ({"api_key": "k"}, {}, False, "ent"),
     ({"api_key": "k"}, {"total_tokens": 100}, False, "")],
    ids=["suppressed", "local_ollama", "no_usage", "no_entity"],
)
@pytest.mark.asyncio
async def test_embedding_billing_skips_free_suppressed_and_empty_calls(metered, cfg, usage, suppress, entity):
    from packages.core.services.embedding_service import _bill_embedding

    calls, _session = metered
    from packages.core.ai.llm_client import _billing_ctx_var
    from packages.core.ai.runtime.billing import runtime_set_suppressed_billing_context

    handle = runtime_set_suppressed_billing_context(entity) if suppress else None
    try:
        async with llm_billing_context(entity) if not suppress else _null_context():
            await _bill_embedding(cfg=cfg, model_used="openai/text-embedding-3-small", usage=usage)
    finally:
        if handle is not None:
            _billing_ctx_var.reset(handle.token)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg_byok", [False, True])
async def test_embedding_billing_reports_tokens_with_the_whole_context_scope(metered, cfg_byok):
    from packages.core.services.embedding_service import _bill_embedding

    calls, session = metered
    async with llm_billing_context(
        "ent", workspace_id="ws", payer_entity_id="p", operation_id="run", task_id="t",
        user_id="u", agent_id="a", conversation_id="c",
    ):
        await _bill_embedding(
            cfg={"api_key": "k", "byok": cfg_byok}, model_used="openai/text-embedding-3-small",
            usage={"total_tokens": 100},
        )
    [(event, scope)] = calls
    assert (event.kind, event.prompt_tokens, event.units, event.byok) == ("embedding", 100, 100, cfg_byok)
    assert scope == UsageScope(
        entity_id="ent", payer_entity_id="p", workspace_id="ws", user_id="u", agent_id="a",
        conversation_id="c", operation_id="run", task_id="t",
    )
    assert session.committed


def test_whisper_token_counts_reads_the_providers_counts_and_defaults_to_zero():
    assert metering.whisper_token_counts({"prompt_tokens": 120, "completion_tokens": 8}) == {
        "prompt_tokens": 120, "completion_tokens": 8,
    }
    assert metering.whisper_token_counts(None) == {"prompt_tokens": 0, "completion_tokens": 0}
    assert metering.whisper_token_counts("not a mapping") == {"prompt_tokens": 0, "completion_tokens": 0}


def test_llm_is_priced_like_the_old_writer(monkeypatch):
    from packages.core.services import usage_service

    seen = {}

    def fake(usage, model=None):
        seen.update(usage=usage, model=model)
        return 0.0123, "official_tokens"

    monkeypatch.setattr(usage_service, "llm_call_cost_usd", fake)
    event = UsageEvent(
        kind="llm", model="anthropic/claude-x", source="chat", prompt_tokens=100, completion_tokens=20,
        provider="anthropic", cache_read_tokens=30, cache_creation_tokens=5, audio_input_tokens=0,
        audio_output_tokens=0, cached_audio_input_tokens=0, route_pricing_source="official",
        provider_usage={"cost_usd": None, "gateway_cost_usd": 0.02},
    )
    assert price_usage(event) == Price(0.0123, "official_tokens")
    assert seen["model"] == "anthropic/claude-x"
    usage = seen["usage"]
    assert (usage["prompt_tokens"], usage["completion_tokens"], usage["cache_read"], usage["cache_creation"]) == (100, 20, 30, 5)
    assert (usage["pricing_source"], usage["provider"], usage["gateway_cost_usd"]) == ("official", "anthropic", 0.02)


def test_byok_llm_keeps_its_price_as_an_estimate(monkeypatch):
    from packages.core.services import usage_service

    monkeypatch.setattr(usage_service, "llm_call_cost_usd", lambda usage, model=None: (0.01, "official_tokens"))
    assert price_usage(UsageEvent(kind="llm", model="m", byok=True)) == Price(None, "official_tokens", estimate_usd=0.01)


@pytest.mark.asyncio
async def test_llm_token_row_keeps_its_route_labels(db_session, cloud, monkeypatch):
    from packages.core.services import usage_service

    monkeypatch.setattr(usage_service, "llm_call_cost_usd", lambda usage, model=None: (None, "unpriced"))
    entity_id = await _entity(db_session)
    await meter_usage(
        db_session,
        UsageEvent(kind="llm", model="m", source="workflow", prompt_tokens=5, completion_tokens=5, byok=True,
                   billing_mode="byok", api_key_source="byok", context_breakdown={"system_tokens": 3}, rounds=2,
                   total_tokens=12, provider="openai", cache_read_tokens=4),
        scope=UsageScope(entity_id=entity_id),
    )
    await db_session.flush()
    row = (await db_session.execute(select(TokenUsageLog).where(TokenUsageLog.entity_id == entity_id))).scalar_one()
    assert (row.source, row.pricing_source, row.billing_mode, row.rounds) == ("workflow", "byok_unpriced", "byok", 2)
    assert (row.total_tokens, row.provider, row.cache_read_tokens) == (12, "openai", 4)
    assert row.context_breakdown == {"system_tokens": 3}


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    UsageEvent(kind="image", model="m", units=1),
    UsageEvent(kind="llm", model="m", source="chat", prompt_tokens=100, completion_tokens=20),
], ids=["image", "llm"])
async def test_oss_writes_no_credit_row_and_budgets_the_provider_cost(db_session, monkeypatch, event):
    from packages.core import budget
    from packages.core.services import plan_enforcement

    monkeypatch.delenv("DEPLOYMENT_MODE", raising=False)
    spent, ai_costs = [], []

    async def accumulate(_db, *, workspace_id, cost_usd):
        spent.append((workspace_id, cost_usd))

    async def record_ai_cost(_db, entity_id, cost_usd, model=None):
        ai_costs.append((entity_id, cost_usd, model))

    monkeypatch.setattr(budget, "accumulate_workspace_ai_cost", accumulate)
    monkeypatch.setattr(plan_enforcement, "record_ai_cost", record_ai_cost)
    entity_id = await _entity(db_session)
    result = await meter_usage(
        db_session, event,
        scope=UsageScope(entity_id=entity_id, workspace_id="ws_1"), price=Price(0.04, "official_tokens"),
    )
    await db_session.flush()
    assert not result.recorded and not result.charged
    assert (await db_session.execute(select(CreditUsageLog).where(CreditUsageLog.entity_id == entity_id))).first() is None
    assert spent == [("ws_1", pytest.approx(0.04))]
    assert ai_costs == [(entity_id, pytest.approx(0.04), "m")]


@pytest.mark.asyncio
async def test_an_analytics_only_call_writes_its_token_row_and_never_looks_up_a_payer(db_session, cloud, monkeypatch):
    # Catches: an analytics-only call (charge=False) resolving a payer or
    # charging one; it keeps only its token row.
    from packages.core.services import usage_service

    async def boom(*args, **kwargs):
        raise RuntimeError("payer lookup must not run")

    monkeypatch.setattr(usage_service, "_ledger_payer_or_uncharged", boom)
    entity_id = await _entity(db_session)
    result = await meter_usage(
        db_session, UsageEvent(kind="llm", model="m", source="announcement_draft", prompt_tokens=10, completion_tokens=5),
        scope=UsageScope(entity_id=entity_id), price=Price(0.01, "official_tokens"), strict=True, charge=False,
    )
    await db_session.flush()
    assert not result.recorded and not result.charged
    assert await _credit_rows(db_session, entity_id) == []
    (row,) = await _token_rows(db_session, entity_id)
    assert row.total_tokens == 15


@pytest.mark.asyncio
async def test_oss_records_a_settlement_without_reading_any_hold(db_session, monkeypatch):
    async def boom(*args, **kwargs):
        raise AssertionError("OSS has no reservation ledger")

    monkeypatch.delenv("DEPLOYMENT_MODE", raising=False)
    monkeypatch.setattr(metering, "_settle_hold", boom)
    entity_id = await _entity(db_session)
    result = await meter_usage(
        db_session, _llm(byok=True), scope=UsageScope(entity_id=entity_id),
        reservation=ReservationRef("chat_llm_call", "oss_call"),
    )
    assert not result.charged and len(await _token_rows(db_session, entity_id)) == 1


@pytest.mark.asyncio
async def test_an_analytics_only_call_cannot_settle_a_hold():
    with pytest.raises(ValueError, match="settles no reservation"):
        await meter_usage(
            None, _llm(), scope=UsageScope(entity_id="e"), charge=False,
            reservation=ReservationRef("chat_llm_call", "x"),
        )


@pytest.mark.asyncio
async def test_a_call_in_a_run_step_names_the_run_step_and_test_run_whatever_its_operation(db_session):
    # Catches: run attribution borrowed from operation_id (an Apify collection id here)
    # losing the run, or a step's usage landing on no step.
    from packages.core.execution_scope import use_scope

    entity_id = await _entity(db_session)
    with use_scope(workflow_run_id="run_1", step_id="draft", test_run_id="tr_1"):
        await meter_usage(
            db_session, _llm(byok=True),
            scope=UsageScope(entity_id=entity_id, operation_id="collection_9"),
        )
    await db_session.flush()

    token = (await _token_rows(db_session, entity_id))[0]
    assert (token.workflow_run_id, token.step_id, token.test_run_id, token.operation_id) == (
        "run_1", "draft", "tr_1", "collection_9",
    )


def test_an_archived_scope_keeps_the_run_and_step_it_was_taken_in():
    # Catches: a media job settled later by a worker (no scope) losing its run and step.
    from packages.core.execution_scope import use_scope

    with use_scope(workflow_run_id="run_1", step_id="render"):
        params = metering.tool_usage_scope(entity_id="ent", workspace_id="ws", kind="video").to_params()
    restored = metering.overlay_archived_scope(UsageScope(entity_id="ent", workspace_id="ws"), params)
    assert (restored.workflow_run_id, restored.step_id) == ("run_1", "render")


@pytest.mark.asyncio
async def test_usage_billed_to_another_workspace_takes_no_run_step_or_task_from_the_scope(db_session, cloud):
    # Catches: work delegated into Workspace B inside a step of a run in Workspace A
    # (billing rebound to B, execution scope still A) landing on A's run, step and Task.
    from packages.core.execution_scope import use_scope

    entity_id = await _entity(db_session)
    with use_scope(workspace_id="ws_a", workflow_run_id="run_a", step_id="draft", task_id="task_a", test_run_id="tr_a"):
        await meter_usage(
            db_session, UsageEvent(kind="image", model="m"),
            scope=UsageScope(entity_id=entity_id, payer_entity_id=entity_id, workspace_id="ws_b"),
            price=Price(0.04, "x"),
        )
    await db_session.flush()

    (token,) = await _token_rows(db_session, entity_id)
    (credit,) = await _credit_rows(db_session, entity_id)
    for row in (token, credit):
        assert (row.workflow_run_id, row.step_id, row.task_id, row.test_run_id) == (None, None, None, None)


@pytest.mark.asyncio
async def test_a_scope_naming_its_own_run_takes_no_step_of_another_run(db_session):
    # Catches: a usage scope for run X picking up the ambient step of run Y.
    from packages.core.execution_scope import use_scope

    entity_id = await _entity(db_session)
    with use_scope(workflow_run_id="run_y", step_id="step_y"):
        await meter_usage(
            db_session, _llm(byok=True), scope=UsageScope(entity_id=entity_id, workflow_run_id="run_x"),
        )
    await db_session.flush()

    (token,) = await _token_rows(db_session, entity_id)
    assert (token.workflow_run_id, token.step_id) == ("run_x", None)


@pytest.mark.asyncio
async def test_a_token_row_takes_the_id_its_capture_was_filed_under_once(db_session):
    # Catches: a full run's model-round record that no token row (and so no trace call) points at,
    # and a repeated own-key settlement (no hold to stop it) failing on that id or writing a second row.
    from packages.core.services.usage_service import llm_usage_event

    entity_id, record_id = await _entity(db_session), generate_ulid()
    event = llm_usage_event(
        {"prompt_tokens": 5, "completion_tokens": 1, "model": "m", "byok": True, "token_usage_log_id": record_id},
        source="workflow",
    )
    for _ in range(2):
        result = await meter_usage(db_session, event, scope=UsageScope(entity_id=entity_id), strict=True)
        assert result.token_row.id == record_id and result.token_row.total_tokens == 6
    (row,) = await _token_rows(db_session, entity_id)
    assert (row.id, row.total_tokens, row.source) == (record_id, 6, "workflow") and row.created_at is not None


def test_an_explicit_scope_wins_over_the_execution_scope():
    from packages.core.execution_scope import use_scope

    with use_scope(workflow_run_id="run_scope", task_id="task_scope"):
        filled = metering.with_execution_scope(UsageScope(entity_id="ent", workflow_run_id="run_own"))
    assert (filled.workflow_run_id, filled.task_id) == ("run_own", "task_scope")
