"""One metering layer for every LLM, media and direct-credit charge.

A caller reports what a provider call used (``UsageEvent``). ``meter_usage``
prices it, takes its attribution from the bound billing context or an archived
``UsageScope``, and writes it through ``_write_usage``: the only function that
writes usage rows and moves credits, counters and budgets.
"""
from __future__ import annotations

import dataclasses
import logging
from dataclasses import asdict, dataclass, fields
from typing import Any, Literal, Mapping, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.services.credit_reservations import CreditReservationError

logger = logging.getLogger(__name__)


class UsageScopeMissing(RuntimeError):
    """A charge with no billing context and no archived scope: nobody to bill."""


class ReservationSettlementError(CreditReservationError):
    """The hold is missing, belongs to another Workspace or entity, or is in no state to settle.

    A ``CreditReservationError``, so callers that catch reservation failures
    keep catching it.
    """


@dataclass(frozen=True)
class ReservationRef:
    """The credit hold a charge settles: consumed by the credits written, once."""

    source_kind: str
    source_id: str
    # A platform charge with no hold row: "raise" (default) refuses; "charge" bills
    # the scope's payer without a hold (a media job whose hold was purged or lapsed).
    if_missing: Literal["raise", "charge"] = "raise"


@dataclass(frozen=True)
class UsageScope:
    """Who a charge belongs to: the data owner, who pays, and where it was spent."""

    entity_id: str
    payer_entity_id: Optional[str] = None
    workspace_id: Optional[str] = None
    user_id: Optional[str] = None
    agent_id: Optional[str] = None
    conversation_id: Optional[str] = None
    operation_id: Optional[str] = None
    task_id: Optional[str] = None
    workflow_run_id: Optional[str] = None
    step_id: Optional[str] = None
    test_run_id: Optional[str] = None

    def to_params(self) -> dict[str, str]:
        """The scope as JSON-safe params, for work that settles later (jobs, holds)."""
        return {key: value for key, value in asdict(self).items() if value}

    @classmethod
    def from_params(cls, data: Mapping[str, Any] | None) -> "UsageScope":
        values = {
            field.name: (str((data or {}).get(field.name) or "").strip() or None)
            for field in fields(cls)
        }
        if not values["entity_id"]:
            raise UsageScopeMissing("archived usage scope has no entity_id")
        return cls(**values)


_PINNED_BY_HOLD = frozenset({"entity_id", "payer_entity_id", "workspace_id"})

_EXECUTION_FIELDS = ("workflow_run_id", "step_id", "task_id", "test_run_id")


def with_execution_scope(scope: UsageScope) -> UsageScope:
    """``scope`` with the run, step, Task and test run it leaves empty taken from the execution scope.

    Usage billed to another Workspace than the one the work runs in (an inline
    delegation rebinds billing, not the execution scope) takes nothing: that
    run, step and Task are not its own. A step is taken only with its own run.
    """
    from packages.core.execution_scope import current_scope

    execution = current_scope()
    if execution.workspace_id and scope.workspace_id and execution.workspace_id != scope.workspace_id:
        return scope
    gaps = {
        name: getattr(execution, name)
        for name in _EXECUTION_FIELDS
        if getattr(scope, name) is None and getattr(execution, name)
    }
    if scope.workflow_run_id not in (None, execution.workflow_run_id):
        gaps.pop("step_id", None)
    return dataclasses.replace(scope, **gaps) if gaps else scope


def overlay_archived_scope(base: UsageScope, archived: Any) -> UsageScope:
    """``base`` with an archived scope's non-empty fields laid over it.

    ``base`` is the scope a hold's own fields give. The archive refines it and
    never replaces it: an archive that is not a mapping is logged and ignored,
    and one naming another entity is logged and its usable fields still apply.
    The data owner, payer and Workspace are never taken from the archive; the
    hold pins them.
    """
    if archived is None:
        return base
    if not isinstance(archived, Mapping):
        logger.warning("metering.archived_scope_unusable type=%s; using the hold's own scope", type(archived).__name__)
        return base
    archived_entity = str(archived.get("entity_id") or "").strip()
    if archived_entity and archived_entity != base.entity_id:
        logger.warning("metering.archived_scope_entity_mismatch; keeping the hold's entity")
    overlay = {
        field.name: value
        for field in fields(UsageScope)
        if field.name not in _PINNED_BY_HOLD
        and (value := str(archived.get(field.name) or "").strip())
    }
    return dataclasses.replace(base, **overlay)


