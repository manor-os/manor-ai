"""Token usage tracking service — log and query LLM token consumption.

Token, media and direct usage are written by ``metering.meter_usage``. This
module keeps the LLM usage normalisation (``llm_usage_event``), the durable LLM
reservation callbacks, and the low-level row insert (``log_token_usage``).
"""
from __future__ import annotations

import json
import os
import logging
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.plans import is_cloud
from packages.core.models.usage import TokenUsageLog, ToolCallLog
from packages.core.models.base import generate_ulid
from packages.core.services.timezone_utils import user_range_start_utc

if TYPE_CHECKING:
    from packages.core.services.metering import UsageEvent

logger = logging.getLogger(__name__)
_token_usage_context_breakdown_exists: Optional[bool] = None
_token_usage_column_exists: dict[str, bool] = {}

LLM_RESERVATION_MAX_OUTPUT_TOKENS = int(
    os.getenv("CHAT_LLM_RESERVATION_MAX_OUTPUT_TOKENS", "8192") or 8192
)
_CREDIT_RESERVATION_SOURCE_ID_MAX_LENGTH = 100


def _usage_is_byok(usage: dict) -> bool:
    """Return whether normalized usage was produced by a user-owned LLM key."""

    if bool(usage.get("byok")):
        return True
    for key in ("billing_mode", "llm_billing_mode", "api_key_source", "llm_api_key_source"):
        if str(usage.get(key) or "").lower() == "byok":
            return True
    return False


async def _ledger_payer(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str | None,
    payer_entity_id: str | None,
) -> str:
    """Return who a ledger write for ``entity_id``'s data charges.

    A pinned ``payer_entity_id`` must be the data owner or the provider of a
    delivery targeting the Workspace; without one the Workspace's current
    payer is resolved (``TrialSponsorUnavailable`` propagates).
    """
    from packages.core.services.billing_payer import (
        payer_entity_id as resolve_payer,
        validate_payer,
    )

    if payer_entity_id is None:
        return await resolve_payer(db, entity_id, workspace_id)
    if payer_entity_id != entity_id:
        await validate_payer(
            db, entity_id=entity_id, workspace_id=workspace_id, payer_entity_id=payer_entity_id,
        )
    return payer_entity_id


async def _ledger_payer_or_uncharged(
    db: AsyncSession,
    *,
    writer: str,
    entity_id: str,
    workspace_id: str | None,
    payer_entity_id: str | None,
    strict: bool,
    operation_id: str | None = None,
) -> str | None:
    """``_ledger_payer`` for best-effort writers: None when nobody may be charged.

    A trial whose provider is gone, or a pin that no delivery backs, leaves
    the spend uncharged. Strict writers raise instead; best-effort ones log
    it distinctly so an uncharged call is never mistaken for a transient
    billing failure.
    """
    from packages.core.services.billing_payer import TrialSponsorUnavailable

    try:
        return await _ledger_payer(
            db, entity_id=entity_id, workspace_id=workspace_id, payer_entity_id=payer_entity_id,
        )
    except (TrialSponsorUnavailable, ValueError) as exc:
        if strict:
            raise
        logger.warning(
            "%s: trial payer unavailable; usage not charged entity=%s workspace=%s payer=%s operation=%s err=%s",
            writer, entity_id, workspace_id, payer_entity_id, operation_id, exc,
        )
        return None


def _billing_task_id(entity_id: str | None, task_id: str | None) -> str | None:
    """``task_id``, else the Task the bound billing context bills ``entity_id``'s calls to."""
    if task_id:
        return task_id
    from packages.core.ai.runtime.billing import runtime_current_billing_task_id

    return runtime_current_billing_task_id(entity_id)


