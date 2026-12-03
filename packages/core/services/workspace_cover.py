"""A cover picture for a new Workspace, made once it exists.

The App page opens on a brand cover (UI_DESIGN_SYSTEM "Workspace App
modules"): the Workspace's picture under a dark wash, or its colour when it
has none. Nothing gave a new Workspace a picture: the App designer has no
picture source, and the one Unsplash cover seen (2026-11) was a URL a model
made up. So after creation, a Workspace with no picture of its own gets one
generated in one visual language, in its App's colour, from what the
Workspace is for.

It costs one image on the account's image model and never holds anything up:
the page shows the colour band until the picture lands, and a Workspace whose
account has no image model, or whose generation fails twice, keeps the band.
Nobody is told about a cover that could not be made.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select

logger = logging.getLogger(__name__)

# Wide, like the cover band; the band crops the middle of the picture.
COVER_ASPECT_RATIO = "16:9"
# Where a Workspace records that it asked for a cover, so it is asked for once.
COVER_SETTING = "generated_cover"


def wants_cover(workspace: Any, *, starter_cover_url: str | None = None) -> bool:
    """A Workspace with no picture of its own: none uploaded, none its App names, none its Blueprint brings."""
    app_view = ((workspace.operating_model or {}).get("app_view") or {}) if isinstance(workspace.operating_model, dict) else {}
    return not (workspace.cover_image_url or app_view.get("cover_image_url") or starter_cover_url
                or (workspace.settings or {}).get(COVER_SETTING))


def cover_prompt(workspace: Any) -> str:
    """What to draw: the objects of this trade, in the App's colour, calm where the words go.

    The Workspace's name is left out: an image model writes a name it is given
    into the picture, and the page already shows it.
    """
    app_view = ((workspace.operating_model or {}).get("app_view") or {}) if isinstance(workspace.operating_model, dict) else {}
    accent = str(((app_view.get("theme") or {}).get("accent")) or "").strip()
    about = " ".join(str(value).strip() for value in (
        workspace.description, workspace.primary_work, workspace.operating_context, workspace.kind,
        app_view.get("description"),
    ) if value and str(value).strip())[:900]
    colour = (f"Use {accent} as the main hue, with cream highlights and deep shadows of the same hue; "
              "keep every other colour muted." if accent else "Use one warm main hue with cream highlights; "
              "keep every other colour muted.")
    return (
        "A wide cover illustration for the app of a small business. What the business does: "
        f"{about or 'a small business'}. "
        "Show the real, everyday objects of this trade (its products, tools or materials) arranged on a simple "
        "surface in soft side light, seen slightly from above, as an editorial illustration with fine grain. "
        f"{colour} "
        "Put the objects in the right third and keep the left two thirds and the bottom calm and darker, "
        "because white words will sit there. No text, letters, numbers, logos, screens or user interface; "
        "no faces. Uncluttered, warm and premium."
    )


async def _blueprint_cover(db: Any, workspace: Any) -> str | None:
    """The cover a Workspace installed from a Blueprint already opens under (its Marketplace artwork)."""
    from packages.core.models.blueprint import WorkspaceBlueprint

    blueprint = (workspace.settings or {}).get("_blueprint") or {}
    blueprint_id = blueprint.get("blueprint_id") if isinstance(blueprint, dict) else None
    if not isinstance(blueprint_id, str) or not blueprint_id:
        return None
    return (await db.execute(
        select(WorkspaceBlueprint.cover_image_url).where(WorkspaceBlueprint.id == blueprint_id)
    )).scalar_one_or_none()


async def _owner_user_id(db: Any, workspace_id: str) -> str | None:
    from packages.core.models.workspace import WorkspaceStaff

    return (await db.execute(
        select(WorkspaceStaff.user_id).where(
            WorkspaceStaff.workspace_id == workspace_id, WorkspaceStaff.role == "owner",
            WorkspaceStaff.user_id.is_not(None), WorkspaceStaff.status == "active",
        ).order_by(WorkspaceStaff.added_at).limit(1)
    )).scalar_one_or_none()


async def generate_workspace_cover(workspace_id: str) -> dict[str, Any]:
    """Make and keep a cover for ``workspace_id`` if it still has none.

    Returns ``{"status": ...}``: ``kept`` with the picture's url, ``not_needed``,
    ``no_model`` (the account has no image model) or ``failed`` with the reason,
    which the caller retries once.
    """
    from packages.core.ai.runtime.media import runtime_generate_image_media
    from packages.core.database import async_session
    from packages.core.models.workspace import Workspace

    async with async_session() as db:
        workspace = await db.get(Workspace, workspace_id)
        if workspace is None or workspace.deleted_at is not None or not wants_cover(
                workspace, starter_cover_url=await _blueprint_cover(db, workspace)):
            return {"status": "not_needed"}
        entity_id, prompt = workspace.entity_id, cover_prompt(workspace)
        user_id = await _owner_user_id(db, workspace_id)
    if not user_id:
        return {"status": "not_needed", "reason": "no owner"}

    raw = await runtime_generate_image_media(
        entity_id=entity_id, user_id=user_id, prompt=prompt, name="workspace-cover", workspace_id=workspace_id,
        params={"aspect_ratio": COVER_ASPECT_RATIO, "save_to_knowledge": False},
    )
    try:
        result = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except (TypeError, ValueError):
        result = {"error": "unreadable image result"}
    image_url = str(result.get("image_url") or "").strip()
    if not image_url:
        error = str(result.get("error") or "no image")
        if "no image generation api key" in error.lower() or result.get("code") == "model_not_billable":
            return {"status": "no_model", "reason": error}
        return {"status": "failed", "reason": error}

    async with async_session() as db:
        workspace = (await db.execute(
            select(Workspace).where(Workspace.id == workspace_id).with_for_update()
        )).scalar_one_or_none()
        # A picture the person added while this one was made is theirs to keep.
        if workspace is None or workspace.deleted_at is not None or not wants_cover(workspace):
            return {"status": "not_needed"}
        workspace.cover_image_url = image_url
        workspace.settings = {**(workspace.settings or {}), COVER_SETTING: {"url": image_url}}
        await db.commit()
    logger.info("Workspace %s has a generated cover: %s", workspace_id, image_url)
    return {"status": "kept", "url": image_url}
