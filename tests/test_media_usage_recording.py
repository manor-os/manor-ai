"""Video jobs record their gateway usage: cost, tokens, failed requests and their run."""
from types import SimpleNamespace

import pytest

from packages.core.models.media_job import MediaJob
from packages.core.services import metering, model_pricing, usage_service
from packages.core.tasks import media_tasks, video_adapters

OMNI = "google/gemini-omni-1.2-flash"
# The ``finalize`` fixture stubs billing; a test that needs the real one restores it.
_REAL_BILL_USAGE = media_tasks._bill_usage


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Session:
    """Stands in for an AsyncSession that holds one media job; no database."""

    def __init__(self, job):
        self._job = job
        self.added = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, _statement):
        return _Result(self._job)

    async def scalar(self, _statement):
        return None

    async def get(self, _model, _id):
        return self._job

    def expunge(self, _row):
        return None

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        return None

    def begin_nested(self):
        # The metering writer runs each step in a savepoint; this double has no transaction.
        return self


def _job(**overrides) -> MediaJob:
    fields = {
        "id": "job_media_1",
        "entity_id": "entity_media",
        "kind": "video",
        "status": "processing",
        "prompt": "A clip",
        "model": OMNI,
        "duration_seconds": 10,
        "byok": False,
        "params": {"workflow_run_id": "run_wf_1"},
    }
    fields.update(overrides)
    return MediaJob(**fields)


@pytest.fixture
def finalize(monkeypatch):
    """Route _finalize_video_job at an in-memory job and record the billing it asks for."""
    import packages.core.database as database
    from packages.core.services import credit_reservations

    calls = SimpleNamespace(bill=[], unknown=[], consumed=[], released=[])

    async def bill(_job, **kwargs):
        calls.bill.append(kwargs)
        return True

    async def unknown(_job, *, pricing_source="unknown"):
        calls.unknown.append((_job.id, pricing_source))
        return True

    async def consume(job_id, credits):
        calls.consumed.append((job_id, credits))

    async def release(job_id, reason):
        calls.released.append((job_id, reason))

    async def release_by_source(_db, *, source_kind, source_id, reason):
        calls.released.append((source_id, reason))

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(media_tasks, "_bill_usage", bill)
    monkeypatch.setattr(media_tasks, "_record_unknown_video_cost", unknown)
    monkeypatch.setattr(media_tasks, "_consume_video_reservation", consume)
    monkeypatch.setattr(media_tasks, "_release_video_reservation", release)
    monkeypatch.setattr(media_tasks, "_wake_parked_task", noop)
    monkeypatch.setattr(media_tasks, "_push_notification", noop)
    monkeypatch.setattr(media_tasks, "_project_group_media_if_ready", noop)
    monkeypatch.setattr(credit_reservations, "release_reservation_by_source", release_by_source)

    def install(job):
        monkeypatch.setattr(database, "async_session", lambda: _Session(job))
        return calls

    return install


def test_gemini_omni_is_priced_per_output_token_at_each_resolution():
    # 720p is 5,792 tokens/s at $12 per 1M output tokens: $0.069504 per second.
    assert model_pricing.video_output_tokens(OMNI, 10, "720p") == 57_920
    assert model_pricing.estimate_video_cost_usd(OMNI, 10, "720p") == pytest.approx(0.69504)
    assert model_pricing.estimate_video_cost_usd(OMNI, 5, "360p") == pytest.approx(0.11586)
    assert model_pricing.estimate_video_cost_usd(OMNI, 5, "4k") == pytest.approx(1.04256)
    # A resolution without its own rate is billed at the 720p rate, as per-second models are.
    assert model_pricing.estimate_video_cost_usd(OMNI, 10, "1440p") == pytest.approx(0.69504)


@pytest.mark.parametrize(
    ("model", "duration", "resolution", "expected"),
    [
        # Per-second table entry: $0.151 per second at 720p.
        ("bytedance/seedance-2.0", 5, "720p", 0.755),
        # Per-token table entry: 5,792 output tokens/s at $12 per 1M.
        (OMNI, 10, "720p", 0.69504),
    ],
)
def test_one_table_prices_both_entry_shapes(model, duration, resolution, expected):
    assert model_pricing.priced_video_cost_usd(model, duration, resolution) == pytest.approx(expected)


