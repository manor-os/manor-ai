"""Look at an App page as it is drawn: the screenshot check.

Reading the config says whether a page is legal; only drawing it says whether
it looks right. A candidate page is read as the App page reads it (a page
preview, ``workspace_page_preview``), handed with the page bundle
(``apps/web`` ``vite.shot.config.ts`` → ``dist-shot/``) into a one-shot
sandbox with no network, drawn there by headless Chromium at a phone's and a
desktop's width (``workspace_page_shot_runner.py``), and the measurements and
screenshot colours come back. ``page_shot_findings`` turns them into findings:
tinted canvas or cards, a card showing the page through it, text that does
not read against what is behind it, short words cut off, words squeezed into
a column, parts past the page's edge.

Colours, contrast and where a part sits are the platform's (``platform``):
the designer picks words, blocks and an accent, so only what goes wrong with
words its page wrote is sent back to it.

When the check cannot run (no bundle in this deployment, no sandbox free in
time, Chromium failing) it says so as a limit and never fails the page.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

WIDTHS = (390, 1280)
_WIDTH_NAMES = {390: "on a phone", 1280: "on a desktop"}
_BUNDLE_FILES = ("app-page-shot.js", "app-page-shot.css")
_RUNNER = Path(__file__).with_name("workspace_page_shot_runner.py")
# Sandbox wait and draw together; past this the page is reported as not looked at.
_SHOT_SECONDS = 600
_EXEC_SECONDS = 420

# A surface this large is a canvas or a card, which keeps the platform's neutrals.
_CARD_AREA = 120 * 80
# CIELAB chroma past which a canvas or card reads as coloured: #f5f5f7 is 1.3, the
# pink canvas this check was made for (#fcf6f3) 3.1, the mustard queue card (#f8f1e3) 6.7.
_TINT_CHROMA = 2.5
# Colours closer than this (CIE76) read as the same.
_SAME_COLOUR = 2.0
# Words cut off that are this short are a label that does not fit, not a long line written to end in "…".
_SHORT_WORDS = 30


def bundle_dir() -> Path:
    from packages.core.config import get_settings

    configured = str(getattr(get_settings(), "APP_PAGE_SHOT_BUNDLE_DIR", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[3] / "apps" / "web" / "dist-shot"


@lru_cache(maxsize=2)
def _bundle(folder: str, stamp: tuple[float, ...]) -> dict[str, str]:
    files = {name: (Path(folder) / name).read_text(encoding="utf-8") for name in _BUNDLE_FILES}
    files["workspace_page_shot_runner.py"] = _RUNNER.read_text(encoding="utf-8")
    return files


def shot_bundle() -> dict[str, str] | None:
    """The page bundle and its runner, or ``None`` when this deployment was built without it."""
    folder = bundle_dir()
    paths = [folder / name for name in _BUNDLE_FILES]
    if not all(path.is_file() for path in paths):
        return None
    return _bundle(str(folder), tuple(path.stat().st_mtime for path in [*paths, _RUNNER]))


# ── Colour ──────────────────────────────────────────────────────────────────

def _rgb(colour: Any) -> tuple[float, float, float, float] | None:
    """``#rrggbb`` or a computed ``rgb()``/``rgba()``/``color(srgb …)`` as 0..255 channels and alpha."""
    if isinstance(colour, tuple):
        return colour if len(colour) == 4 else (*colour[:3], 1.0)
    text = str(colour or "").strip().lower()
    if re.fullmatch(r"#[0-9a-f]{6}", text):
        return int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16), 1.0
    match = re.fullmatch(r"rgba?\(([^)]+)\)", text)
    if match:
        parts = [part for part in re.split(r"[\s,/]+", match.group(1)) if part]
        if len(parts) >= 3:
            alpha = float(parts[3]) if len(parts) > 3 else 1.0
            return float(parts[0]), float(parts[1]), float(parts[2]), alpha
    match = re.fullmatch(r"color\(srgb ([^)]+)\)", text)
    if match:
        parts = [part for part in re.split(r"[\s/]+", match.group(1)) if part]
        if len(parts) >= 3:
            alpha = float(parts[3]) if len(parts) > 3 else 1.0
            return float(parts[0]) * 255, float(parts[1]) * 255, float(parts[2]) * 255, alpha
    return None