def current_usage_scope() -> UsageScope | None:
    """The bound billing context as a scope; ``None`` outside any context.

    It ignores the context's ``suppress`` flag: a caller that skips billing for
    a suppressed context must keep checking it itself.
    """
    from packages.core.ai.runtime.billing import runtime_current_billing_context

    ctx = runtime_current_billing_context()
    if ctx is None or not getattr(ctx, "entity_id", None):
        return None
    return with_execution_scope(UsageScope(
        entity_id=ctx.entity_id,
        payer_entity_id=ctx.payer_entity_id,
        workspace_id=ctx.workspace_id,
        user_id=ctx.user_id,
        agent_id=ctx.agent_id,
        conversation_id=ctx.conversation_id,
        operation_id=ctx.operation_id,
        task_id=ctx.task_id,
    ))


def tool_usage_scope(
    *,
    entity_id: str,
    workspace_id: str | None = None,
    user_id: str | None = None,
    agent_id: str | None = None,
    conversation_id: str | None = None,
    kind: str,
) -> UsageScope:
    """The scope an in-loop tool call is billed to.

    The bound billing context wins wherever it says something; the tool's own
    runtime fields fill its gaps. With no context, or one for another entity,
    the tool's own scope is used and the fallback is logged so the entry point
    can be fixed to bind a context. ``kind`` only labels that log.
    """
    own = UsageScope(
        entity_id=entity_id, workspace_id=workspace_id, user_id=user_id or None,
        agent_id=agent_id, conversation_id=conversation_id,
    )
    ctx = current_usage_scope()
    if ctx is None:
        logger.warning("metering.unbound_context tool media kind=%s; using the tool's own scope", kind)
        return with_execution_scope(own)
    if ctx.entity_id != entity_id:
        logger.warning("metering.scope_mismatch tool media kind=%s; using the tool's own scope", kind)
        return with_execution_scope(own)
    gaps = {
        name: getattr(own, name)
        for name in ("workspace_id", "user_id", "agent_id", "conversation_id")
        if getattr(ctx, name) is None
    }
    if gaps.get("workspace_id"):
        # A payer pinned without a Workspace must not be paired with a Workspace filled from the tool.
        gaps["payer_entity_id"] = None
    return dataclasses.replace(ctx, **gaps)


@dataclass(frozen=True)
class VideoInputs:
    """What a video job's price depends on beyond its model and tokens."""

    resolution: str = "720p"
    has_video_input: bool = False
    list_cost_usd: Optional[float] = None   # the adapter's catalog estimate for the clip
    list_pricing_source: Optional[str] = None  # the adapter's verdict: estimated / unpriced / unknown
    failed: bool = False


@dataclass(frozen=True)
class UsageEvent:
    """What one provider call used. Callers report this and nothing about who pays."""

    kind: str                       # llm | image | video | audio | tts | whisper | embedding | direct
    model: str
    source: str = "tool"            # token-row source for own-key, LLM and direct calls; the business_type of LLM and direct charges (platform media rows use kind)
    byok: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    provider_usage: Optional[Mapping[str, Any]] = None
    units: int = 0                  # images / seconds / characters / tokens, kept on the credit row
    seconds: Optional[float] = None
    characters: Optional[int] = None
    size: Optional[str] = None
    provider_cost_usd: Optional[float] = None
    credits: Optional[int] = None   # direct charges only
    media_job_id: Optional[str] = None
    duration_ms: Optional[int] = None
    # LLM calls only: what ``usage_service.llm_usage_event`` reads from the provider's usage dict.
    provider: Optional[str] = None
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    audio_input_tokens: int = 0
    audio_output_tokens: int = 0
    cached_audio_input_tokens: int = 0
    context_breakdown: Optional[Mapping[str, Any]] = None
    rounds: Optional[int] = None
    total_tokens: Optional[int] = None      # the provider's total for the token row; prompt + completion when absent
    billing_mode: Optional[str] = None      # route label override: platform / byok / mixed
    api_key_source: Optional[str] = None    # route label override: platform / byok / legacy
    route_pricing_source: Optional[str] = None  # the route the call took (openrouter, official, ...)
    token_row_id: Optional[str] = None      # a pre-generated token row id (a full run's record is filed under it)


@dataclass(frozen=True)
class Price:
    cost_usd: Optional[float]       # None: no price is known, nothing is charged
    basis: Optional[str]
    estimate_usd: Optional[float] = None  # BYOK only: kept on the token row, never charged


@dataclass(frozen=True)
class MeterResult:
    price: Price
    credits: int
    recorded: bool                  # a credit_usage_logs row was written
    charged: bool                   # credits moved
    complete: bool = True           # False: the credit row exists but a best-effort side effect failed
    deduplicated: bool = False      # the hold was already consumed: this settlement wrote nothing
    settled: bool = False           # this call moved its hold from active to consumed, charged or not
    token_row: Optional[Any] = None  # the token_usage_logs row written, when one was
    credit_row: Optional[Any] = None  # the credit_usage_logs row written, when one was