def llm_usage_event(
    usage: dict, *, source: str, duration_ms: int | None = None, rounds: int | None = None,
) -> "UsageEvent | None":
    """One LLM call's usage dict as a metering event; None when it used no tokens."""
    from packages.core.services.metering import UsageEvent

    def tokens(*keys: str) -> int:
        return int(next((usage.get(key) for key in keys if usage.get(key)), 0) or 0)

    prompt = tokens("prompt_tokens", "prompt")
    completion = tokens("completion_tokens", "completion")
    total = tokens("total_tokens", "total") or (prompt + completion)
    if total == 0:
        return None
    breakdown = (
        usage.get("context_attribution_total")
        or usage.get("context_attribution")
        or usage.get("context_breakdown")
    )
    is_byok = _usage_is_byok(usage)
    return UsageEvent(
        kind="llm", model=str(usage.get("model") or "unknown"), source=source, byok=is_byok,
        prompt_tokens=prompt, completion_tokens=completion, total_tokens=total, provider_usage=usage,
        provider=usage.get("provider") or None,
        cache_read_tokens=tokens("cache_read", "cache_read_input_tokens"),
        cache_creation_tokens=tokens("cache_creation", "cache_creation_input_tokens"),
        audio_input_tokens=tokens("audio_in", "audio_input_tokens"),
        audio_output_tokens=tokens("audio_out", "audio_output_tokens"),
        cached_audio_input_tokens=tokens("cached_audio_input_tokens"),
        context_breakdown=breakdown if isinstance(breakdown, dict) else None,
        rounds=rounds, duration_ms=duration_ms,
        billing_mode=str(
            usage.get("billing_mode") or usage.get("llm_billing_mode") or ("byok" if is_byok else "platform")
        ).lower(),
        api_key_source=str(
            usage.get("api_key_source") or usage.get("llm_api_key_source") or ("byok" if is_byok else "platform")
        ).lower(),
        # The token row keeps the route the call took (openrouter, official, byok, ...).
        route_pricing_source=(
            usage.get("pricing_source")
            or usage.get("llm_pricing_source")
            or usage.get("route_source")
            or usage.get("api_key_source")
            or usage.get("llm_api_key_source")
            or None
        ),
        token_row_id=usage.get("token_usage_log_id") or None,
    )


def _chat_llm_usage(usage: dict) -> dict:
    """A chat call's usage with its BYOK route and provider filled in."""
    from packages.core.ai.runtime import runtime_is_byok_call_active
    from packages.core.services.model_resolver import llm_provider_from_model

    has_explicit_billing_source = any(
        key in usage
        for key in ("byok", "billing_mode", "llm_billing_mode", "api_key_source", "llm_api_key_source")
    )
    if runtime_is_byok_call_active() and not has_explicit_billing_source:
        usage = {
            **usage,
            "byok": True,
            "billing_mode": "byok",
            "llm_billing_mode": "byok",
            "api_key_source": "byok",
            "llm_api_key_source": "byok",
        }
    if "provider" not in usage:
        usage = {**usage, "provider": llm_provider_from_model(usage.get("model"))}
    return usage


def chat_llm_usage_is_byok(usage: dict | None = None) -> bool:
    """Return whether the active chat call or its normalized usage is BYOK."""
    from packages.core.ai.runtime import runtime_is_byok_call_active

    return runtime_is_byok_call_active() or _usage_is_byok(usage or {})


