"""A Workspace's routing of built-in required Skill invocation policies."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def workspace_skill_routing(settings: Any) -> dict[str, str | None]:
    """Read ``settings["skill_routing"]`` of a Workspace.

    It maps a built-in Skill slug whose required invocation policy should not
    decide this Workspace's work to the built-in Skill that owns that job here,
    or to ``None`` to drop the policy. The policy's trigger text stays the
    trusted built-in's own; only the Skill it names changes, and only to
    another packaged built-in, so a Workspace hands a generic job to its domain
    Skill without authoring prompt text. Malformed or unknown entries are
    ignored.
    """

    raw = settings.get("skill_routing") if isinstance(settings, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    from packages.core.services.builtin_skill_loader import (
        packaged_builtin_skill_declaration,
    )

    routing: dict[str, str | None] = {}
    for key, value in raw.items():
        slug = str(key or "").strip()
        if not _SKILL_SLUG_RE.match(slug):
            continue
        if value is None:
            routing[slug] = None
            continue
        target = str(value or "").strip()
        if (
            target
            and target != slug
            and _SKILL_SLUG_RE.match(target)
            and packaged_builtin_skill_declaration(target) is not None
        ):
            routing[slug] = target
    return routing