def test_an_unpriced_model_has_no_price_rather_than_a_zero_one():
    assert model_pricing.video_is_priced("acme/unpriced-video") is False
    assert model_pricing.priced_video_cost_usd("acme/unpriced-video", 5, "720p") is None


def test_provider_usage_is_read_from_gateway_cost_and_token_fields():
    usage = video_adapters.provider_video_usage(
        {"usage": {"inputTokens": 12, "outputTokens": 900}, "providerMetadata": {"gateway": {"cost": "0.42"}}}
    )

    assert usage["cost_usd"] == 0.42
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (12, 900)
    assert video_adapters.provider_video_usage({"status": "completed"}) is None


# The usage object of one real Gemini Omni 1.2 Flash call: 3 s at 720p.
OMNI_CALL_USAGE = {
    "total_tokens": 18370,
    "total_input_tokens": 29,
    "input_tokens_by_modality": [{"modality": "text", "tokens": 29}],
    "total_output_tokens": 17376,
    "output_tokens_by_modality": [{"modality": "video", "tokens": 17376}],
    "total_thought_tokens": 965,
    "total_cached_tokens": 0,
    "total_tool_use_tokens": 0,
}


def test_thinking_tokens_count_as_output_and_video_is_broken_out():
    usage = video_adapters.provider_video_usage({"usage": OMNI_CALL_USAGE})

    assert usage["prompt_tokens"] == 29
    assert usage["output_tokens"] == 17_376
    assert usage["thought_tokens"] == 965
    assert usage["completion_tokens"] == 17_376 + 965
    assert usage["output_tokens_by_modality"] == {"video": 17_376}
    assert usage["cost_usd"] is None
    assert usage["raw"]["usage"] == OMNI_CALL_USAGE


def test_estimate_without_provider_usage_is_flagged_estimated():
    # 3 s at 720p: 3 × 5,792 output tokens/s, the same figure the real call returned.
    estimate = media_tasks._estimated_video_usage(OMNI, 3, "720p")

    assert estimate["completion_tokens"] == 17_376
    assert estimate["pricing_source"] == "estimated"


def test_provider_usage_leaves_the_cost_to_the_official_token_price():
    result = {"result_url": "/clip.mp4", "cost_usd": 0.5, "pricing_source": "estimated", "completion_tokens": 1}
    usage = video_adapters.provider_video_usage({"usage": OMNI_CALL_USAGE})
    updated = video_adapters.apply_provider_usage(result, usage)

    assert updated["completion_tokens"] == 18_341
    assert updated["provider_usage"] == usage
    assert updated["cost_usd"] == 0.5
    cost, source = media_tasks._official_video_cost(_job(), updated)
    assert cost == pytest.approx(18_341 * 12 / 1_000_000)
    assert source == "official_tokens"


@pytest.mark.asyncio
async def test_official_tokens_bill_the_failed_job_and_the_raw_usage_is_kept(finalize):
    job = _job(params={"generation_id": "gen_failed"})
    calls = finalize(job)
    usage = video_adapters.provider_video_usage({
        "usage": OMNI_CALL_USAGE,
        "providerMetadata": {"gateway": {"cost": "0.3"}},
    })
    result = video_adapters.apply_provider_usage({"error": "Provider failed"}, usage)

    await media_tasks._finalize_video_job(job.id, result)

    # The gateway's 0.3 is not billed: the official 18,341 tokens at $12/M are.
    assert calls.bill[0]["cost_usd"] == pytest.approx(0.220092)
    assert calls.bill[0]["completion_tokens"] == 18_341
    assert job.params["provider_usage"]["raw"]["usage"] == OMNI_CALL_USAGE


@pytest.mark.asyncio
async def test_completed_platform_video_bills_its_official_tokens(finalize):
    job = _job()
    calls = finalize(job)
    result = video_adapters.apply_provider_usage(
        {"result_url": "/clip.mp4", "cost_usd": 0.69504, "completion_tokens": 57_920, "pricing_source": "estimated"},
        {"cost_usd": 0.6, "prompt_tokens": 0, "completion_tokens": 40_000},
    )

    assert await media_tasks._finalize_video_job(job.id, result) is True

    assert len(calls.bill) == 1
    assert calls.bill[0]["cost_usd"] == pytest.approx(0.48)
    assert calls.bill[0]["completion_tokens"] == 40_000
    assert calls.bill[0]["pricing_source"] == "official_tokens"
    assert job.cost_usd == pytest.approx(0.48)