def _usd(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def llm_call_cost_usd(usage: dict, model: str | None = None) -> tuple[float | None, str]:
    """A finished LLM call's provider cost in USD, and what it was priced on.

    1. ``cost_usd`` already worked out from official tokens by the caller.
    2. The call's tokens at the model's price (official registry, else a
       gateway's synced catalog): ``official_tokens``.
    3. Only when nothing prices the model, the gateway's own reported cost:
       ``gateway_cost_fallback``.
    4. Otherwise ``unpriced``: no cost, so no charge, and a warning.
    A gateway's reported cost is never billed while the tokens can be priced.
    """
    usage = usage or {}
    given = _usd(usage.get("cost_usd"))
    if given is not None and given > 0:
        return given, "official_tokens"
    model_name = str(model or usage.get("model") or "") or None
    try:
        from packages.core.services.billing_service import estimate_provider_cost

        cost = estimate_provider_cost(
            int(usage.get("prompt") or usage.get("prompt_tokens") or 0),
            int(usage.get("completion") or usage.get("completion_tokens") or 0),
            model_name,
            pricing_source=str(usage.get("pricing_source") or usage.get("llm_pricing_source") or ""),
            provider=str(usage.get("provider") or ""),
            cache_read_tokens=int(usage.get("cache_read") or usage.get("cache_read_input_tokens") or 0),
            cache_creation_tokens=int(
                usage.get("cache_creation") or usage.get("cache_creation_input_tokens") or 0
            ),
            audio_input_tokens=int(usage.get("audio_in") or usage.get("audio_input_tokens") or 0),
            audio_output_tokens=int(usage.get("audio_out") or usage.get("audio_output_tokens") or 0),
            cached_audio_input_tokens=int(usage.get("cached_audio_input_tokens") or 0),
            require_price=True,
        )
    except Exception:
        logger.warning("llm_call_cost_usd: pricing failed for %s", model_name, exc_info=True)
        cost = None
    if cost is not None:
        return float(cost), "official_tokens"
    gateway = _usd(usage.get("gateway_cost_usd"))
    if gateway is not None and gateway > 0:
        logger.warning("LLM model %s has no price; billing the gateway's reported cost", model_name)
        return gateway, "gateway_cost_fallback"
    logger.warning("LLM model %s has no price and no reported cost; nothing billed", model_name)
    return None, "unpriced"


def chat_llm_usage_to_credits(usage: dict) -> int:
    """Credits a finished chat LLM call costs, on the same price as the ledger."""
    if not usage or not is_cloud():
        return 0
    from packages.core.services.billing_service import usd_to_credits

    cost, _basis = llm_call_cost_usd(usage)
    return usd_to_credits(cost)


def durable_llm_call_source_id(source_prefix: str, round_num: int) -> str:
    """Return a bounded idempotency key for one provider call.

    ``source_prefix`` identifies one *actual loop invocation*. Callers that
    restart a loop after a crash must use a new invocation nonce: the provider
    request may really be sent again and therefore must be charged again. A
    retry of the settlement callback for that same request keeps this key.
    """

    prefix = str(source_prefix or "").strip()
    if not prefix:
        raise ValueError("source_prefix is required")
    candidate = f"{prefix}:{int(round_num)}"
    if len(candidate) <= _CREDIT_RESERVATION_SOURCE_ID_MAX_LENGTH:
        return candidate
    namespace = prefix.partition(":")[0][:20] or "llm"
    digest = sha256(candidate.encode("utf-8")).hexdigest()[:48]
    return f"{namespace}:{digest}:{int(round_num)}"


def build_durable_llm_billing_callbacks(
    *,
    source_prefix: str,
    entity_id: str | None,
    user_id: str | None,
    agent_id: str | None,
    workspace_id: str | None,
    conversation_id: str | None,
    fallback_model: str | None,
    payer_entity_id: str | None = None,
    source: str | None = None,
    operation_id: str | None = None,
    task_id: str | None = None,
):
    """Build per-provider-call reserve/settle callbacks for an agentic loop.

    Whether a call is BYOK is read from the route the call actually took (the
    loop marks it from its metadata, and the call's usage carries it). A saved
    key whose provider cannot serve the model routes to the platform, so the
    caller's view of its keys never makes a platform call free.

    ``payer_entity_id`` pins who pays. Without it the first reservation
    resolves the Workspace's payer and every later round reuses it, so a
    delivery phase change mid-loop cannot split one loop across two payers.

    ``source`` labels each usage row (the caller's billing source; chat when
    omitted). ``operation_id`` ties each row to the run that made the call;
    when omitted the row is tied to its own call.

    Reservations are committed before provider I/O. Settlement, ledger and
    reservation consumption share a later transaction. The reservation row is
    the idempotency fence for duplicate settlement callbacks. BYOK calls do
    not reserve Manor credits; without a reservation their analytics remain
    best-effort and cannot use this fence.

    Child-cost projection intentionally remains outside this helper. Coupling
    child execution locks to the reservation/entity/workspace lock chain needs
    an explicit global lock-order design rather than an arbitrary callback.
    """

    # Validate eagerly, while still deriving the final bounded id per round.
    durable_llm_call_source_id(source_prefix, 0)
    source_ids: dict[int, str] = {}
    pinned_payer: dict[str, str | None] = {"entity_id": payer_entity_id}

    def source_id(round_num: int) -> str:
        return durable_llm_call_source_id(source_prefix, round_num)

    async def reserve_llm_call(
        round_num: int,
        model: str | None,
        messages: list[dict[str, Any]],
        max_tokens: int | None,
    ) -> None:
        call_source_id = source_id(round_num)
        source_ids[round_num] = call_source_id
        if not entity_id or not is_cloud() or chat_llm_usage_is_byok():
            return

        from packages.core.ai.agentic_loop import _estimate_tokens
        from packages.core.ai.llm_client import CreditExhaustedError
        from packages.core.database import async_session
        from packages.core.services.billing_payer import TrialSponsorUnavailable
        from packages.core.services.billing_payer import payer_entity_id as resolve_payer
        from packages.core.services.billing_service import tokens_to_credits
        from packages.core.services.credit_reservations import (
            CreditReservationError,
            TrialCreditReservationError,
            reserve_credits,
        )

        output_tokens = int(max_tokens or 0)
        if output_tokens <= 0:
            output_tokens = LLM_RESERVATION_MAX_OUTPUT_TOKENS
        try:
            estimate = max(
                1,
                int(tokens_to_credits(_estimate_tokens(messages), output_tokens, model)),
            )
            async with async_session() as db:
                if pinned_payer["entity_id"] is None:
                    # Share one payer with the bound billing context, whose
                    # credit preflight gates these same calls.
                    from packages.core.ai.runtime.billing import runtime_current_billing_context

                    bound = runtime_current_billing_context()
                    shared = bound if (
                        bound is not None
                        and bound.entity_id == entity_id
                        and bound.workspace_id == workspace_id
                    ) else None
                    if shared is not None and shared.payer_entity_id:
                        pinned_payer["entity_id"] = shared.payer_entity_id
                    else:
                        try:
                            pinned_payer["entity_id"] = await resolve_payer(db, entity_id, workspace_id)
                        except TrialSponsorUnavailable as exc:
                            raise TrialCreditReservationError() from exc
                        if shared is not None:
                            shared.payer_entity_id = pinned_payer["entity_id"]
                await reserve_credits(
                    db,
                    entity_id=entity_id,
                    payer_entity_id=pinned_payer["entity_id"],
                    amount_credits=estimate,
                    source_kind="chat_llm_call",
                    source_id=call_source_id,
                    reason="LLM call estimate",
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    metadata={
                        "round": round_num, "model": model or "",
                        "task_id": _billing_task_id(entity_id, task_id), "operation_id": operation_id,
                    },
                )
                await db.commit()
        except CreditReservationError as exc:
            raise CreditExhaustedError(str(exc), kind=exc.kind) from exc
        except Exception as exc:
            raise CreditExhaustedError(
                "Unable to reserve credits for this request. Please try again shortly."
            ) from exc

    async def settle_llm_call(
        round_num: int,
        duration_ms: float,
        usage: dict[str, Any],
    ) -> None:
        if not entity_id:
            return

        from packages.core.database import async_session
        from packages.core.services.credit_reservations import (
            resize_reservation_by_source,
        )

        call_source_id = source_ids.pop(round_num, source_id(round_num))
        billed_usage = dict(usage or {})
        billed_usage.setdefault("model", fallback_model or "")
        usage_is_byok = chat_llm_usage_is_byok(billed_usage)
        if usage_is_byok:
            billed_usage.setdefault("byok", True)
            billed_usage.setdefault("billing_mode", "byok")
            billed_usage.setdefault("api_key_source", "byok")
        actual_credits = 0 if usage_is_byok else chat_llm_usage_to_credits(billed_usage)

        if not usage_is_byok and actual_credits > 0:
            # Persist actual provider cost before the ledger write. If the
            # latter fails, an active reservation still blocks escaped spend.
            async with async_session() as db:
                await resize_reservation_by_source(
                    db,
                    source_kind="chat_llm_call",
                    source_id=call_source_id,
                    amount_credits=actual_credits,
                    allow_overdraft=True,
                )
                await db.commit()

        from packages.core.ai.runtime import RUNTIME_CHAT_SOURCE
        from packages.core.services.metering import ReservationRef, UsageEvent, UsageScope, meter_usage

        call_source = source or RUNTIME_CHAT_SOURCE
        cloud = is_cloud()
        if not cloud:
            # OSS has no reservation ledger: native-provider usage is the caller's own key.
            billed_usage.update(byok=True, billing_mode="byok", api_key_source="byok")
        billed = _chat_llm_usage(billed_usage)
        event = llm_usage_event(billed, source=call_source, duration_ms=int(duration_ms)) or UsageEvent(
            # No tokens: the call never reached the provider. Its hold still
            # settles, at zero; in OSS the writer's zero-token guard writes nothing.
            kind="llm", model=str(billed.get("model") or "unknown"), source=call_source,
            byok=_usage_is_byok(billed), duration_ms=int(duration_ms),
        )
        scope = UsageScope(
            entity_id=entity_id,
            # Cloud: the hold pins the payer. OSS: the data owner, who holds the key.
            payer_entity_id=pinned_payer["entity_id"] if cloud else entity_id,
            workspace_id=workspace_id,
            user_id=user_id,
            agent_id=agent_id,
            conversation_id=conversation_id,
            operation_id=operation_id or call_source_id,
            task_id=_billing_task_id(entity_id, task_id),
        )
        async with async_session() as db:
            try:
                await meter_usage(
                    db, event, scope=scope,
                    reservation=ReservationRef("chat_llm_call", call_source_id), strict=True,
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    return reserve_llm_call, settle_llm_call


async def _token_usage_has_context_breakdown(db: AsyncSession) -> bool:
    global _token_usage_context_breakdown_exists
    if _token_usage_context_breakdown_exists is not None:
        return _token_usage_context_breakdown_exists
    if not hasattr(db, "execute"):
        return True
    try:
        result = await db.execute(text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'token_usage_logs' "
            "AND column_name = 'context_breakdown' LIMIT 1"
        ))
        _token_usage_context_breakdown_exists = result.scalar_one_or_none() is not None
        return _token_usage_context_breakdown_exists
    except Exception:
        rollback = getattr(db, "rollback", None)
        if rollback:
            await rollback()
        return False


async def _token_usage_has_column(db: AsyncSession, column_name: str) -> bool:
    if column_name == "context_breakdown":
        return await _token_usage_has_context_breakdown(db)
    if column_name in _token_usage_column_exists:
        return _token_usage_column_exists[column_name]
    if not hasattr(db, "execute"):
        return True
    try:
        result = await db.execute(text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'token_usage_logs' "
            "AND column_name = :column_name LIMIT 1"
        ), {"column_name": column_name})
        exists = result.scalar_one_or_none() is not None
        _token_usage_column_exists[column_name] = exists
        return exists
    except Exception:
        rollback = getattr(db, "rollback", None)
        if rollback:
            await rollback()
        return False