def _price_image(event: UsageEvent) -> Price:
    from packages.core.services import model_pricing_gateway

    cost, basis = model_pricing_gateway.image_call_cost_usd(
        event.model, dict(event.provider_usage or {}), size=event.size or "1024x1024",
    )
    # Flare publishes no per-image price: without official tokens it is unpriced, never guessed.
    if cost is None or cost <= 0 or (event.model == "openai/gpt-image-2.6-flare" and basis != "official_tokens"):
        logger.warning("Image model %s returned no billable usage and has no list price", event.model)
        return Price(None, "unpriced")
    if basis in ("official_per_image", "catalog_per_image"):
        # A per-picture price is per call; a GIF's frames are each one. Token prices already sum every frame.
        cost *= max(1, int(event.units or 0))
    return Price(float(cost), basis)


def _price_audio(event: UsageEvent) -> Price:
    from packages.core.services import model_pricing_gateway

    cost, basis = model_pricing_gateway.audio_call_cost_usd(
        event.model, characters=event.characters, seconds=event.seconds,
    )
    if cost is not None and cost > 0:
        return Price(float(cost), basis)
    if event.provider_cost_usd is not None and event.provider_cost_usd > 0:
        logger.warning("Audio model %s has no price; billing the gateway's reported cost", event.model)
        return Price(float(event.provider_cost_usd), "gateway_cost_fallback")
    return Price(None, "unpriced")


def whisper_token_counts(usage: Mapping[str, Any] | None) -> dict[str, int]:
    """The provider's prompt/completion token counts for a transcription event."""
    usage = usage if isinstance(usage, Mapping) else {}
    return {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
    }


def _price_whisper(event: UsageEvent) -> Price:
    from packages.core.services.voice import whisper

    usage = dict(event.provider_usage) if event.provider_usage else None
    cost = whisper.whisper_cost_usd(float(event.seconds or 0), event.model, usage)
    if not cost or cost <= 0:
        return Price(None, "unpriced")
    if _whisper_priced_on_tokens(event.model, usage):
        return Price(float(cost), "official_tokens")
    from packages.core.services.model_pricing import transcription_usd_per_minute

    # whisper_cost_usd falls back to the whisper-1 rate for a model nothing prices.
    if transcription_usd_per_minute(event.model) is None:
        return Price(float(cost), "estimated")
    return Price(float(cost), "official_seconds")


def _whisper_priced_on_tokens(model: str, usage: Mapping[str, Any] | None) -> bool:
    """Whether ``whisper_cost_usd`` priced this call on the provider's tokens rather than its minutes.

    Mirrors that function: a chat-audio model whose provider usage carried
    tokens is priced on them when the model has a token price.
    """
    if not isinstance(usage, Mapping) or not (usage.get("prompt_tokens") or usage.get("completion_tokens")):
        return False
    from packages.core.services.model_pricing import estimate_token_cost_usd

    details = usage.get("prompt_tokens_details") or {}
    return estimate_token_cost_usd(
        int(usage.get("prompt_tokens") or 0),
        int(usage.get("completion_tokens") or 0),
        model,
        audio_input_tokens=int((details if isinstance(details, dict) else {}).get("audio_tokens") or 0),
        require_price=True,
    ) is not None


def _price_embedding(event: UsageEvent) -> Price:
    from packages.core.services import model_pricing_gateway

    cost = model_pricing_gateway.embedding_cost_usd(event.model, int(event.prompt_tokens or 0))
    return Price(float(cost), "official_tokens") if cost and cost > 0 else Price(None, "unpriced")


def _price_direct(event: UsageEvent) -> Price:
    return Price(event.provider_cost_usd, "direct")


def _price_llm(event: UsageEvent) -> Price:
    """An LLM call's price: given cost, else official tokens, else the gateway's cost."""
    from packages.core.services import usage_service

    usage = {
        **dict(event.provider_usage or {}),
        "prompt_tokens": int(event.prompt_tokens or 0),
        "completion_tokens": int(event.completion_tokens or 0),
        "cache_read": int(event.cache_read_tokens or 0),
        "cache_creation": int(event.cache_creation_tokens or 0),
        "audio_in": int(event.audio_input_tokens or 0),
        "audio_out": int(event.audio_output_tokens or 0),
        "cached_audio_input_tokens": int(event.cached_audio_input_tokens or 0),
        "pricing_source": str(event.route_pricing_source or ""),
        "provider": str(event.provider or ""),
    }
    cost, basis = usage_service.llm_call_cost_usd(usage, event.model)
    return Price(float(cost) if cost is not None else None, basis)


