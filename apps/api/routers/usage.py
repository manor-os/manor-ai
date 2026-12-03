"""Token usage tracking endpoints — log, list, and summarise LLM consumption."""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.services.usage_service import (
    list_usage,
    get_usage_summary,
)
from packages.core.services.usage_gateway import get_team_usage_gateway
from apps.api.deps import get_current_user

router = APIRouter(prefix="/api/v1/usage", tags=["usage"])

UsageScope = Literal["company", "member"]
# The by-source row for calls on the company's own model keys.
BYOK_USAGE_SOURCE = "byok"


# ── Schemas ──

class UsageLogResponse(BaseModel):
    id: str
    entity_id: str
    workspace_id: str | None = None
    user_id: str | None = None
    conversation_id: str | None = None
    model: str | None = None
    provider: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    source: str | None = None
    created_at: str | None = None


class UsageListResponse(BaseModel):
    items: list[UsageLogResponse]
    total: int


class UsageLogCreateRequest(BaseModel):
    model: str
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    workspace_id: str | None = None
    user_id: str | None = None
    conversation_id: str | None = None
    provider: str | None = None
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    source: str | None = None


class ModelSummary(BaseModel):
    model: str | None = None
    tokens: int = 0
    cost: float = 0.0


class SourceSummary(BaseModel):
    source: str | None = None
    tokens: int = 0
    cost: float = 0.0


class UsageSummaryResponse(BaseModel):
    total_tokens: int = 0
    total_cost: float = 0.0
    by_model: list[ModelSummary] = []
    by_source: list[SourceSummary] = []


class TeamUsageTotals(BaseModel):
    credits_used: int = 0
    tokens_used: int = 0
    cost_usd: float = 0.0
    request_count: int = 0
    llm_calls: int = 0
    task_count: int = 0
    active_seconds: int = 0
    active_users: int = 0
    active_now: int = 0
    # Credits in the window no member made (automations, client trials).
    unattributed_credits_used: int = 0


class TeamActivityItem(BaseModel):
    id: str
    user_id: str | None = None
    workspace_id: str | None = None
    workspace_name: str | None = None
    event_type: str
    summary: str
    details: dict[str, Any] = {}
    created_at: str | None = None


class TeamMemberUsage(BaseModel):
    credits_used: int = 0
    tokens_used: int = 0
    cost_usd: float = 0.0
    request_count: int = 0
    llm_calls: int = 0
    task_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    last_used_at: str | None = None


class TeamMemberActivity(BaseModel):
    session_count: int = 0
    active_seconds: int = 0
    avg_session_seconds: int = 0
    active_session_count: int = 0
    active_now: bool = False
    last_seen_at: str | None = None
    recent: list[TeamActivityItem] = []


class TeamUsageMember(BaseModel):
    staff_id: str
    user_id: str | None = None
    membership_status: str | None = None
    kind: str
    status: str
    name: str
    email: str | None = None
    avatar_url: str | None = None
    title: str | None = None
    role_id: str | None = None
    role_name: str | None = None
    usage: TeamMemberUsage
    activity: TeamMemberActivity


class TeamUsageResponse(BaseModel):
    entity_id: str
    scope: str = "company"
    days: int
    generated_at: str
    totals: TeamUsageTotals
    members: list[TeamUsageMember] = []
    recent_activity: list[TeamActivityItem] = []


def _to_response(log) -> UsageLogResponse:
    return UsageLogResponse(
        id=log.id,
        entity_id=log.entity_id,
        workspace_id=getattr(log, "workspace_id", None),
        user_id=log.user_id,
        conversation_id=log.conversation_id,
        model=log.model,
        provider=getattr(log, "provider", None),
        prompt_tokens=log.prompt_tokens,
        completion_tokens=log.completion_tokens,
        total_tokens=log.total_tokens,
        cost_usd=float(log.cost_usd) if log.cost_usd is not None else None,
        source=log.source,
        created_at=log.created_at.isoformat() if log.created_at else None,
    )


def _usage_scope_filters(usage_model, user: User, scope: UsageScope):
    filters = [
        usage_model.entity_id == user.entity_id,
    ]
    if scope == "member":
        filters.append(usage_model.user_id == user.id)
    return filters


# ── Endpoints ──

