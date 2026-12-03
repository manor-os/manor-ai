"""The App page a person approves before their Workspace is built from a plan.

While a plan waits for the person, its Workflows and its App page are designed
first (the preview parts), so the page they see beside the plan is the real
page with sample records, not a picture of one. Each page they are shown is a
version; what they approve is the page that is created, and a page that has
to change while the rest is built comes back to them before it is created.

What counts as the page is what a person sees on it: the layout and look, the
words on it, which actions it offers and what its sections and views show.
Where its data comes from (sources, fields read, bindings) is the build's.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

# The parts designed while the plan waits for the person: the page needs the Workflows it shows.
PREVIEW_PARTS = ("workflows", "app")
# Draft field: each page the person was shown, newest last.
PAGE_VERSIONS_FIELD = "_page_versions"
_MAX_VERSIONS = 8
_TEXT_KEYS = ("title", "eyebrow", "description", "layout", "visual", "hero")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _block(block: dict[str, Any]) -> dict[str, Any]:
    return {"type": _text(block.get("type")), "title": _text(block.get("title")),
            "fields": [_text(field.get("label")) for field in block.get("fields") or [] if isinstance(field, dict)]}


def page_promises(app_view: dict[str, Any] | None) -> dict[str, Any]:
    """What a person sees of ``app_view``; ``{"standard": True}`` for the platform's own page."""
    if not isinstance(app_view, dict):
        return {"standard": True}
    labels = app_view.get("labels") if isinstance(app_view.get("labels"), dict) else {}
    return {
        **{key: _text(app_view.get(key)) for key in _TEXT_KEYS},
        "theme": dict(sorted((app_view.get("theme") or {}).items())) if isinstance(app_view.get("theme"), dict) else {},
        "actions": [[key, _text(labels.get(key))] for key in app_view.get("order") or [] if isinstance(key, str)],
        "hidden": sorted(key for key in app_view.get("hidden") or [] if isinstance(key, str)),
        "sections": [{"id": _text(row.get("id")), "block": _text(row.get("block")), "title": _text(row.get("title")),
                      "view": _text(row.get("view")), "items": [_text(item) for item in row.get("items") or []]}
                     for row in app_view.get("sections") or [] if isinstance(row, dict)],
        "views": [{"key": _text(row.get("key")), "title": _text(row.get("title")),
                   "blocks": [_block(block) for block in row.get("blocks") or [] if isinstance(block, dict)]}
                  for row in app_view.get("components") or [] if isinstance(row, dict)],
    }


def page_digest(app_view: dict[str, Any] | None) -> str:
    payload = json.dumps(page_promises(app_view), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def page_changes(before: dict[str, Any] | None, after: dict[str, Any] | None) -> list[dict[str, str]]:
    """What a person would notice changed between two pages: ``{what, key, change, title}`` rows.

    ``what`` is ``page`` (its words or look), ``action``, ``section`` or
    ``view``; ``change`` is ``added``, ``removed``, ``moved`` or ``changed``.
    """
    old, new = page_promises(before), page_promises(after)
    if old.get("standard") or new.get("standard"):
        return [] if old == new else [{"what": "page", "key": "page", "change": "changed", "title": ""}]
    rows: list[dict[str, str]] = []
    for key in (*_TEXT_KEYS, "theme"):
        if old.get(key) != new.get(key):
            rows.append({"what": "page", "key": key, "change": "changed", "title": _text(new.get(key))
                         if key != "theme" else ""})
    if {"title", "eyebrow"} <= {row["key"] for row in rows}:
        # A page shows its title, or its eyebrow where it has none: one heading, listed once.
        rows = [row for row in rows if row["key"] != "eyebrow"]

    def listed(what: str, old_rows: list, new_rows: list, key_of, title_of) -> None:
        old_keys, new_keys = [key_of(row) for row in old_rows], [key_of(row) for row in new_rows]
        old_by, new_by = dict(zip(old_keys, old_rows)), dict(zip(new_keys, new_rows))
        kept = [key for key in new_keys if key in old_by]
        moved = {key for key in kept if [k for k in old_keys if k in new_by].index(key) != kept.index(key)}
        for key in new_keys:
            if key not in old_by:
                rows.append({"what": what, "key": key, "change": "added", "title": title_of(new_by[key])})
            elif new_by[key] != old_by[key]:
                rows.append({"what": what, "key": key, "change": "changed", "title": title_of(new_by[key])})
            elif key in moved:
                rows.append({"what": what, "key": key, "change": "moved", "title": title_of(new_by[key])})
        for key in old_keys:
            if key not in new_by:
                rows.append({"what": what, "key": key, "change": "removed", "title": title_of(old_by[key])})

    listed("action", old["actions"], new["actions"], lambda row: row[0], lambda row: row[1])
    listed("section", old["sections"], new["sections"], lambda row: row["id"], lambda row: row["title"])
    listed("view", old["views"], new["views"], lambda row: row["key"], lambda row: row["title"])
    return rows


def page_versions(fields: dict[str, Any]) -> list[dict[str, Any]]:
    return [row for row in fields.get(PAGE_VERSIONS_FIELD) or [] if isinstance(row, dict)]


def record_page_version(fields: dict[str, Any], *, asked: str = "", from_build: bool = False) -> dict[str, Any] | None:
    """Keep the page ``fields`` now holds as the newest version the person is shown; None when it is the same page.

    ``asked`` is what the person asked to change, when they did; ``from_build``
    marks a page the build had to change after they approved one.
    """
    versions = page_versions(fields)
    page = fields.get("app_view") if isinstance(fields.get("app_view"), dict) else None
    digest = page_digest(page)
    if versions and versions[-1].get("digest") == digest:
        return None
    previous = versions[-1] if versions else None
    version = {
        "n": int(previous.get("n") or 0) + 1 if previous else 1,
        "digest": digest,
        "page": page,
        "changes": page_changes(previous.get("page"), page) if previous else [],
        **({"asked": asked[:300]} if asked.strip() else {}),
        **({"from_build": True} if from_build else {}),
        "at": datetime.now(timezone.utc).isoformat(),
    }
    fields[PAGE_VERSIONS_FIELD] = [*versions, version][-_MAX_VERSIONS:]
    return version


def current_page_version(fields: dict[str, Any]) -> dict[str, Any] | None:
    """The newest version, when it is still the page ``fields`` holds."""
    versions = page_versions(fields)
    page = fields.get("app_view") if isinstance(fields.get("app_view"), dict) else None
    return versions[-1] if versions and versions[-1].get("digest") == page_digest(page) else None


def approved_page(fields: dict[str, Any], confirmation: dict[str, Any]) -> str | None:
    """The page digest the person approved with the plan, if they approved one."""
    page = confirmation.get("page") if isinstance(confirmation, dict) else None
    return str(page) if page else None


def page_changed_since_approval(fields: dict[str, Any], confirmation: dict[str, Any]) -> list[dict[str, str]]:
    """How the page about to be created differs from the one approved; empty when it is the same."""
    approved = approved_page(fields, confirmation)
    page = fields.get("app_view") if isinstance(fields.get("app_view"), dict) else None
    if approved is None or approved == page_digest(page):
        return []
    shown = next((row for row in reversed(page_versions(fields)) if row.get("digest") == approved), None)
    return page_changes(shown.get("page") if shown else None, page) or [
        {"what": "page", "key": "page", "change": "changed", "title": ""}]