PRICERS = {
    "llm": _price_llm,
    "image": _price_image,
    "audio": _price_audio,
    "tts": _price_audio,
    "whisper": _price_whisper,
    "embedding": _price_embedding,
    "direct": _price_direct,
}


def price_usage(event: UsageEvent) -> Price:
    """The event's price. A BYOK call keeps it as an estimate only."""
    pricer = PRICERS.get(event.kind)
    if pricer is None:
        raise ValueError(f"no pricer for usage kind {event.kind!r}")
    price = pricer(event)
    if event.byok:
        return Price(None, price.basis, estimate_usd=price.cost_usd)
    return price


def video_token_cost(model: str, completion_tokens: Any, inputs: VideoInputs) -> float | None:
    """USD for a clip's output tokens at the model's token price; None when unpriced or uncounted."""
    from packages.core.services import model_pricing_gateway

    return model_pricing_gateway.video_cost_from_tokens(
        model, completion_tokens, inputs.resolution, has_video_input=inputs.has_video_input,
    )


def price_video_job(model: str, provider_usage: Mapping[str, Any] | None, inputs: VideoInputs) -> Price:
    """A platform video job's price: official output tokens, else the clip's list price.

    A failed request with no tokens has no known cost. A gateway-reported cost
    is never billed; it stays in ``provider_usage`` to reconcile against.
    """
    cost = video_token_cost(model, (provider_usage or {}).get("completion_tokens"), inputs)
    if cost is not None:
        return Price(cost, "official_tokens")
    if inputs.failed:
        return Price(None, "unknown")
    return Price(inputs.list_cost_usd, str(inputs.list_pricing_source or "estimated"))


def price_own_key_video(
    model: str, provider_usage: Mapping[str, Any] | None, inputs: VideoInputs, *, completed: bool,
    list_completion_tokens: int = 0,
) -> tuple[Price, int, int]:
    """An own-key video call's estimate, and the prompt/completion tokens its row keeps.

    With provider-reported tokens the row keeps those counts, plus a cost
    estimate when the model has a token price. A completed call without them
    keeps the catalog's estimated completion tokens (``list_completion_tokens``)
    and no cost, priced ``estimated`` unless the catalog called it unpriced or
    unknown. A call that did not complete keeps no tokens.
    """
    usage = provider_usage or {}
    if usage.get("completion_tokens") is not None:
        prompt, completion = int(usage.get("prompt_tokens") or 0), int(usage["completion_tokens"])
        estimate = video_token_cost(model, completion, inputs)
        basis = "byok_estimate" if estimate is not None else "provider_usage"
        return Price(None, basis, estimate_usd=estimate), prompt, completion
    if completed:
        basis = {"unpriced": "unpriced", "unknown": "unknown"}.get(str(inputs.list_pricing_source or ""), "estimated")
        return Price(None, basis), 0, int(list_completion_tokens or 0)
    return Price(None, "unknown"), 0, 0


async def meter_usage(
    db: AsyncSession,
    event: UsageEvent,
    *,
    scope: UsageScope | None = None,
    price: Price | None = None,
    strict: bool = False,
    charge: bool = True,
    reservation: ReservationRef | None = None,
) -> MeterResult:
    """Price, attribute and write one provider call's usage.

    ``scope`` is an archived or entry-built attribution; without it the bound
    billing context is billed. ``price`` is a precomputed price (a video job
    priced when it finished); otherwise the event's kind is priced here.
    ``strict`` raises every failure so the caller can roll back; otherwise a
    failure is logged and the call's result is unaffected. ``charge=False``
    records the call for analytics only: its token row, and nothing billed.
    ``reservation`` is the hold this charge settles: the charge goes to the
    hold's payer and consumes it (``settled``), and a hold already consumed
    writes nothing (``deduplicated``). Settling a hold is always strict. A
    platform charge whose hold row is missing raises, unless the reference says
    ``if_missing="charge"``: then the scope's payer is locked and charged.
    In OSS there is no reservation ledger: ``reservation`` is ignored and the
    call is written like any other.
    """
    if event.kind == "direct" and int(event.credits or 0) <= 0:
        raise ValueError("a direct charge needs positive credits")
    if reservation is not None:
        if not charge:
            raise ValueError("an analytics-only call settles no reservation")
        # A best-effort settlement would consume the hold even when its charge
        # failed, and the charge would be lost: the old settlement was strict too.
        strict = True
    scope = scope or current_usage_scope()
    if scope is None:
        if strict:
            raise UsageScopeMissing(f"{event.kind} usage of {event.model} has no billing context")
        logger.error("metering.unbound_context kind=%s model=%s: usage not recorded", event.kind, event.model)
        return MeterResult(price=Price(None, "unbound"), credits=0, recorded=False, charged=False)
    scope = with_execution_scope(scope)
    if price is None:
        try:
            price = price_usage(event)
        except Exception:
            if strict:
                raise
            logger.warning("metering: pricing failed kind=%s model=%s", event.kind, event.model, exc_info=True)
            price = Price(None, "unpriced")
    return await _write_usage(db, event, price, scope, strict=strict, charge=charge, reservation=reservation)