@pytest.mark.asyncio
async def test_completed_platform_video_without_provider_usage_bills_the_estimate(finalize):
    job = _job()
    calls = finalize(job)
    result = {
        "result_url": "/clip.mp4",
        "cost_usd": 0.69504,
        "credits": 1,
        "completion_tokens": 57_920,
        "pricing_source": "estimated",
    }

    assert await media_tasks._finalize_video_job(job.id, result) is True

    assert calls.bill == [{
        "cost_usd": 0.69504,
        "prompt_tokens": 0,
        "completion_tokens": 57_920,
        "pricing_source": "estimated",
    }]


@pytest.mark.parametrize("model", ["bytedance/seedance-2.0", OMNI])
def test_catalog_estimate_is_flagged_estimated_for_priced_models(model):
    estimate = media_tasks._estimated_video_usage(model, 10, "720p")

    assert estimate["pricing_source"] == "estimated"
    assert estimate["cost_usd"] is not None


def test_catalog_estimate_counts_output_tokens_only_for_token_priced_models():
    assert media_tasks._estimated_video_usage(OMNI, 10, "720p")["completion_tokens"] == 57_920
    assert media_tasks._estimated_video_usage("bytedance/seedance-2.0", 10, "720p")["completion_tokens"] == 0


@pytest.mark.asyncio
async def test_completed_unpriced_video_is_recorded_flagged_and_not_zeroed(finalize):
    job = _job(model="acme/unpriced-video", params={"workflow_run_id": "run_wf_1"})
    calls = finalize(job)
    result = media_tasks._estimated_video_usage("acme/unpriced-video", 10, "720p")
    result["result_url"] = "/clip.mp4"

    assert result["cost_usd"] is None
    assert result["pricing_source"] == "unpriced"
    assert await media_tasks._finalize_video_job(job.id, result) is True

    assert job.status == "completed"
    assert job.cost_usd is None
    assert calls.bill == []
    assert calls.unknown == [(job.id, "unpriced")]
    assert [job_id for job_id, _reason in calls.released] == [job.id]


@pytest.mark.asyncio
async def test_completed_unpriced_video_does_not_bill_the_gateway_cost(finalize):
    # An unpriced model has no token price, so the gateway's cost is audit-only.
    job = _job(model="acme/unpriced-video")
    calls = finalize(job)
    result = video_adapters.apply_provider_usage(
        {"result_url": "/clip.mp4", "cost_usd": None, "pricing_source": "unpriced"},
        {"cost_usd": 0.42, "prompt_tokens": 0, "completion_tokens": 0},
    )

    await media_tasks._finalize_video_job(job.id, result)

    assert job.cost_usd is None
    assert calls.bill == []
    assert calls.unknown == [(job.id, "unpriced")]


@pytest.mark.asyncio
async def test_a_failed_platform_video_with_official_tokens_is_billed_and_the_caller_neither_consumes_nor_releases(finalize):
    job = _job(params={"workflow_run_id": "run_wf_1", "generation_id": "gen_failed"})
    calls = finalize(job)
    result = video_adapters.apply_provider_usage(
        {"error": "Provider failed: content blocked"},
        {"cost_usd": 0.25, "prompt_tokens": 3, "completion_tokens": 20_000},
    )

    await media_tasks._finalize_video_job(job.id, result)

    assert job.status == "failed"
    assert job.cost_usd == pytest.approx(0.24)
    assert calls.bill == [{
        "cost_usd": pytest.approx(0.24),
        "prompt_tokens": 3,
        "completion_tokens": 20_000,
        "pricing_source": "official_tokens",
    }]
    # The charge consumes the hold in its own transaction (asserted against the
    # database in test_credit_reservations); the caller neither consumes nor releases it.
    assert calls.consumed == []
    assert calls.released == []
    assert calls.unknown == []