async def log_token_usage(
    db: AsyncSession,
    entity_id: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    *,
    workspace_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    user_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    provider: Optional[str] = None,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    context_breakdown: Optional[dict[str, Any]] = None,
    cost_usd: Optional[float] = None,
    duration_ms: Optional[int] = None,
    rounds: Optional[int] = None,
    source: Optional[str] = None,
    billing_mode: Optional[str] = None,
    api_key_source: Optional[str] = None,
    pricing_source: Optional[str] = None,
    operation_id: Optional[str] = None,
    media_job_id: Optional[str] = None,
    task_id: Optional[str] = None,
    workflow_run_id: Optional[str] = None,
    step_id: Optional[str] = None,
    test_run_id: Optional[str] = None,
    entry_id: Optional[str] = None,
) -> TokenUsageLog:
    """Insert a new token usage log entry.

    ``entry_id`` is an id the caller generated for this one call. Logging the
    same call again keeps the row already written under it.
    """
    given_id, entry_id = entry_id, entry_id or generate_ulid()
    has_context_breakdown = await _token_usage_has_context_breakdown(db)
    has_billing_mode = await _token_usage_has_column(db, "billing_mode")
    has_api_key_source = await _token_usage_has_column(db, "api_key_source")
    has_pricing_source = await _token_usage_has_column(db, "pricing_source")
    has_rounds = await _token_usage_has_column(db, "rounds")
    has_operation_id = await _token_usage_has_column(db, "operation_id")
    has_media_job_id = await _token_usage_has_column(db, "media_job_id")
    has_task_id = await _token_usage_has_column(db, "task_id")
    has_workflow_run_id = await _token_usage_has_column(db, "workflow_run_id")
    has_step_id = await _token_usage_has_column(db, "step_id")
    has_test_run_id = await _token_usage_has_column(db, "test_run_id")
    if not (
        has_context_breakdown
        and has_billing_mode
        and has_api_key_source
        and has_pricing_source
        and has_rounds
        and has_operation_id
        and has_media_job_id
        and has_task_id
        and has_workflow_run_id
        and has_step_id
        and has_test_run_id
    ):
        columns = [
            "id", "entity_id", "workspace_id", "agent_id", "user_id", "conversation_id",
            "model", "provider", "prompt_tokens", "completion_tokens", "total_tokens",
            "cache_read_tokens", "cache_creation_tokens", "cost_usd", "duration_ms", "source",
        ]
        values = [
            ":id", ":entity_id", ":workspace_id", ":agent_id", ":user_id", ":conversation_id",
            ":model", ":provider", ":prompt_tokens", ":completion_tokens", ":total_tokens",
            ":cache_read_tokens", ":cache_creation_tokens", ":cost_usd", ":duration_ms", ":source",
        ]
        params = {
            "id": entry_id,
            "entity_id": entity_id,
            "workspace_id": workspace_id,
            "agent_id": agent_id,
            "user_id": user_id,
            "conversation_id": conversation_id,
            "model": model,
            "provider": provider,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cache_read_tokens": int(cache_read_tokens or 0),
            "cache_creation_tokens": int(cache_creation_tokens or 0),
            "cost_usd": cost_usd,
            "duration_ms": duration_ms,
            "source": source,
        }
        if has_billing_mode:
            columns.append("billing_mode")
            values.append(":billing_mode")
            params["billing_mode"] = billing_mode
        if has_api_key_source:
            columns.append("api_key_source")
            values.append(":api_key_source")
            params["api_key_source"] = api_key_source
        if has_pricing_source:
            columns.append("pricing_source")
            values.append(":pricing_source")
            params["pricing_source"] = pricing_source
        if has_context_breakdown:
            columns.append("context_breakdown")
            values.append(":context_breakdown")
            # A raw-SQL JSON column takes the encoded text; a dict is refused by the driver.
            params["context_breakdown"] = (
                json.dumps(context_breakdown, default=str) if context_breakdown is not None else None
            )
        if has_rounds:
            columns.append("rounds")
            values.append(":rounds")
            params["rounds"] = rounds
        if has_operation_id:
            columns.append("operation_id")
            values.append(":operation_id")
            params["operation_id"] = operation_id
        if has_media_job_id:
            columns.append("media_job_id")
            values.append(":media_job_id")
            params["media_job_id"] = media_job_id
        if has_task_id:
            columns.append("task_id")
            values.append(":task_id")
            params["task_id"] = task_id
        for name, present, value in (
            ("workflow_run_id", has_workflow_run_id, workflow_run_id),
            ("step_id", has_step_id, step_id),
            ("test_run_id", has_test_run_id, test_run_id),
        ):
            if present:
                columns.append(name)
                values.append(f":{name}")
                params[name] = value
        # Column and placeholder names come only from the fixed lists above.
        await db.execute(
            text(
                "INSERT INTO token_usage_logs "
                f"({', '.join(columns)}) VALUES ({', '.join(values)})"  # nosec B608
                + (" ON CONFLICT (id) DO NOTHING" if given_id else "")
            ),
            params,
        )
        return TokenUsageLog(
            id=entry_id,
            entity_id=entity_id,
            workspace_id=workspace_id,
            agent_id=agent_id,
            user_id=user_id,
            conversation_id=conversation_id,
            model=model,
            provider=provider,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=int(cache_read_tokens or 0),
            cache_creation_tokens=int(cache_creation_tokens or 0),
            cost_usd=cost_usd,
            duration_ms=duration_ms,
            source=source,
            billing_mode=billing_mode if has_billing_mode else None,
            api_key_source=api_key_source if has_api_key_source else None,
            pricing_source=pricing_source if has_pricing_source else None,
            rounds=rounds if has_rounds else None,
            operation_id=operation_id if has_operation_id else None,
            media_job_id=media_job_id if has_media_job_id else None,
            task_id=task_id if has_task_id else None,
            workflow_run_id=workflow_run_id if has_workflow_run_id else None,
            step_id=step_id if has_step_id else None,
            test_run_id=test_run_id if has_test_run_id else None,
        )

    entry_kwargs = {
        "id": entry_id,
        "entity_id": entity_id,
        "workspace_id": workspace_id,
        "agent_id": agent_id,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "model": model,
        "provider": provider,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cache_read_tokens": int(cache_read_tokens or 0),
        "cache_creation_tokens": int(cache_creation_tokens or 0),
        "context_breakdown": context_breakdown,
        "cost_usd": cost_usd,
        "duration_ms": duration_ms,
        "source": source,
    }
    if has_billing_mode:
        entry_kwargs["billing_mode"] = billing_mode
    if has_api_key_source:
        entry_kwargs["api_key_source"] = api_key_source
    if has_pricing_source:
        entry_kwargs["pricing_source"] = pricing_source
    if has_rounds:
        entry_kwargs["rounds"] = rounds
    if has_operation_id:
        entry_kwargs["operation_id"] = operation_id
    if has_media_job_id:
        entry_kwargs["media_job_id"] = media_job_id
    if has_task_id:
        entry_kwargs["task_id"] = task_id
    if has_workflow_run_id:
        entry_kwargs["workflow_run_id"] = workflow_run_id
    if has_step_id:
        entry_kwargs["step_id"] = step_id
    if has_test_run_id:
        entry_kwargs["test_run_id"] = test_run_id
    if given_id:
        from sqlalchemy.dialects.postgresql import insert

        await db.execute(
            insert(TokenUsageLog).values(**entry_kwargs).on_conflict_do_nothing(index_elements=["id"])
        )
        return (await db.execute(
            select(TokenUsageLog).where(TokenUsageLog.id == given_id, TokenUsageLog.entity_id == entity_id)
        )).scalar_one()
    entry = TokenUsageLog(**entry_kwargs)
    db.add(entry)
    await db.flush()
    return entry