async def _step(label: str, strict: bool, awaitable) -> bool:
    """Run one ledger step; a best-effort writer logs a failure and goes on.

    Returns whether the step succeeded. Callers wrap a DB step in a savepoint,
    so a failed step rolls back alone and never poisons the caller's transaction.
    """
    try:
        await awaitable
    except Exception:
        if strict:
            raise
        logger.warning("metering: %s failed", label, exc_info=True)
        return False
    return True


async def _in_savepoint(db: AsyncSession, awaitable) -> None:
    """Run one side effect in its own savepoint, so a failure rolls back alone."""
    async with db.begin_nested():
        await awaitable


async def _resolve_payer(db: AsyncSession, scope: UsageScope, *, strict: bool, kind: str) -> str | None:
    """Who pays for ``scope``'s charge; None when nobody may be charged.

    A best-effort writer also gets None when the lookup itself fails (logged);
    a strict one gets the error.
    """
    from packages.core.services.usage_service import _ledger_payer_or_uncharged

    try:
        return await _ledger_payer_or_uncharged(
            db, writer="meter_usage", entity_id=scope.entity_id, workspace_id=scope.workspace_id,
            payer_entity_id=scope.payer_entity_id, strict=strict, operation_id=scope.operation_id,
        )
    except Exception:
        if strict:
            raise
        logger.warning("metering: payer lookup failed kind=%s entity=%s", kind, scope.entity_id, exc_info=True)
        return None


def _llm_credit_split(credits: int, event: UsageEvent) -> tuple[int, int]:
    """Split an LLM charge between input and output in proportion to each side's cost, as the old writer did."""
    if credits <= 0:
        return 0, 0
    from packages.core.services.billing_service import estimate_provider_cost

    common = dict(pricing_source=str(event.route_pricing_source or ""), provider=str(event.provider or ""))
    in_cost = estimate_provider_cost(
        int(event.prompt_tokens or 0), 0, event.model,
        cache_read_tokens=int(event.cache_read_tokens or 0),
        cache_creation_tokens=int(event.cache_creation_tokens or 0),
        audio_input_tokens=int(event.audio_input_tokens or 0),
        cached_audio_input_tokens=int(event.cached_audio_input_tokens or 0), **common,
    ) or 0
    out_cost = estimate_provider_cost(
        0, int(event.completion_tokens or 0), event.model,
        audio_output_tokens=int(event.audio_output_tokens or 0), **common,
    ) or 0
    total = in_cost + out_cost
    input_credit = max(0, min(credits, round(credits * in_cost / total))) if total > 0 else 0
    return input_credit, credits - input_credit


@dataclass(frozen=True)
class _Settlement:
    """What locking a hold found: the active hold to consume, and the payer whose Entity is locked."""

    hold: Any                   # the locked active CreditReservation; None when there is nothing to consume
    payer: str
    deduplicated: bool = False  # the hold was already consumed: write nothing


