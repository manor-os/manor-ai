"""Company client contacts and private Workspace invitations."""

import json

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from apps.api.deps import get_current_user
from packages.core.blueprints.exporter import ExportError
from packages.core.blueprints.installer import InstallError, InstallRefusedError, InstallRehearsalFailedError
from packages.core.blueprints.payload import RELEASE_NOTES_MAX_CHARS
from packages.core.constants.blueprints import BLUEPRINT_KNOWLEDGE_MAX_DOCUMENTS
from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.services import client_delivery as service
from packages.core.services.client_delivery import ContactRequest, receipt, save_contact
from packages.core.services.entity_fs import EntityFilesystemError, assert_entity_filesystem_ready

router = APIRouter(prefix="/api/v1", tags=["client-delivery"])


def _document_ids(values: list[str]) -> list[str]:
    normalized = [value.strip() for value in values]
    if any(not value for value in normalized):
        raise ValueError("knowledge_document_ids cannot contain empty values")
    return list(dict.fromkeys(normalized))


class DeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contact_id: str
    workspace_id: str
    phase: Literal["trial", "delivered"] = "trial"
    auto_follow: bool = True
    knowledge_document_ids: list[str] = Field(default_factory=list, max_length=BLUEPRINT_KNOWLEDGE_MAX_DOCUMENTS)

    @field_validator("knowledge_document_ids")
    @classmethod
    def normalize_knowledge_document_ids(cls, values: list[str]) -> list[str]:
        return _document_ids(values)


class AcceptRequest(BaseModel):
    auto_follow: bool = False
    variable_values: dict = Field(default_factory=dict)
    channel_config_ids: dict[str, str] = Field(default_factory=dict)


class AutoSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    source_managed: bool | None = None