def _linear(channel: float) -> float:
    value = channel / 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _lab(rgb: tuple[float, ...]) -> tuple[float, float, float]:
    r, g, b = (_linear(channel) for channel in rgb[:3])
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    return 116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z))


def chroma(colour: Any) -> float | None:
    rgb = _rgb(colour)
    if rgb is None:
        return None
    _, a, b = _lab(rgb)
    return math.hypot(a, b)


def colour_distance(first: Any, second: Any) -> float | None:
    one, two = _rgb(first), _rgb(second)
    if one is None or two is None:
        return None
    return math.dist(_lab(one), _lab(two))


def contrast_ratio(first: Any, second: Any) -> float | None:
    one, two = _rgb(first), _rgb(second)
    if one is None or two is None:
        return None

    def luminance(rgb: tuple[float, ...]) -> float:
        r, g, b = (_linear(channel) for channel in rgb[:3])
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    light, dark = sorted((luminance(one), luminance(two)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def _over(text: tuple[float, ...], behind: tuple[float, ...]) -> tuple[float, float, float, float]:
    alpha = text[3]
    return (*(text[i] * alpha + behind[i] * (1 - alpha) for i in range(3)), 1.0)


# ── Findings ────────────────────────────────────────────────────────────────

def _quote(text: str) -> str:
    text = " ".join(str(text or "").split())
    return f"“{text[:40]}{'…' if len(text) > 40 else ''}”"


def authored_words(view: Any) -> set[str]:
    """Every piece of text the page's own config puts on it, as read (in the viewer's language)."""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            words = " ".join(value.split())
            if len(words) >= 2:
                found.add(words)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(view)
    return found


def _authored(words: str, authored: set[str]) -> bool:
    return words in authored or any(len(text) >= 8 and text in words for text in authored)


def _width_findings(width: dict[str, Any], authored: set[str]) -> tuple[list[str], list[str], list[str]]:
    """(errors, warnings) the page's designer fixes, and what only the platform can fix."""
    errors: list[str] = []
    warnings: list[str] = []
    platform: list[str] = []
    seen: set[str] = set()

    def add(into: list[str], message: str) -> None:
        if message not in seen:
            seen.add(message)
            into.append(message)

    on = _WIDTH_NAMES.get(int(width.get("width") or 0), f"at {width.get('width')}px wide")
    surfaces = width.get("surfaces") or []
    canvas = surfaces[0]["color"] if surfaces and surfaces[0].get("parent") is None else None
    by_index = {surface["i"]: surface for surface in surfaces}
    # Colours, fills and how a part sits on the page are the platform's: a designer picks words, blocks
    # and an accent, and the theme keeps any accent readable. What they show goes to the platform.
    for surface in surfaces:
        colour = surface.get("color")
        area = surface["rect"][2] * surface["rect"][3]
        if colour is None or surface["kind"] not in ("block",) or area < _CARD_AREA:
            continue
        tint = chroma(colour) or 0.0
        what = "the page's background" if surface.get("parent") is None else f"the card of {surface['where']}"
        if tint > _TINT_CHROMA:
            add(platform, f"{what} is tinted ({colour}) {on}: canvas and cards keep the platform's neutral "
                          "colours whatever the theme; the shop's colour goes only on what to act on and on numbers")
        parent = by_index.get(surface.get("parent"))
        through = colour_distance(colour, canvas) if canvas else None
        card = colour_distance(parent["color"], canvas) if canvas and parent and parent.get("color") else None
        if (parent is not None and parent.get("parent") is not None and through is not None and card is not None
                and through < _SAME_COLOUR and card > _SAME_COLOUR * 1.5):
            add(platform, f"inside the card of {parent['where']}, a block shows the page's background ({colour}) "
                          f"{on}, which reads as a hole through the card")
    for text in width.get("texts") or []:
        surface = by_index.get(text.get("surface"))
        colour, behind = _rgb(text.get("color")), _rgb((surface or {}).get("color"))
        if colour is None or behind is None or surface is None or surface["kind"] == "image":
            continue
        ratio = contrast_ratio(_over(colour, behind), behind)
        if ratio is None:
            continue
        large = text["size"] >= 24 or (text.get("bold") and text["size"] >= 18.6)
        if ratio < (3.0 if large else 4.5):
            add(platform, f"{_quote(text['text'])} in {text['where']} is hard to read {on}: its colour has "
                          f"{ratio:.1f}:1 contrast with what is behind it ({surface['color']}), below "
                          f"{'3' if large else '4.5'}:1")
    # Words are the designer's when its page wrote them; the platform's own labels and the records'
    # values are not, and what does not fit of those is the platform's to make room for.
    for cut in width.get("truncated") or []:
        words = " ".join(str(cut.get("text") or "").split())
        if not _authored(words, authored):
            # A record's long title ending in "…" is how a list shows it; a short label cut off is a fault.
            if len(words) <= _SHORT_WORDS:
                add(platform, f"{_quote(words)} in {cut['where']} does not fit {on} and is cut off")
        elif len(words) <= _SHORT_WORDS:
            add(errors, f"{_quote(words)} in {cut['where']} does not fit {on} and is cut off: give it room "
                        "or say it shorter")
        else:
            add(warnings, f"the line {_quote(words)} in {cut['where']} is cut off {on}: say it shorter so "
                          "it reads whole")
    for squeezed in width.get("squeezed") or []:
        words = " ".join(str(squeezed.get("text") or "").split())
        message = (f"{_quote(words)} in {squeezed['where']} is squeezed into a column a few letters wide "
                   f"({squeezed['lines']} lines) {on}")
        add(errors if _authored(words, authored) else platform,
            message + (": say it shorter, or put fewer things side by side" if _authored(words, authored) else ""))
    for wide in width.get("wide") or []:
        add(platform, f"part of {wide['where']} reaches past the page's edge {on} and is cut off")
    return errors, warnings, platform


def page_shot_findings(shot: dict[str, Any], authored: set[str] | None = None) -> dict[str, Any]:
    """What the drawn page shows: ``errors`` and ``warnings`` its designer fixes (in words it wrote),
    ``platform`` faults only the platform can fix, and ``limits``: what was not looked at.

    ``authored``: the text the page's config puts on it (``authored_words``).
    """
    errors: list[str] = []
    warnings: list[str] = []
    platform: list[str] = []
    limits: list[str] = []
    looked: list[int] = []
    for width in shot.get("widths") or []:
        size = int(width.get("width") or 0)
        if width.get("error"):
            limits.append(f"the page was not looked at {_WIDTH_NAMES.get(size, f'{size}px wide')}: {width['error']}")
            continue
        looked.append(size)
        for into, found in zip((errors, warnings, platform), _width_findings(width, authored or set())):
            into += [message for message in found if message not in into]
        if width.get("errors"):
            limits.append("the page reported a script error while drawing: " + "; ".join(width["errors"][:3]))
    if looked:
        limits.append("drawn with the sandbox's fonts, which are close to but not the person's own")
    return {"looked": looked, "errors": errors, "warnings": warnings, "platform": platform, "limits": limits}


# ── Drawing it ──────────────────────────────────────────────────────────────

async def shoot_page(preview: dict[str, Any], *, entity_id: str, user_id: str | None, requester: str,
                     locale: str | None = None, widths: tuple[int, ...] = WIDTHS) -> dict[str, Any]:
    """Draw ``preview`` (a page preview) in a one-shot sandbox; the runner's measurements, or ``{"error"}``."""
    from packages.core.services.sandbox_session_service import (
        SandboxBinding,
        SandboxBundle,
        SandboxLifetime,
        SandboxOwner,
        SandboxSession,
        SandboxSessionError,
        admit_sandbox,
        discard_one_shot_sandbox,
        sandbox_client_for,
        sandbox_exec_queue_params,
    )

    files = shot_bundle()
    if files is None:
        return {"error": "this deployment was built without the page bundle"}
    shot_input = {"preview": preview, "locale": locale or "en", "dark": False, "widths": list(widths)}
    bundle = SandboxBundle(
        skill_name="app-page-shot",
        files={**files, "shot-input.json": json.dumps(shot_input, ensure_ascii=False, default=str)},
        env={},
        source="workspace",
        auto_install=False,
        config={"network": "none"},
        lifetime=SandboxLifetime.ONE_SHOT,
        purpose="app-page-shot",
    )
    try:
        owner = SandboxOwner(entity_id=entity_id, user_id=user_id or "")
    except ValueError as exc:
        return {"error": f"no sandbox for this caller: {exc}"}
    admitted = await admit_sandbox(owner=owner, bundle=bundle,
                                   binding=SandboxBinding(background_requester=f"app-page-shot:{requester}"))
    if isinstance(admitted, SandboxSessionError):
        return {"error": f"no sandbox: {admitted.message}"}
    if not isinstance(admitted, SandboxSession):  # pragma: no cover - only durable runs park
        return {"error": "no sandbox: unexpected admission outcome"}
    sandbox_id = admitted.sandbox_id
    try:
        async with await sandbox_client_for(sandbox_id, timeout=float(_EXEC_SECONDS) + 60.0) as client:
            executed = await client.exec(
                sandbox_id=sandbox_id, command="python3 workspace_page_shot_runner.py .", timeout=_EXEC_SECONDS,
                workdir=admitted.workdir,
                **sandbox_exec_queue_params(work_area=f"app-page-shot:{requester}", skill=bundle.skill_name))
        if executed.exit_code != 0:
            killed = str(getattr(executed, "outcome_detail", "") or "").strip()
            return {"error": killed or (executed.stderr or "")[-500:] or f"the runner exited {executed.exit_code}"}
        return json.loads(executed.stdout or "{}")
    finally:
        if await discard_one_shot_sandbox(sandbox_id) != "destroyed":
            logger.warning("page shot sandbox %s could not be destroyed", sandbox_id)


async def look_at_page(read_preview, *, entity_id: str, user_id: str | None, requester: str,
                       locale: str | None = None) -> dict[str, Any]:
    """Read the page (``read_preview()`` → a page preview), draw it, and return its findings."""
    try:
        preview = await read_preview()
        shot = await asyncio.wait_for(
            shoot_page(preview, entity_id=entity_id, user_id=user_id, requester=requester, locale=locale),
            timeout=_SHOT_SECONDS)
    except asyncio.TimeoutError:
        shot = {"error": "no sandbox was free in time"}
    except Exception as exc:  # noqa: BLE001 - a check that cannot run never fails the page
        logger.warning("App page shot of %s failed: %s", requester, exc, exc_info=True)
        shot = {"error": f"the check could not run: {exc}"}
    if shot.get("error"):
        return {"looked": [], "errors": [], "warnings": [], "platform": [],
                "limits": [f"the page was not looked at: {shot['error']}"]}
    found = page_shot_findings(shot, authored_words(preview.get("view")))
    if found["platform"]:
        # Nobody designing this page can fix these; they are reported where the platform is fixed.
        logger.warning("App page shot of %s found platform faults: %s", requester, found["platform"])
    return found


def candidate_page_shot(*, entity_id: str, user_id: str | None, workspace_id: str | None,
                        draft_fields: dict[str, Any] | None):
    """How a designer's candidate is looked at: on its live Workspace, or as the page of a Workspace draft."""

    async def look(config: dict[str, Any], samples: list[dict[str, Any]]) -> dict[str, Any]:
        from types import SimpleNamespace

        if shot_bundle() is None:
            return {"looked": [], "errors": [], "warnings": [], "platform": [],
                    "limits": ["the page was not looked at: this deployment was built without the page bundle"]}

        from packages.core.database import async_session
        from packages.core.i18n import get_locale
        from packages.core.models.user import User
        from packages.core.models.workspace import Workspace
        from packages.core.services.workspace_page_preview import read_candidate_page, read_draft_page

        locale = get_locale()

        async def read() -> dict[str, Any]:
            # Read in a transaction of its own that is never kept; none stays open while it is drawn.
            async with async_session() as db:
                try:
                    user = await db.get(User, user_id) if user_id else None
                    if user is None:
                        raise RuntimeError("the page is read as the person who asked, and there is none")
                    if workspace_id:
                        workspace = await db.get(Workspace, workspace_id)
                        if workspace is None or workspace.entity_id != entity_id:
                            raise RuntimeError("the Workspace is gone")
                        return await read_candidate_page(db, workspace, config, user=user, samples=samples,
                                                         locale=locale)
                    draft = SimpleNamespace(id="candidate", entity_id=entity_id,
                                            fields={**(draft_fields or {}), "app_view": config})
                    return await read_draft_page(db, draft=draft, user=user, locale=locale)
                finally:
                    await db.rollback()

        return await look_at_page(read, entity_id=entity_id, user_id=user_id, locale=locale,
                                  requester=workspace_id or "workspace-draft")

    return look