async def _settle_hold(db: AsyncSession, ref: ReservationRef, scope: UsageScope, *, byok: bool) -> _Settlement:
    """Lock a hold the way reserve/resize do (payer Entity, then the hold) and check it can settle.

    The result's ``hold`` is the locked active hold, or None for a BYOK call
    that reserved nothing or an ``if_missing="charge"`` charge whose hold is
    gone, released or expired (its payer Entity is still locked, so
    settlements of one company keep one lock order). ``deduplicated`` means the hold was
    already consumed: the caller writes nothing, since the hold is the
    idempotency fence for a retried or concurrent settlement.
    """
    from sqlalchemy import select

    from packages.core.models.billing import CreditReservation
    from packages.core.services.credit_reservations import (
        RESERVATION_STATUS_ACTIVE,
        RESERVATION_STATUS_CONSUMED,
        RESERVATION_STATUS_EXPIRED,
        RESERVATION_STATUS_RELEASED,
        _lock_entity,
    )

    query = (
        select(CreditReservation)
        .where(CreditReservation.source_kind == ref.source_kind, CreditReservation.source_id == ref.source_id)
        .order_by(
            (CreditReservation.status == RESERVATION_STATUS_ACTIVE).desc(),
            CreditReservation.created_at.desc(),
            CreditReservation.id.desc(),
        )
    )
    label = f"{ref.source_kind} settlement {ref.source_id!r}"
    # The locked Entity is the payer the hold is held against, so read the
    # hold without a lock first, then lock Entity -> hold as reserve/resize do.
    hold = (await db.execute(query)).scalars().first()
    if hold is None:
        if not byok and ref.if_missing != "charge":
            raise ReservationSettlementError(f"{label} has no durable reservation")
        payer = scope.payer_entity_id
        if payer is None:
            from packages.core.services.billing_payer import TrialSponsorUnavailable
            from packages.core.services.usage_service import _ledger_payer

            try:
                payer = await _ledger_payer(
                    db, entity_id=scope.entity_id, workspace_id=scope.workspace_id, payer_entity_id=None,
                )
            except TrialSponsorUnavailable:
                if not byok:
                    # A charge with no hold bills the payer or nobody, never the data owner instead.
                    raise
                # BYOK charges no credits; only the lock order needs an Entity.
                payer = scope.entity_id
        await _lock_entity(db, payer)
        return _Settlement(None, payer)
    payer = hold.entity_id
    await _lock_entity(db, payer)
    hold = (await db.execute(query.with_for_update().execution_options(populate_existing=True))).scalars().first()
    # The charge must land on the Entity locked above: a hold that changed
    # (or vanished) between the two reads would settle unserialized.
    if hold is None or hold.entity_id != payer:
        raise ReservationSettlementError(f"{label} reservation changed while settling")
    data_owner = (hold.meta or {}).get("data_owner_entity_id")
    if scope.entity_id not in (hold.entity_id, data_owner):
        raise ReservationSettlementError(f"{label} crosses entity scope")
    if (
        ref.if_missing == "charge"
        and hold.status in (RESERVATION_STATUS_RELEASED, RESERVATION_STATUS_EXPIRED)
        and hold.workspace_id in (None, scope.workspace_id)
    ):
        # The hold ended before its work was billed (a recovered job released
        # as unbillable, a purge that released it and detached its Workspace,
        # leaving it NULL). The charge still goes to the payer the hold was
        # taken on; the caller's own fence (not the hold) keeps it from
        # charging twice. The ended hold stays as it is. A hold held for
        # another Workspace falls through and is refused below.
        return _Settlement(None, payer)
    if hold.workspace_id != scope.workspace_id:
        raise ReservationSettlementError(f"{label} crosses entity scope")
    if hold.status == RESERVATION_STATUS_CONSUMED:
        return _Settlement(None, payer, deduplicated=True)
    if hold.status != RESERVATION_STATUS_ACTIVE:
        raise ReservationSettlementError(f"{label} reservation is {hold.status!r}")
    return _Settlement(hold, payer)


async def _consume_hold(db: AsyncSession, hold, result: MeterResult) -> MeterResult:
    """Consume a settled hold by the credits this charge wrote (BYOK, free and unpriced: 0).

    The result says ``settled`` whenever a hold moved from active to consumed,
    whatever it charged.
    """
    if hold is None:
        return result
    from packages.core.services.credit_reservations import consume_reservation

    await consume_reservation(db, reservation_id=hold.id, consumed_credits=result.credits)
    return dataclasses.replace(result, settled=True)