async def list_usage(
    db: AsyncSession,
    entity_id: str,
    model: Optional[str] = None,
    source: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[TokenUsageLog], int]:
    """Return paginated token usage logs for an entity, plus total count."""
    base = select(TokenUsageLog).where(TokenUsageLog.entity_id == entity_id)
    count_q = select(func.count()).select_from(TokenUsageLog).where(
        TokenUsageLog.entity_id == entity_id
    )

    if model:
        base = base.where(TokenUsageLog.model == model)
        count_q = count_q.where(TokenUsageLog.model == model)
    if source:
        base = base.where(TokenUsageLog.source == source)
        count_q = count_q.where(TokenUsageLog.source == source)

    total = (await db.execute(count_q)).scalar() or 0
    rows = (
        await db.execute(
            base.order_by(TokenUsageLog.created_at.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()

    return list(rows), total


async def get_usage_summary(
    db: AsyncSession,
    entity_id: str,
    days: int = 30,
    *,
    timezone_name: str | None = None,
) -> dict:
    """Aggregate token usage for the last N days.

    Returns dict with total_tokens, total_cost, by_model, by_source.
    """
    cutoff = user_range_start_utc(timezone_name, days)
    base_filter = (
        (TokenUsageLog.entity_id == entity_id)
        & (TokenUsageLog.created_at >= cutoff)
    )

    # Totals
    totals_q = select(
        func.coalesce(func.sum(TokenUsageLog.total_tokens), 0).label("total_tokens"),
        func.coalesce(func.sum(TokenUsageLog.cost_usd), 0).label("total_cost"),
    ).where(base_filter)
    totals_row = (await db.execute(totals_q)).one()

    # By model
    by_model_q = (
        select(
            TokenUsageLog.model,
            func.coalesce(func.sum(TokenUsageLog.total_tokens), 0).label("tokens"),
            func.coalesce(func.sum(TokenUsageLog.cost_usd), 0).label("cost"),
        )
        .where(base_filter)
        .group_by(TokenUsageLog.model)
        .order_by(func.sum(TokenUsageLog.total_tokens).desc())
    )
    by_model_rows = (await db.execute(by_model_q)).all()

    # By source
    by_source_q = (
        select(
            TokenUsageLog.source,
            func.coalesce(func.sum(TokenUsageLog.total_tokens), 0).label("tokens"),
            func.coalesce(func.sum(TokenUsageLog.cost_usd), 0).label("cost"),
        )
        .where(base_filter)
        .group_by(TokenUsageLog.source)
        .order_by(func.sum(TokenUsageLog.total_tokens).desc())
    )
    by_source_rows = (await db.execute(by_source_q)).all()

    return {
        "total_tokens": int(totals_row.total_tokens),
        "total_cost": float(totals_row.total_cost),
        "by_model": [
            {"model": r.model, "tokens": int(r.tokens), "cost": float(r.cost)}
            for r in by_model_rows
        ],
        "by_source": [
            {"source": r.source, "tokens": int(r.tokens), "cost": float(r.cost)}
            for r in by_source_rows
        ],
    }


# ── Tool-call logging ────────────────────────────────────────────────


async def record_tool_call(
    db: AsyncSession,
    *,
    entity_id: str,
    tool_name: str,
    workspace_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    user_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    source: Optional[str] = None,
    round_num: Optional[int] = None,
    duration_ms: Optional[int] = None,
    result_chars: Optional[int] = None,
    success: bool = True,
    error: Optional[str] = None,
    tool_args: Optional[dict] = None,
    outcome: str = "success",
    id: Optional[str] = None,  # noqa: A002 - the column name; pre-generated so a capture can use it as its key
    workflow_run_id: Optional[str] = None,
    step_id: Optional[str] = None,
    task_id: Optional[str] = None,
    test_run_id: Optional[str] = None,
) -> None:
    """Append-only insert into ``tool_call_logs``. Best-effort.

    Caller MUST commit. Failure is logged but never raised — this is
    observability, not a gate. ``tool_args`` is stored verbatim for
    audit + debugging; large values are truncated by the chat logger
    before reaching here. ``outcome`` is additive detail on top of
    ``success``/``error`` — see ``ToolCallLog.outcome`` docstring.
    """
    try:
        row = ToolCallLog(
            id=id or generate_ulid(),
            entity_id=entity_id,
            workspace_id=workspace_id,
            agent_id=agent_id,
            user_id=user_id,
            conversation_id=conversation_id,
            workflow_run_id=workflow_run_id,
            step_id=step_id,
            task_id=task_id,
            test_run_id=test_run_id,
            tool_name=tool_name,
            source=source,
            round_num=round_num,
            duration_ms=duration_ms,
            result_chars=result_chars,
            success=success,
            error=error,
            tool_args=tool_args,
            outcome=outcome,
        )
        db.add(row)
        await db.flush()
    except Exception:
        logger.debug("record_tool_call failed (best-effort)", exc_info=True)


# ── Media usage (image / video / audio / embedding) ─────────────────

def media_cost_credits(cost_usd: float) -> int:
    """Credits a platform media call costs; at least one credit for a call with cost."""
    from packages.core.services.billing_service import AI_MARGIN, CREDITS_PER_USD
    from packages.core.services.model_pricing_gateway import cost_to_credits

    return max(
        1,
        cost_to_credits(
            float(cost_usd),
            credits_per_usd=CREDITS_PER_USD,
            ai_margin=AI_MARGIN,
        ),
    )


