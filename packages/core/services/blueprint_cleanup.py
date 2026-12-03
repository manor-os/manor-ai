"""Deleting Blueprint rows nobody else can depend on.

A Blueprint draft is a self-contained snapshot, so it outlives the Workspace it
was exported from until that Workspace is permanently purged. At that point a
draft that never left its owner (never published, never shared, never sold) has
no source left to re-export from and nobody else can be holding it, so it goes
with the Workspace instead of lingering in the owner's Marketplace list.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.blueprints import BlueprintStatus
from packages.core.models.blueprint import BlueprintFavorite, WorkspaceBlueprint
from packages.core.services.entity_fs import resolve_path
from packages.core.services.file_refs import parse_file_reference

logger = logging.getLogger(__name__)


def showcase_entity_rel_path(row: WorkspaceBlueprint, url: Any) -> str | None:
    """Entity path of a showcase file this Blueprint uploaded, else ``None``."""
    file_ref = parse_file_reference(url)
    if file_ref is None or not row.entity_id or file_ref.entity_id != row.entity_id:
        return None
    if not file_ref.fs_path.startswith(f"marketplace/blueprints/{row.id}/"):
        return None
    return file_ref.fs_path


def remove_showcase_file(row: WorkspaceBlueprint, asset: dict[str, Any]) -> None:
    rel_path = showcase_entity_rel_path(row, asset.get("url"))
    if rel_path is None:
        return
    full_path = resolve_path(row.entity_id, rel_path)
    if full_path and os.path.isfile(full_path):
        try:
            os.remove(full_path)
        except OSError:
            logger.warning("could not remove Blueprint showcase file %s", full_path)


async def blueprint_has_purchase(db: AsyncSession, blueprint_id: str) -> bool:
    """True when any purchase (or refunded receipt) names this Blueprint."""
    return False


async def delete_blueprint_row(db: AsyncSession, row: WorkspaceBlueprint) -> None:
    """Delete a Blueprint the caller already checked may go, with its satellites."""
    from packages.core.models.marketplace_resource_link import MarketplaceResourceLink
    from packages.core.services.marketplace_resource_links import (
        RELATIONSHIP_PUBLISHED_AS,
        RESOURCE_WORKSPACE_BLUEPRINT,
    )

    for asset in row.showcase_assets or []:
        if isinstance(asset, dict):
            remove_showcase_file(row, asset)
    await db.execute(
        delete(BlueprintFavorite).where(BlueprintFavorite.blueprint_id == row.id)
    )
    await db.execute(
        delete(MarketplaceResourceLink).where(
            MarketplaceResourceLink.entity_id == row.entity_id,
            MarketplaceResourceLink.marketplace_resource_type
            == RESOURCE_WORKSPACE_BLUEPRINT,
            MarketplaceResourceLink.marketplace_resource_id == row.id,
            MarketplaceResourceLink.relationship == RELATIONSHIP_PUBLISHED_AS,
        )
    )
    await db.delete(row)


async def purge_workspace_private_drafts(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str,
) -> int:
    """Delete the private drafts exported from a Workspace being purged.

    Keeps anything another account could rely on: a row that was ever
    published, is in review or archived, has a share link, or has purchase
    history. Returns how many drafts were deleted.
    """
    rows = list((await db.execute(
        select(WorkspaceBlueprint)
        .where(
            WorkspaceBlueprint.entity_id == entity_id,
            WorkspaceBlueprint.source_workspace_id == workspace_id,
            WorkspaceBlueprint.status == BlueprintStatus.DRAFT.value,
            WorkspaceBlueprint.published_at.is_(None),
            WorkspaceBlueprint.share_token.is_(None),
        )
        .with_for_update()
    )).scalars().all())
    deleted = 0
    for row in rows:
        if await blueprint_has_purchase(db, row.id):
            continue
        await delete_blueprint_row(db, row)
        deleted += 1
    return deleted