async def _write_usage(
    db: AsyncSession, event: UsageEvent, price: Price, scope: UsageScope, *, strict: bool, charge: bool = True,
    reservation: ReservationRef | None = None,
) -> MeterResult:
    """The only usage writer: token row, credit row, grants, counters, budgets.

    The credit ledger is Cloud-only. In OSS a call keeps its token row and its
    provider cost goes to the Workspace and AI budgets; no credits move.

    A ``reservation`` is settled first (Cloud: holds are a Cloud ledger): its
    payer Entity and the hold are locked, the hold pins the payer, and once
    every row is written the hold is consumed by the credits charged.
    """
    from packages.core.constants.plans import is_cloud
    from packages.core.models.base import generate_ulid
    from packages.core.models.billing import CreditUsageLog
    from packages.core.services.usage_service import log_token_usage, media_cost_credits

    hold = None
    if reservation is not None and is_cloud():
        settlement = await _settle_hold(db, reservation, scope, byok=event.byok)
        if settlement.deduplicated:
            return MeterResult(price=price, credits=0, recorded=False, charged=False, deduplicated=True)
        hold = settlement.hold
        if hold is not None or not event.byok:
            # The charge goes to the payer the hold was taken on, even if the
            # Workspace's payer changed since. A charge with no hold to consume
            # (``if_missing="charge"``) is pinned to the Entity locked for it,
            # so its payer is resolved once and the locked Entity is the one charged.
            scope = dataclasses.replace(scope, payer_entity_id=settlement.payer)

    llm = event.kind == "llm"
    prompt, completion = int(event.prompt_tokens or 0), int(event.completion_tokens or 0)
    if llm and not (prompt or completion or event.total_tokens) and not (
        (price.cost_usd or 0) > 0 or (price.estimate_usd or 0) > 0
    ):
        # An LLM call that used no tokens and costs nothing never reached the
        # provider: it writes nothing, and a hold it settles is consumed at zero
        # (releasing its credit). A call that carries a cost (a self-report, a
        # precomputed price) is written even without tokens.
        return await _consume_hold(db, hold, MeterResult(price=price, credits=0, recorded=False, charged=False))

    # 1. The token row: every call, platform or own-key. The data owner keeps it.
    # A savepoint keeps a failed row from poisoning the transaction. Beside a
    # platform media charge it is analytics, so only a BYOK or uncharged call
    # (where it is the call's only record) fails strictly there; a platform charge below
    # still lands. An LLM call's row fails strictly either way, as it always did.
    # A platform media row's source is the credit row's business_type: the
    # usage page joins the two on that string, so one call shows as one line.
    # Own-key, direct and LLM rows keep the caller's source.
    token_source = event.source if (llm or event.byok or event.kind == "direct") else event.kind
    route = "byok" if event.byok else "platform"
    if llm:
        # An LLM row keeps the route the call took, not the price basis. A BYOK
        # call nothing prices says so rather than carrying a made-up estimate.
        # A caller that does not know the route (a service that calls the
        # provider itself) still knows whose key paid, so the row says that.
        token_pricing = (
            "byok_unpriced" if event.byok and price.estimate_usd is None
            else str(event.route_pricing_source or event.api_key_source or route)
        )
        token_duration = int(event.duration_ms or 0)
    else:
        token_pricing = price.basis
        token_duration = int(event.duration_ms) if event.duration_ms else None

    token_row = None
    credit_row = None

    async def _token_row():
        nonlocal token_row
        async with db.begin_nested():
            entry = await log_token_usage(
                db, scope.entity_id, event.model, prompt, completion,
                int(event.total_tokens or 0) or prompt + completion,
                workspace_id=scope.workspace_id, agent_id=scope.agent_id, user_id=scope.user_id,
                conversation_id=scope.conversation_id, provider=event.provider,
                cache_read_tokens=int(event.cache_read_tokens or 0),
                cache_creation_tokens=int(event.cache_creation_tokens or 0),
                context_breakdown=dict(event.context_breakdown) if event.context_breakdown is not None else None,
                cost_usd=price.estimate_usd if event.byok else price.cost_usd,
                duration_ms=token_duration, rounds=event.rounds, source=token_source,
                billing_mode=str(event.billing_mode or route),
                api_key_source=str(event.api_key_source or route),
                pricing_source=token_pricing, operation_id=scope.operation_id,
                media_job_id=event.media_job_id, task_id=scope.task_id,
                workflow_run_id=scope.workflow_run_id, step_id=scope.step_id, test_run_id=scope.test_run_id,
                entry_id=event.token_row_id,
            )
        token_row = entry  # only once its savepoint has released
    await _step("token row", strict and (event.byok or llm or not charge), _token_row())

    async def _done(result: MeterResult) -> MeterResult:
        return await _consume_hold(
            db, hold, dataclasses.replace(result, token_row=token_row, credit_row=credit_row),
        )

    if event.byok or not charge:
        # The provider bills the user, or the call is analytics only: no credit row, no budget movement.
        return await _done(MeterResult(price=price, credits=0, recorded=False, charged=False))

    from packages.core.budget import accumulate_workspace_ai_cost
    from packages.core.services.plan_enforcement import record_ai_cost

    if not is_cloud():
        # OSS has no credit ledger. The payer's AI budget and the Workspace
        # budget still count the provider cost, as the LLM writer always did.
        complete = True
        if price.cost_usd and price.cost_usd > 0:
            payer = await _resolve_payer(db, scope, strict=strict, kind=event.kind)
            if payer:
                if scope.workspace_id:
                    complete &= await _step("workspace budget", strict, _in_savepoint(db, accumulate_workspace_ai_cost(
                        db, workspace_id=scope.workspace_id, cost_usd=float(price.cost_usd),
                    )))
                complete &= await _step("AI budget", strict, _in_savepoint(
                    db, record_ai_cost(db, payer, float(price.cost_usd), event.model),
                ))
        return MeterResult(
            price=price, credits=0, recorded=False, charged=False, complete=complete, token_row=token_row,
        )

    if event.kind == "direct":
        credits = int(event.credits or 0)
    elif llm:
        from packages.core.services.billing_service import usd_to_credits

        credits = usd_to_credits(price.cost_usd) if price.cost_usd and price.cost_usd > 0 else 0
    else:
        credits = media_cost_credits(price.cost_usd) if price.cost_usd and price.cost_usd > 0 else 0

    # 2. The credit row, on the payer. An unpriced call keeps a zero-credit, flagged row.
    payer = await _resolve_payer(db, scope, strict=strict, kind=event.kind)
    if payer is None:
        return await _done(MeterResult(price=price, credits=0, recorded=False, charged=False))
    if event.kind == "direct":
        from packages.core.models.user import Entity

        if await db.get(Entity, payer) is None:
            raise ValueError(f"entity {payer!r} not found")
    if llm:
        # The old LLM ledger row: credits split by each side's cost, tokens as
        # counted, and no price basis on a priced row. The split is analytics:
        # a best-effort writer that cannot work it out still charges the total.
        try:
            input_credit, output_credit = _llm_credit_split(credits, event)
        except Exception:
            if strict:
                raise
            logger.warning("metering: LLM credit split failed model=%s", event.model, exc_info=True)
            input_credit, output_credit = 0, credits
        direct_credit, total_tokens, business_type = 0, prompt + completion, event.source
        row_pricing = None if price.cost_usd is not None else price.basis
    else:
        input_credit, output_credit, direct_credit = 0, 0, credits
        total_tokens = int(event.units or 0)  # the unit count (images, seconds, characters)
        business_type = event.source if event.kind == "direct" else event.kind
        row_pricing = None if event.kind == "direct" else price.basis
    row = CreditUsageLog(
        id=generate_ulid(), entity_id=payer, workspace_id=scope.workspace_id,
        agent_id=scope.agent_id, conversation_id=scope.conversation_id, user_id=scope.user_id,
        operation_id=scope.operation_id, task_id=scope.task_id, media_job_id=event.media_job_id,
        workflow_run_id=scope.workflow_run_id, step_id=scope.step_id, test_run_id=scope.test_run_id,
        token_usage_log_id=token_row.id if token_row is not None else None,
        input_tokens=prompt, output_tokens=completion, total_tokens=total_tokens,
        input_credit=input_credit, output_credit=output_credit, direct_credit=direct_credit, total_credit=credits,
        model=event.model, cost_usd=price.cost_usd, business_type=business_type,
        duration_ms=int(event.duration_ms or 0), pricing_source=row_pricing,
    )
    try:
        async with db.begin_nested():
            if credits > 0:
                from packages.core.services.credit_reservations import _lock_entity

                # credit_usage_logs.entity_id has no FK, so nothing else stops a
                # charge to a hard-deleted payer: refuse it before the credit row
                # is written. This is the same row lock grant allocation takes
                # later in this transaction, so taking it again there is a no-op.
                await _lock_entity(db, payer)
            db.add(row)
            await db.flush()
    except Exception:
        if strict:
            raise
        logger.warning("metering: credit row failed kind=%s", event.kind, exc_info=True)
        return await _done(MeterResult(price=price, credits=0, recorded=False, charged=False))
    credit_row = row  # only once its savepoint has released

    from packages.core.services.entity_settings import increment_entity_settings_counters

    # Plan token limits read the token counters; only LLM tokens ever counted toward them.
    counters = {"used_credits": credits}
    if llm:
        counters.update(used_input_tokens=prompt, used_output_tokens=completion)
    if credits <= 0:
        complete = True
        if llm and price.cost_usd is not None:
            # A free model's call still counts its tokens, as the old LLM writer did.
            complete = await _step("token counters", strict, _in_savepoint(
                db, increment_entity_settings_counters(db, payer, counters),
            ))
        return await _done(
            MeterResult(price=price, credits=0, recorded=True, charged=False, complete=complete),
        )

    # 3. Grants, counters and budgets follow every charge.
    from packages.core.services.billing_service import allocate_credit_usage
    from packages.core.services.credit_service import credits_to_usd

    # Each step runs in its own savepoint: a failed one rolls back alone and the
    # charge row above survives, flagged ``complete=False``.
    complete = True
    complete &= await _step("grant allocation", strict, _in_savepoint(db, allocate_credit_usage(
        db, entity_id=payer, usage_log_id=row.id, amount_credits=credits,
    )))
    complete &= await _step("credit counters", strict, _in_savepoint(
        db, increment_entity_settings_counters(db, payer, counters),
    ))
    if scope.workspace_id:
        complete &= await _step("workspace budget", strict, _in_savepoint(
            db, accumulate_workspace_ai_cost(db, workspace_id=scope.workspace_id, cost_usd=credits_to_usd(credits)),
        ))
    if price.cost_usd and price.cost_usd > 0:
        complete &= await _step("AI budget", strict, _in_savepoint(
            db, record_ai_cost(db, payer, float(price.cost_usd), event.model),
        ))
    return await _done(
        MeterResult(price=price, credits=credits, recorded=True, charged=True, complete=complete),
    )