@router.get("", response_model=UsageListResponse)
async def list_usage_logs(
    model: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items, total = await list_usage(
        db, user.entity_id, model=model, source=source,
        limit=limit, offset=offset,
    )
    return UsageListResponse(
        items=[_to_response(i) for i in items],
        total=total,
    )


@router.post("", response_model=UsageLogResponse, status_code=201)
async def create_usage_log(
    req: UsageLogCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Provider auto-extract from model id when caller didn't supply one.
    from packages.core.models.workspace import Workspace
    from packages.core.services import metering
    from packages.core.services.model_resolver import llm_provider_from_model
    provider = req.provider or llm_provider_from_model(req.model)

    if req.workspace_id is not None:
        # The charge moves the Workspace's budget: only the caller's own Workspace may be named.
        owned = await db.scalar(select(Workspace.id).where(
            Workspace.id == req.workspace_id, Workspace.entity_id == user.entity_id,
        ))
        if owned is None:
            raise HTTPException(404, "Workspace not found")

    # Self-reported usage is billed to the caller's own company. A reported
    # cost is billed as given; otherwise the tokens are priced, and an
    # unpriced model leaves a flagged zero-credit row.
    result = await metering.meter_usage(
        db,
        metering.UsageEvent(
            kind="llm", model=req.model, source=req.source,
            prompt_tokens=req.prompt_tokens or 0, completion_tokens=req.completion_tokens or 0,
            total_tokens=req.total_tokens or None, provider=provider,
            provider_usage={"cost_usd": req.cost_usd},
            route_pricing_source="openrouter" if provider == "openrouter" else "official",
        ),
        scope=metering.UsageScope(
            entity_id=user.entity_id, payer_entity_id=user.entity_id, workspace_id=req.workspace_id,
            # Usage a caller reports is attributed to that caller, never to a colleague.
            user_id=user.id, conversation_id=req.conversation_id,
        ),
        strict=True,
    )
    if result.token_row is None:
        # The writer decides what is worth recording; strict, it raises on a
        # failed write, so no row means a report with no tokens and no cost.
        raise HTTPException(400, "Usage reports no tokens and no cost: nothing to record")
    return _to_response(result.token_row)


@router.get("/summary", response_model=UsageSummaryResponse)
async def usage_summary(
    days: int = Query(30, ge=1, le=365),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    summary = await get_usage_summary(
        db,
        user.entity_id,
        days=days,
        timezone_name=user.timezone,
    )
    return UsageSummaryResponse(**summary)


@router.get("/daily")
async def daily_usage(
    days: int = Query(30, ge=1, le=90),
    scope: UsageScope = Query("company"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get daily token usage and charged credits for the chart.

    ``credits`` comes from the billing ledger, so media and other charges
    without a token log count, and calls on the company's own keys do not.
    """
    from sqlalchemy import func, cast, Date
    from packages.core.models.billing import CreditUsageLog
    from packages.core.services.timezone_utils import user_range_start_utc, user_timezone_name

    start = user_range_start_utc(user.timezone, days)
    tz_name = user_timezone_name(user.timezone)
    from packages.core.models.usage import TokenUsageLog as UsageLog
    usage_day = cast(func.timezone(tz_name, UsageLog.created_at), Date)
    filters = _usage_scope_filters(UsageLog, user, scope)

    rows = (await db.execute(
        select(
            usage_day.label("date"),
            func.sum(UsageLog.prompt_tokens).label("input"),
            func.sum(UsageLog.completion_tokens).label("output"),
            func.sum(UsageLog.total_tokens).label("total"),
        )
        .where(*filters, UsageLog.created_at >= start)
        .group_by(usage_day)
    )).all()
    credit_day = cast(func.timezone(tz_name, CreditUsageLog.created_at), Date)
    credit_rows = (await db.execute(
        select(credit_day.label("date"), func.sum(CreditUsageLog.total_credit).label("credits"))
        .where(*_usage_scope_filters(CreditUsageLog, user, scope), CreditUsageLog.created_at >= start)
        .group_by(credit_day)
    )).all()

    days_by_date: dict[str, dict[str, Any]] = {}
    for r in rows:
        days_by_date[str(r.date)] = {
            "date": str(r.date), "input": r.input or 0, "output": r.output or 0,
            "total": r.total or 0, "credits": 0,
        }
    for r in credit_rows:
        day = days_by_date.setdefault(
            str(r.date), {"date": str(r.date), "input": 0, "output": 0, "total": 0, "credits": 0},
        )
        day["credits"] = int(r.credits or 0)
    return [days_by_date[key] for key in sorted(days_by_date)]


@router.get("/by-source")
async def usage_by_source(
    days: int = Query(30, ge=1, le=365),
    scope: UsageScope = Query("company"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Usage by source: credits charged plus the platform calls behind them.

    The billing ledger decides which sources appear, so charges without a
    token log (images, audio, transcription) are listed. Calls on the
    company's own model keys are charged nothing and come back as one
    ``byok`` row instead of inflating the sources they ran under.
    """
    from datetime import datetime, timezone, timedelta
    from sqlalchemy import func

    start = datetime.now(timezone.utc) - timedelta(days=days)
    from packages.core.models.usage import TokenUsageLog as UsageLog
    from packages.core.models.billing import CreditUsageLog
    filters = _usage_scope_filters(UsageLog, user, scope)
    filters.append(UsageLog.created_at >= start)
    is_byok = func.coalesce(UsageLog.billing_mode, "") == "byok"

    def token_columns():
        return (
            func.count().label("request_count"),
            func.sum(UsageLog.prompt_tokens).label("input_tokens"),
            func.sum(UsageLog.completion_tokens).label("output_tokens"),
            func.sum(UsageLog.total_tokens).label("total_tokens"),
            func.max(UsageLog.created_at).label("last_used"),
        )

    rows = (await db.execute(
        select(UsageLog.source, *token_columns())
        .where(*filters, ~is_byok)
        .group_by(UsageLog.source)
    )).all()
    byok = (await db.execute(select(*token_columns()).where(*filters, is_byok))).one()

    # Credits actually charged live in the billing ledger (CreditUsageLog,
    # source == business_type) — TokenUsageLog.cost_usd is an estimated
    # provider cost in USD, which is neither credits nor always present.
    credit_filters = _usage_scope_filters(CreditUsageLog, user, scope)
    credit_filters.append(CreditUsageLog.created_at >= start)
    # A client delivery trial this company paid for is charged here but ran
    # in the customer's Workspace: its token log is the customer's, so it is
    # reported as one row per trial instead of folding into our own sources.
    from packages.core.services.billing_payer import (
        TRIAL_USAGE_SOURCE,
        sponsored_trial_workspaces,
        trial_usage_label,
    )

    trials = await sponsored_trial_workspaces(db, user.entity_id, include_ended=True)
    own_credit_filters = list(credit_filters)
    if trials:
        own_credit_filters.append(or_(
            CreditUsageLog.workspace_id.is_(None),
            CreditUsageLog.workspace_id.not_in(list(trials)),
        ))
    credit_rows = (await db.execute(
        select(
            CreditUsageLog.business_type,
            func.count().label("charge_count"),
            func.sum(CreditUsageLog.total_credit).label("credit_used"),
            func.max(CreditUsageLog.created_at).label("last_used"),
        )
        .where(*own_credit_filters)
        .group_by(CreditUsageLog.business_type)
    )).all()

    sources: dict[str, dict[str, Any]] = {}
    for r in rows:
        sources[r.source or "Unknown"] = {
            "source": r.source or "Unknown",
            "request_count": r.request_count or 0,
            "input_tokens": r.input_tokens or 0,
            "output_tokens": r.output_tokens or 0,
            "total_tokens": r.total_tokens or 0,
            "credit_used": 0,
            "last_used": r.last_used,
        }
    for r in credit_rows:
        key = r.business_type or "Unknown"
        row = sources.get(key)
        if row is None:
            # A charge with no token log, e.g. a generated image: its ledger
            # row counts units, not tokens, so only the count carries over.
            row = sources[key] = {
                "source": key, "request_count": r.charge_count or 0,
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
                "credit_used": 0, "last_used": r.last_used,
            }
        row["credit_used"] = int(r.credit_used or 0)
        if r.last_used and (row["last_used"] is None or r.last_used > row["last_used"]):
            row["last_used"] = r.last_used
    source_rows = sorted(
        sources.values(), key=lambda row: (-row["credit_used"], -row["total_tokens"], row["source"]),
    )

    trial_rows = []
    if trials:
        trial_rows = (await db.execute(
            select(
                CreditUsageLog.workspace_id,
                func.count().label("request_count"),
                func.sum(CreditUsageLog.input_tokens).label("input_tokens"),
                func.sum(CreditUsageLog.output_tokens).label("output_tokens"),
                func.sum(CreditUsageLog.total_tokens).label("total_tokens"),
                func.sum(CreditUsageLog.total_credit).label("credit_used"),
                func.max(CreditUsageLog.created_at).label("last_used"),
            )
            .where(*credit_filters, CreditUsageLog.workspace_id.in_(list(trials)))
            .group_by(CreditUsageLog.workspace_id)
            .order_by(func.sum(CreditUsageLog.total_credit).desc())
        )).all()

    byok_rows = [{
        "source": BYOK_USAGE_SOURCE,
        "request_count": byok.request_count or 0,
        "input_tokens": int(byok.input_tokens or 0),
        "output_tokens": int(byok.output_tokens or 0),
        "total_tokens": int(byok.total_tokens or 0),
        "credit_used": 0,
        "last_used": byok.last_used.isoformat() if byok.last_used else None,
    }] if byok.request_count else []

    return [
        {**row, "last_used": row["last_used"].isoformat() if row["last_used"] else None}
        for row in source_rows
    ] + [
        {
            "source": TRIAL_USAGE_SOURCE,
            "label": trial_usage_label(trials[r.workspace_id]),
            "trial_name": trials[r.workspace_id],
            "workspace_id": r.workspace_id,
            "request_count": r.request_count or 0,
            "input_tokens": int(r.input_tokens or 0),
            "output_tokens": int(r.output_tokens or 0),
            "total_tokens": int(r.total_tokens or 0),
            "credit_used": int(r.credit_used or 0),
            "last_used": r.last_used.isoformat() if r.last_used else None,
        }
        for r in trial_rows
    ] + byok_rows


@router.get("/team", response_model=TeamUsageResponse)
async def team_usage(
    days: int = Query(30, ge=1, le=365),
    activity_limit: int = Query(80, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Company-context team usage/activity, gated by team + usage gateways."""
    return await get_team_usage_gateway(
        db,
        user=user,
        days=days,
        activity_limit=activity_limit,
    )