@pytest.mark.asyncio
async def test_a_failed_video_whose_billing_raises_keeps_its_hold_for_the_reconciler(finalize, monkeypatch):
    # Catches: a billing error on a failed job reading as "nothing billable",
    # which released the hold and lost the charge for good.
    from datetime import datetime, timedelta, timezone

    job = _job(params={"workflow_run_id": "run_wf_1", "generation_id": "gen_failed"})
    calls = finalize(job)
    charged = []

    async def broken_meter_usage(_db, _event, **_kwargs):
        raise RuntimeError("ledger write failed")

    async def working_meter_usage(_db, event, *, scope=None, price=None, strict=False, charge=True, reservation=None):
        charged.append((price.cost_usd, reservation))
        return metering.MeterResult(price=price, credits=1, recorded=True, charged=True)

    async def no_payer(_db, _job):
        return None

    monkeypatch.setattr(media_tasks, "_bill_usage", _REAL_BILL_USAGE)
    monkeypatch.setattr(media_tasks, "_media_job_payer", no_payer)
    monkeypatch.setattr(metering, "meter_usage", broken_meter_usage)
    result = video_adapters.apply_provider_usage(
        {"error": "Provider failed: content blocked"},
        {"cost_usd": 0.25, "prompt_tokens": 3, "completion_tokens": 20_000},
    )

    await media_tasks._finalize_video_job(job.id, result)

    assert job.status == "failed"
    assert calls.released == []
    assert calls.consumed == []

    monkeypatch.setattr(metering, "meter_usage", working_meter_usage)
    job.completed_at = datetime.now(timezone.utc) - timedelta(days=1)

    assert await media_tasks.reconcile_lapsed_media_reservation(job.id) == "charged"
    # The charge settles the job's hold itself (the writer consumes it by the
    # credits charged), so the reconciler consumes nothing on its own.
    assert charged == [(pytest.approx(0.24), metering.ReservationRef("media_job", job.id, if_missing="charge"))]
    assert calls.consumed == []
    assert calls.released == []


@pytest.mark.asyncio
async def test_a_clip_charged_after_its_run_settled_updates_that_runs_usage_summary(finalize, monkeypatch):
    # Catches: a late media charge leaving its settled run's usage summary short of the clip.
    from packages.core.services import workflow_run_usage

    job = _job(status="completed", params={"workflow_run_id": "run_wf_late"})
    finalize(job)
    refreshed = []

    async def working_meter_usage(_db, _event, *, price=None, **_kwargs):
        return metering.MeterResult(price=price, credits=1, recorded=True, charged=True)

    async def refresh(_db, run_id):
        refreshed.append(run_id)

    async def no_payer(_db, _job):
        return None

    monkeypatch.setattr(media_tasks, "_media_job_payer", no_payer)
    monkeypatch.setattr(metering, "meter_usage", working_meter_usage)
    monkeypatch.setattr(workflow_run_usage, "refresh_usage_summary_if_settled", refresh)

    assert await _REAL_BILL_USAGE(job, cost_usd=0.25, pricing_source="gateway") is True
    assert refreshed == ["run_wf_late"]


