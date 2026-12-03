"""Webhook management endpoints."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.services import webhook_service
from apps.api.deps import require_permission
from packages.core.permissions import Permission

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])


# ── Schemas ──


class WebhookEndpointCreate(BaseModel):
    url: str
    events: list[str] = []
    workspace_ids: list[str] = []
    secret: str | None = None
    headers: dict = {}
    description: str | None = None


class WebhookEndpointUpdate(BaseModel):
    url: str | None = None
    events: list[str] | None = None
    workspace_ids: list[str] | None = None
    secret: str | None = None
    headers: dict | None = None
    description: str | None = None
    enabled: bool | None = None


class WebhookEndpointResponse(BaseModel):
    id: str
    entity_id: str
    url: str
    events: list[str] = []
    workspace_ids: list[str] = []
    headers: dict = {}
    enabled: bool = True
    description: str | None = None
    last_triggered_at: datetime | None = None
    last_status: str | None = None
    consecutive_failures: int = 0
    created_at: datetime
    updated_at: datetime | None = None


class WebhookEndpointCreateResponse(WebhookEndpointResponse):
    """Creation response includes the newly generated/provided secret once."""

    secret: str


class WebhookDeliveryResponse(BaseModel):
    id: str
    endpoint_id: str
    event_type: str
    payload: dict
    status: str
    status_code: int | None = None
    response_body: str | None = None
    error: str | None = None
    attempt: int = 1
    duration_ms: float | None = None
    created_at: datetime


class TestResultResponse(BaseModel):
    success: bool
    delivery_id: str | None = None
    status_code: int | None = None
    duration_ms: float | None = None
    error: str | None = None


# ── Helpers ──


def _endpoint_to_response(ep, *, include_secret: bool = False) -> dict:
    response = {
        "id": ep.id,
        "entity_id": ep.entity_id,
        "url": ep.url,
        "events": ep.events or [],
        "workspace_ids": list(ep.workspace_ids or []),
        "headers": ep.headers or {},
        "enabled": ep.enabled,
        "description": ep.description,
        "last_triggered_at": ep.last_triggered_at,
        "last_status": ep.last_status,
        "consecutive_failures": ep.consecutive_failures,
        "created_at": ep.created_at,
        "updated_at": ep.updated_at,
    }
    if include_secret:
        response["secret"] = ep.secret
    return response


async def _require_readable_workspaces(db: AsyncSession, user: User, workspace_ids: list[str] | None) -> None:
    """An endpoint can follow only Workspaces the person saving it can open."""
    if not workspace_ids:
        return
    from packages.core.services.workspace_access import user_readable_workspace_ids

    readable = await user_readable_workspace_ids(
        db, entity_id=user.entity_id, user_id=user.id, role=user.role, workspace_ids=set(workspace_ids),
    )
    if set(workspace_ids) - readable:
        raise HTTPException(
            status_code=422,
            detail="This webhook can only follow Workspaces you can open. Remove the others and save again.",
        )


def _delivery_to_response(d) -> WebhookDeliveryResponse:
    return WebhookDeliveryResponse(
        id=d.id,
        endpoint_id=d.endpoint_id,
        event_type=d.event_type,
        payload=d.payload,
        status=d.status,
        status_code=d.status_code,
        response_body=d.response_body,
        error=d.error,
        attempt=d.attempt,
        duration_ms=d.duration_ms,
        created_at=d.created_at,
    )


# ── Endpoints ──


@router.get("", response_model=list[WebhookEndpointResponse])
async def list_endpoints(
    user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS)),
    db: AsyncSession = Depends(get_db),
):
    """List all webhook endpoints for the current entity."""
    endpoints = await webhook_service.list_endpoints(db, user.entity_id)
    return [_endpoint_to_response(ep) for ep in endpoints]


@router.post("", response_model=WebhookEndpointCreateResponse, status_code=201)
async def create_endpoint(
    req: WebhookEndpointCreate,
    user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS)),
    db: AsyncSession = Depends(get_db),
):
    """Register a new webhook endpoint."""
    await _require_readable_workspaces(db, user, req.workspace_ids)
    try:
        endpoint = await webhook_service.create_endpoint(
            db,
            entity_id=user.entity_id,
            url=req.url,
            events=req.events,
            secret=req.secret,
            headers=req.headers,
            description=req.description,
            workspace_ids=req.workspace_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _endpoint_to_response(endpoint, include_secret=True)


@router.get("/event-types")
async def list_event_types(user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS))):
    """Every event an endpoint can subscribe to, with the fields its data carries.

    Pausing a Workspace drops its events that were not sent yet, so a receiver
    that follows Workflow runs should catch up from ``GET /api/v1/workflows/runs``.
    """
    from packages.core.services.webhook_event_catalog import EVENT_CATALOG

    return [{"name": name, **spec} for name, spec in sorted(EVENT_CATALOG.items())]


@router.get("/{endpoint_id}", response_model=WebhookEndpointResponse)
async def get_endpoint(
    endpoint_id: str,
    user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS)),
    db: AsyncSession = Depends(get_db),
):
    """Get a single webhook endpoint without exposing its signing secret."""
    endpoint = await webhook_service.get_endpoint(db, endpoint_id, user.entity_id)
    if not endpoint:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    return _endpoint_to_response(endpoint)


@router.put("/{endpoint_id}", response_model=WebhookEndpointResponse)
async def update_endpoint(
    endpoint_id: str,
    req: WebhookEndpointUpdate,
    user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS)),
    db: AsyncSession = Depends(get_db),
):
    """Update a webhook endpoint."""
    updates = req.model_dump(exclude_unset=True)
    await _require_readable_workspaces(db, user, updates.get("workspace_ids"))
    try:
        endpoint = await webhook_service.update_endpoint(
            db, endpoint_id, user.entity_id, **updates
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not endpoint:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    return _endpoint_to_response(endpoint)


@router.delete("/{endpoint_id}", status_code=204)
async def delete_endpoint(
    endpoint_id: str,
    user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS)),
    db: AsyncSession = Depends(get_db),
):
    """Delete a webhook endpoint."""
    deleted = await webhook_service.delete_endpoint(db, endpoint_id, user.entity_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")


@router.post("/{endpoint_id}/test", response_model=TestResultResponse)
async def test_endpoint(
    endpoint_id: str,
    user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS)),
    db: AsyncSession = Depends(get_db),
):
    """Send a test ping event to a webhook endpoint."""
    result = await webhook_service.test_endpoint(db, endpoint_id, user.entity_id)
    if result.get("error") == "Endpoint not found":
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    return TestResultResponse(**result)


@router.get("/{endpoint_id}/deliveries", response_model=list[WebhookDeliveryResponse])
async def list_deliveries(
    endpoint_id: str,
    limit: int = Query(50, ge=1, le=500),
    user: User = Depends(require_permission(Permission.ADMIN_WEBHOOKS)),
    db: AsyncSession = Depends(get_db),
):
    """List delivery history for a webhook endpoint."""
    # Verify endpoint exists and belongs to user
    endpoint = await webhook_service.get_endpoint(db, endpoint_id, user.entity_id)
    if not endpoint:
        raise HTTPException(status_code=404, detail="Webhook endpoint not found")
    deliveries = await webhook_service.list_deliveries(
        db, endpoint_id, user.entity_id, limit=limit
    )
    return [_delivery_to_response(d) for d in deliveries]