@router.put("/clients/{client_id}/deliveries/{delivery_id}/auto-sync")
async def auto_sync_policy(
    client_id: str, delivery_id: str, req: AutoSyncRequest,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import select
    from packages.core.models.client_delivery import ClientWorkspaceDelivery
    from packages.core.services.delivery_auto_sync import set_policy

    row = await db.scalar(select(ClientWorkspaceDelivery).where(
        ClientWorkspaceDelivery.id == delivery_id, ClientWorkspaceDelivery.client_id == client_id,
        ClientWorkspaceDelivery.entity_id == user.entity_id,
    ))
    if row is None:
        raise HTTPException(404, "Delivery not found")
    await service.require_delivery_management(db, user, row)
    if row.target_workspace_id:
        await service.lock_workspace_access_boundary(
            db, workspace_id=row.target_workspace_id, entity_id=row.target_entity_id,
        )
    await db.refresh(row, with_for_update=True)
    await set_policy(db, row, enabled=req.enabled, user_id=user.id, source_managed=req.source_managed)
    return receipt(row, can_manage=True)


@router.get("/clients/{client_id}/contacts")
async def contacts(client_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await service.contacts(client_id=client_id, user=user, db=db)


@router.post("/clients/{client_id}/contacts", status_code=201)
async def add_contact(
    client_id: str, req: ContactRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    return await save_contact(db, user, client_id, req)


@router.put("/clients/{client_id}/contacts/{contact_id}")
async def edit_contact(
    client_id: str,
    contact_id: str,
    req: ContactRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await save_contact(db, user, client_id, req, contact_id)


@router.delete("/clients/{client_id}/contacts/{contact_id}", status_code=204)
async def remove_contact(
    client_id: str, contact_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    return await service.remove_contact(client_id=client_id, contact_id=contact_id, user=user, db=db)


@router.get("/clients/{client_id}/deliveries")
async def deliveries(client_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await service.deliveries(client_id=client_id, user=user, db=db)


@router.post("/clients/{client_id}/deliveries", status_code=201)
async def prepare(
    client_id: str, req: DeliveryRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    try:
        return await service.prepare_delivery(db, user=user, client_id=client_id, **req.model_dump())
    except (ExportError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


class PublishUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Omitted: the Knowledge documents the delivery already carries.
    knowledge_document_ids: list[str] | None = Field(default=None, max_length=BLUEPRINT_KNOWLEDGE_MAX_DOCUMENTS)
    release_notes: str | None = Field(default=None, max_length=RELEASE_NOTES_MAX_CHARS)
    # Report the version and changes the customer would get; send nothing.
    dry_run: bool = False

    @field_validator("knowledge_document_ids")
    @classmethod
    def normalize_knowledge_document_ids(cls, values: list[str] | None) -> list[str] | None:
        return None if values is None else _document_ids(values)


# Declared before the invitation action route, which would otherwise match it.
@router.post("/clients/{client_id}/deliveries/{delivery_id}/publish-update")
async def publish_update(
    client_id: str,
    delivery_id: str,
    req: PublishUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Send the source Workspace's current configuration as the delivery's next release."""
    try:
        result = await service.publish_update(
            db, user=user, client_id=client_id, delivery_id=delivery_id, **req.model_dump(),
        )
    except (ExportError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.commit()
    await service.notify_offered_update(db, result)
    return result


@router.post("/clients/{client_id}/deliveries/{delivery_id}/publish-update-file")
async def publish_update_file(
    client_id: str,
    delivery_id: str,
    file: UploadFile = File(...),
    release_notes: str | None = Form(None, max_length=RELEASE_NOTES_MAX_CHARS),
    dry_run: bool = Form(False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Send a Blueprint built elsewhere — a ``.manor`` package or its JSON
    payload, e.g. merged in git or exported from staging — as the delivery's
    next release, in place of re-exporting the source Workspace."""
    from packages.core.blueprints.package import MAX_PACKAGE_BYTES, PackageAssetRejected, PackageError, is_package, unpack

    data = await file.read(MAX_PACKAGE_BYTES + 1)
    if len(data) > MAX_PACKAGE_BYTES:
        raise HTTPException(413, "The file is larger than a Blueprint package may be")
    try:
        if is_package(data):
            payload, assets = unpack(data)
        else:
            payload, assets = json.loads(data.decode("utf-8")), []
    except (PackageError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, f"Not a Blueprint package or payload: {exc}") from exc
    if assets and not dry_run:
        try:
            assert_entity_filesystem_ready()
        except EntityFilesystemError as exc:
            raise HTTPException(503, f"File storage is unavailable: {exc}") from exc
    try:
        result = await service.publish_update(
            db, user=user, client_id=client_id, delivery_id=delivery_id,
            release_notes=release_notes or None, payload=payload, assets=assets, dry_run=dry_run,
        )
    except PackageAssetRejected as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except (ExportError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.commit()
    await service.notify_offered_update(db, result)
    return result


@router.post("/clients/{client_id}/deliveries/{delivery_id}/{action}")
async def change_invite(
    client_id: str,
    delivery_id: str,
    action: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.change_invite(client_id=client_id, delivery_id=delivery_id, action=action, user=user, db=db)


@router.get("/client-deliveries")
async def all_deliveries(
    response: Response,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """One page of the live deliveries of the Workspaces this person manages,
    across their company's clients, newest first. ``X-Has-More`` says whether
    another page follows; the body stays the same array as the per-client route."""
    rows, has_more = await service.all_deliveries(user=user, db=db, limit=limit, offset=offset)
    response.headers["X-Has-More"] = "true" if has_more else "false"
    return rows


@router.get("/client-deliveries/invites/{token}")
async def invitation(token: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    row = await service.recipient_delivery(db, token, user)
    return receipt(row)


@router.post("/client-deliveries/invites/{token}/accept")
async def accept(
    token: str, req: AcceptRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    try:
        row = await service.accept_delivery(db, token=token, user=user, **req.model_dump())
    except InstallRefusedError as exc:
        raise HTTPException(402 if exc.code == "plan_required" else 403, {"code": exc.code, "message": str(exc)}) from exc
    except InstallRehearsalFailedError as exc:
        raise HTTPException(422, {"code": "rehearsal_failed", "message": str(exc), "rehearsal": exc.rehearsal}) from exc
    except (InstallError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return receipt(row)