@pytest.mark.asyncio
async def test_a_lapsed_hold_of_a_charged_failed_video_consumes_the_credits_it_was_charged(finalize, monkeypatch):
    # Catches: a failed job settling its hold at its creation estimate
    # (``job.credits``) instead of what its charge took.
    from datetime import datetime, timedelta, timezone

    job = _job(
        status="failed", cost_usd=0.24, credits=700, completed_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    calls = finalize(job)

    async def charged(_db, _job_id):
        return usage_service.media_cost_credits(0.24)

    monkeypatch.setattr(media_tasks, "_video_charge_credits", charged)

    assert await media_tasks.reconcile_lapsed_media_reservation(job.id) == "settled"
    assert calls.consumed == [(job.id, usage_service.media_cost_credits(0.24))]


@pytest.mark.asyncio
async def test_failed_platform_video_with_generation_id_but_no_reported_cost_logs_unknown_cost(finalize):
    job = _job(params={"workflow_run_id": "run_wf_1", "generation_id": "gen_failed"})
    calls = finalize(job)

    await media_tasks._finalize_video_job(job.id, {"error": "Provider failed"})

    assert job.status == "failed"
    assert job.cost_usd is None
    assert calls.unknown == [(job.id, "unknown")]
    assert calls.bill == []
    assert [job_id for job_id, _reason in calls.released] == [job.id]


@pytest.mark.asyncio
async def test_failed_video_that_never_reached_the_gateway_records_no_cost(finalize):
    job = _job(params={"workflow_run_id": "run_wf_1"})
    calls = finalize(job)

    await media_tasks._finalize_video_job(job.id, {"error": "Provider connection timed out."})

    assert job.status == "failed"
    assert job.cost_usd is None
    assert calls.bill == []
    assert calls.unknown == []
    assert [job_id for job_id, _reason in calls.released] == [job.id]


@pytest.mark.asyncio
async def test_failed_own_key_video_that_reached_its_provider_records_byok_tokens_only(finalize):
    job = _job(byok=True, params={"generation_id": "gen_own_key"})
    calls = finalize(job)

    await media_tasks._finalize_video_job(job.id, {"error": "Provider failed"})

    # The provider bills the user: a BYOK row with no cost and no credit.
    assert calls.bill == [{
        "cost_usd": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "pricing_source": "unknown",
        "byok_estimate_usd": None,
    }]
    assert calls.unknown == []
    assert calls.released == []


@pytest.fixture
def token_rows(monkeypatch):
    """Run the real BYOK recording path on a fake session, capturing the token rows and any credit rows."""
    import packages.core.database as database

    session = _Session(None)
    logged = []

    async def log_token_usage(_db, entity_id, model, prompt_tokens, completion_tokens, total_tokens, **kwargs):
        # The metering writer passes the model and token counts positionally.
        logged.append({
            "model": model, "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "total_tokens": total_tokens, **kwargs,
        })

    async def no_payer(_db, _job):
        return None

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(usage_service, "log_token_usage", log_token_usage)
    monkeypatch.setattr(media_tasks, "_media_job_payer", no_payer)
    return SimpleNamespace(logged=logged, session=session)


@pytest.mark.asyncio
async def test_completed_own_key_video_records_provider_tokens_and_an_estimate(finalize):
    job = _job(byok=True)
    calls = finalize(job)
    result = video_adapters.apply_provider_usage(
        {"result_url": "/clip.mp4", "cost_usd": 0.69504, "completion_tokens": 57_920, "pricing_source": "estimated"},
        {"cost_usd": None, "prompt_tokens": 4, "completion_tokens": 900},
    )

    await media_tasks._finalize_video_job(job.id, result)

    # 900 official output tokens at $12 per 1M.
    assert calls.bill == [{
        "cost_usd": None,
        "prompt_tokens": 4,
        "completion_tokens": 900,
        "pricing_source": "byok_estimate",
        "byok_estimate_usd": pytest.approx(0.0108),
    }]
    assert calls.unknown == []
    assert calls.released == []


@pytest.mark.asyncio
async def test_own_key_thinking_tokens_are_recorded_as_provider_output(finalize):
    job = _job(byok=True)
    calls = finalize(job)
    result = video_adapters.apply_provider_usage(
        {"result_url": "/clip.mp4"},
        video_adapters.provider_video_usage({"usage": OMNI_CALL_USAGE}),
    )

    await media_tasks._finalize_video_job(job.id, result)

    assert calls.bill == [{
        "cost_usd": None,
        "prompt_tokens": 29,
        "completion_tokens": 18_341,
        "pricing_source": "byok_estimate",
        "byok_estimate_usd": pytest.approx(0.220092),
    }]


@pytest.mark.asyncio
async def test_own_key_video_without_provider_usage_is_estimated_and_flagged(finalize):
    job = _job(byok=True)
    calls = finalize(job)
    result = {"result_url": "/clip.mp4", **media_tasks._estimated_video_usage(OMNI, 3, "720p")}

    await media_tasks._finalize_video_job(job.id, result)

    # Estimated tokens are not a provider count, so the row keeps no cost.
    assert calls.bill == [{
        "cost_usd": None,
        "prompt_tokens": 0,
        "completion_tokens": 17_376,
        "pricing_source": "estimated",
        "byok_estimate_usd": None,
    }]


@pytest.mark.asyncio
async def test_own_key_omni_video_writes_an_estimated_byok_token_row_and_no_credit(token_rows):
    job = _job(byok=True)
    result = {
        "result_url": "/clip.mp4",
        "provider_usage": {"cost_usd": None, "prompt_tokens": 29, "completion_tokens": 23_988},
    }

    await media_tasks._record_own_key_video(job, result, reached_gateway=True)

    assert len(token_rows.logged) == 1
    row = token_rows.logged[0]
    # 23,988 official output tokens at $12 per 1M, the BYOK estimate.
    assert row["cost_usd"] == pytest.approx(0.287856)
    assert row["pricing_source"] == "byok_estimate"
    assert row["billing_mode"] == "byok"
    assert row["completion_tokens"] == 23_988
    # Nothing is charged: no credit row was added to the session.
    assert token_rows.session.added == []


@pytest.mark.asyncio
async def test_own_key_unpriced_video_keeps_a_null_cost(token_rows):
    job = _job(byok=True, model="acme/unpriced-video")
    result = {
        "result_url": "/clip.mp4",
        "provider_usage": {"cost_usd": None, "prompt_tokens": 4, "completion_tokens": 900},
    }

    await media_tasks._record_own_key_video(job, result, reached_gateway=True)

    assert len(token_rows.logged) == 1
    assert token_rows.logged[0]["cost_usd"] is None
    assert token_rows.logged[0]["pricing_source"] == "provider_usage"
    assert token_rows.session.added == []


@pytest.mark.asyncio
async def test_own_key_row_is_byok_with_no_charge_and_no_estimate_when_none_is_given(monkeypatch):
    import packages.core.database as database

    recorded = []

    async def record(_db, event, *, scope=None, price=None, strict=False, charge=True, reservation=None):
        recorded.append({"event": event, "scope": scope, "price": price})
        return metering.MeterResult(price=price, credits=0, recorded=False, charged=False)

    async def no_payer(_db, _job):
        return None

    monkeypatch.setattr(database, "async_session", lambda: _Session(None))
    monkeypatch.setattr(metering, "meter_usage", record)
    monkeypatch.setattr(media_tasks, "_media_job_payer", no_payer)

    await media_tasks._bill_usage(
        _job(byok=True), cost_usd=None, prompt_tokens=29, completion_tokens=18_341, pricing_source="provider_usage",
    )

    assert recorded[-1]["event"].byok is True
    assert recorded[-1]["price"].cost_usd is None
    assert recorded[-1]["price"].estimate_usd is None
    assert recorded[-1]["event"].completion_tokens == 18_341
    assert recorded[-1]["price"].basis == "provider_usage"


@pytest.mark.asyncio
async def test_failed_own_key_video_that_never_reached_its_provider_records_nothing(finalize):
    job = _job(byok=True, params={})
    calls = finalize(job)

    await media_tasks._finalize_video_job(job.id, {"error": "Provider connection timed out."})

    assert calls.bill == []
    assert calls.unknown == []


@pytest.mark.asyncio
async def test_video_usage_is_attributed_to_the_owning_run_and_task_not_the_media_job(monkeypatch):
    import packages.core.database as database

    recorded = []

    async def record(_db, event, *, scope=None, price=None, strict=False, charge=True, reservation=None):
        recorded.append({"event": event, "scope": scope, "price": price})
        return metering.MeterResult(price=price, credits=1, recorded=True, charged=not event.byok)

    async def no_payer(_db, _job):
        return None

    monkeypatch.setattr(database, "async_session", lambda: _Session(None))
    monkeypatch.setattr(metering, "meter_usage", record)
    monkeypatch.setattr(media_tasks, "_media_job_payer", no_payer)

    assert await media_tasks._bill_usage(
        _job(params={"run_id": "run_from_run_id"}), cost_usd=0.1, pricing_source="estimated",
    ) is True
    assert recorded[-1]["scope"].operation_id == "run_from_run_id"
    assert recorded[-1]["event"].media_job_id == "job_media_1"
    assert recorded[-1]["event"].byok is False
    assert recorded[-1]["price"].basis == "estimated"
    assert recorded[-1]["price"].cost_usd == pytest.approx(0.1)

    assert recorded[-1]["scope"].task_id is None

    await media_tasks._bill_usage(
        _job(params={"workflow_run_id": "run_wf_1", "run_id": "run_other", "task_id": "task_video"}),
        cost_usd=0.1, pricing_source="estimated",
    )
    assert recorded[-1]["scope"].operation_id == "run_wf_1"
    # The worker has no billing context; the job names the Task that started it.
    assert recorded[-1]["scope"].task_id == "task_video"


@pytest.mark.asyncio
async def test_video_is_billed_to_the_scope_archived_on_its_job(monkeypatch):
    import packages.core.database as database

    recorded = []

    async def record(_db, event, *, scope=None, price=None, strict=False, charge=True, reservation=None):
        recorded.append(scope)
        return metering.MeterResult(price=price, credits=1, recorded=True, charged=True)

    async def no_payer(_db, _job):
        return None

    monkeypatch.setattr(database, "async_session", lambda: _Session(None))
    monkeypatch.setattr(metering, "meter_usage", record)
    monkeypatch.setattr(media_tasks, "_media_job_payer", no_payer)
    archived = {"entity_id": "entity_media", "workspace_id": "ws_other", "operation_id": "run_a", "task_id": "task_a"}
    # The legacy keys stay for notifications and wakeups; the archive refines the run and Task.
    params = {"usage_scope": archived, "workspace_id": "ws_job", "workflow_run_id": "run_legacy", "task_id": "task_legacy"}

    await media_tasks._bill_usage(_job(params=params), cost_usd=0.1, pricing_source="estimated")

    # The Workspace is the job's own, as for every hold: its reservation was resolved for it.
    assert (recorded[-1].workspace_id, recorded[-1].operation_id, recorded[-1].task_id) == ("ws_job", "run_a", "task_a")


@pytest.mark.asyncio
@pytest.mark.parametrize("archived", ["not-a-scope", {"task_id": "task_archived"}])
async def test_a_malformed_archived_scope_still_bills_the_jobs_own_scope(monkeypatch, archived):
    # Catches: a malformed archive raising in the scope lookup, which made the
    # worker treat the charge as failed and release the hold unbilled.
    import packages.core.database as database

    recorded = []

    async def record(_db, event, *, scope=None, price=None, strict=False, charge=True, reservation=None):
        recorded.append(scope)
        return metering.MeterResult(price=price, credits=1, recorded=True, charged=True)

    async def payer(_db, _job):
        return "entity_payer"

    monkeypatch.setattr(database, "async_session", lambda: _Session(None))
    monkeypatch.setattr(metering, "meter_usage", record)
    monkeypatch.setattr(media_tasks, "_media_job_payer", payer)
    params = {"usage_scope": archived, "workspace_id": "ws_job", "workflow_run_id": "run_job", "task_id": "task_job"}

    assert await media_tasks._bill_usage(_job(params=params), cost_usd=0.1, pricing_source="estimated") is True

    scope = recorded[-1]
    assert (scope.entity_id, scope.workspace_id, scope.payer_entity_id, scope.operation_id) == (
        "entity_media", "ws_job", "entity_payer", "run_job",
    )
    # The archive's usable fields still apply.
    assert scope.task_id == ("task_archived" if isinstance(archived, dict) else "task_job")


@pytest.mark.asyncio
async def test_a_video_job_created_in_a_billing_context_archives_its_run_and_task():
    from packages.core.ai.runtime import runtime_llm_billing_context
    from packages.core.ai.tools.extended_tools import _media_job_usage_scope

    tool = SimpleNamespace(workspace_id="ws_a", agent_id="agent_a", conversation_id=None, workflow_run_id=None, task_id=None)
    async with runtime_llm_billing_context(
        "entity_media", user_id="user_a", workspace_id="ws_a", payer_entity_id="entity_payer",
        operation_id="run_ctx", task_id="task_ctx",
    ):
        archived = _media_job_usage_scope("entity_media", "user_a", tool, kind="video")
        # The tool's own run and Task name the job's when it has them.
        own = _media_job_usage_scope(
            "entity_media", "user_a", SimpleNamespace(**{**vars(tool), "workflow_run_id": "run_wf", "task_id": "task_wf"}),
            kind="video",
        )

    assert archived == {
        "entity_id": "entity_media", "workspace_id": "ws_a", "user_id": "user_a", "agent_id": "agent_a",
        "operation_id": "run_ctx", "task_id": "task_ctx",
    }
    # The payer stays pinned by the reservation, not the public job params.
    assert "payer_entity_id" not in archived
    assert (own["operation_id"], own["task_id"]) == ("run_wf", "task_wf")
    scope = media_tasks._video_usage_scope(_job(params={"usage_scope": archived}), "entity_payer")
    assert (scope.operation_id, scope.task_id, scope.payer_entity_id) == ("run_ctx", "task_ctx", "entity_payer")


@pytest.mark.asyncio
async def test_a_video_job_archives_the_workspace_its_reservation_was_resolved_for():
    from packages.core.ai.runtime import runtime_llm_billing_context
    from packages.core.ai.tools.extended_tools import _media_job_usage_scope

    tool = SimpleNamespace(workspace_id="ws_tool", agent_id=None, conversation_id=None, workflow_run_id=None, task_id=None)
    async with runtime_llm_billing_context(
        "entity_media", user_id="user_ctx", workspace_id="ws_ctx", operation_id="run_ctx", task_id="task_ctx",
    ):
        archived = _media_job_usage_scope("entity_media", None, tool, kind="video")
        # With no Workspace of its own, the job keeps none: its reservation was resolved for none.
        none = _media_job_usage_scope("entity_media", None, SimpleNamespace(**{**vars(tool), "workspace_id": None}), kind="video")
        # The tool's own run and Task still name the job's.
        own_run = _media_job_usage_scope(
            "entity_media", None, SimpleNamespace(**{**vars(tool), "workflow_run_id": "run_wf", "task_id": "task_wf"}),
            kind="video",
        )

    # A context for another Workspace lends nothing: not its Workspace, user, run or Task.
    assert archived == {"entity_id": "entity_media", "workspace_id": "ws_tool"}
    assert none == {"entity_id": "entity_media"}
    assert own_run == {"entity_id": "entity_media", "workspace_id": "ws_tool", "operation_id": "run_wf", "task_id": "task_wf"}


@pytest.mark.asyncio
async def test_generation_id_is_stored_on_the_media_job(monkeypatch):
    import packages.core.database as database

    job = _job(params={})

    async def no_broadcast(*_args, **_kwargs):
        return None

    monkeypatch.setattr(database, "async_session", lambda: _Session(job))
    monkeypatch.setattr(media_tasks, "_broadcast_video_progress", no_broadcast)

    await media_tasks._remember_provider_poll(
        job.id, "openrouter", "https://openrouter.ai/api/v1/videos/gen_1", "gen_1",
    )

    assert job.params["generation_id"] == "gen_1"
    assert job.params["provider_poll"]["generation_id"] == "gen_1"


@pytest.mark.asyncio
async def test_own_key_image_tool_records_estimate_without_debit(monkeypatch):
    import packages.core.database as database
    from packages.core.ai.tools import extended_tools

    from packages.core.services import model_pricing_gateway
    from packages.core.services.metering import UsageEvent

    session = _Session(None)
    logged = []

    async def log(_db, _entity_id, _model, _prompt, _completion, total_tokens, **kwargs):
        logged.append({**kwargs, "total_tokens": total_tokens})

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(usage_service, "log_token_usage", log)
    monkeypatch.setattr(
        model_pricing_gateway, "image_call_cost_usd", lambda model, usage, size="": (0.03568, "official_tokens"),
    )
    await extended_tools._meter_media(
        UsageEvent(
            kind="image", model="openai/gpt-image-2", source="tool:image", byok=True, units=1,
            prompt_tokens=100, completion_tokens=200,
        ),
        entity_id="entity", user_id="user",
    )

    assert session.added == []
    assert len(logged) == 1
    assert logged[0]["billing_mode"] == "byok"
    assert logged[0]["cost_usd"] == pytest.approx(0.03568)
    assert logged[0]["total_tokens"] == 300
