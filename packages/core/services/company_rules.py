"""A company's baseline rules: what no Workspace in it may go beyond.

Kept in ``entity.settings["company_rules"]`` and set by the company's admins:

* ``allowed_models``: the text models AI work may call. Every model call bound
  to the company is checked where its route is chosen
  (``llm_client.resolve_llm_routing_for_model``), so no Agent, Flow step or
  Workspace pin gets past it. Absent means every model the platform offers.
* ``max_workspace_level``: how far a Workspace may run on its own: 0 nothing
  of its own, 1 its own database, 2 its own service as well. Checked where a
  database is created and where a service release is recorded, so a coding
  tool, an AI tool and a Blueprint install or upgrade all stop at it. What a
  Workspace already has keeps running; only going higher is refused.

Which actions need approval is not here: that is the company's existing
governance policy and approval matrix.
"""
from __future__ import annotations

import time
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

RULES_KEY = "company_rules"
LEVELS = {0: "standard", 1: "own database", 2: "own service"}
MAX_ALLOWED_MODELS = 200
# Each model call reads the rule; a change reaches running workers within this long.
_CACHE_SECONDS = 30.0
_cache: dict[str, tuple[float, Optional[frozenset[str]]]] = {}


class CompanyRuleError(Exception):
    """Something the company's rules do not allow."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def parse_rules(raw: Any) -> dict[str, Any]:
    """Check a rules object; returns it with only the keys that are set."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise CompanyRuleError("bad_rules", "Company rules must be an object.")
    unknown = set(raw) - {"allowed_models", "max_workspace_level"}
    if unknown:
        raise CompanyRuleError("bad_rules", f"Unknown company rules: {', '.join(sorted(unknown))}.")
    rules: dict[str, Any] = {}
    models = raw.get("allowed_models")
    if models is not None:
        if not isinstance(models, list) or not models or len(models) > MAX_ALLOWED_MODELS or any(
            not isinstance(model, str) or not model.strip() for model in models
        ):
            raise CompanyRuleError(
                "bad_rules", f"allowed_models is a list of 1 to {MAX_ALLOWED_MODELS} model ids, or null for all.",
            )
        rules["allowed_models"] = sorted({model.strip() for model in models})
    level = raw.get("max_workspace_level")
    if level is not None:
        if isinstance(level, bool) or level not in LEVELS:
            raise CompanyRuleError("bad_rules", "max_workspace_level is 0, 1 or 2, or null for no limit.")
        rules["max_workspace_level"] = level
    return rules


def rules_from_settings(settings: Any) -> dict[str, Any]:
    try:
        return parse_rules((settings or {}).get(RULES_KEY) if isinstance(settings, dict) else None)
    except CompanyRuleError:
        return {}  # a rule that cannot be read is no rule; saving validates it


async def rules_for(db: AsyncSession, entity_id: str) -> dict[str, Any]:
    from packages.core.models.user import Entity

    settings = (await db.execute(select(Entity.settings).where(Entity.id == entity_id))).scalar_one_or_none()
    return rules_from_settings(settings)


async def save_rules(db: AsyncSession, entity_id: str, raw: Any) -> dict[str, Any]:
    """Store the rules (the caller commits); returns what was stored."""
    from packages.core.models.user import Entity

    rules = parse_rules(raw)
    entity = (await db.execute(select(Entity).where(Entity.id == entity_id).with_for_update())).scalar_one()
    settings = dict(entity.settings or {})
    if rules:
        settings[RULES_KEY] = rules
    else:
        settings.pop(RULES_KEY, None)
    entity.settings = settings
    await db.flush()
    _cache.pop(entity_id, None)
    return rules


def models_in_use_outside(settings: Any, rules: dict[str, Any]) -> list[str]:
    """The company's own chosen text models that the allowed list leaves out (their calls would stop)."""
    allowed = rules.get("allowed_models")
    if not allowed:
        return []
    chosen = (settings or {}).get("models") if isinstance(settings, dict) else None
    if not isinstance(chosen, dict):
        return []
    return sorted({value for value in chosen.values() if isinstance(value, str) and value and value not in allowed})


async def require_level(db: AsyncSession, *, entity_id: str, level: int, workspace_id: str) -> None:
    """Refuse taking a Workspace to ``level`` when the plan or the company's rules do not allow it.

    Levels 1 and 2 (own database, own service) come with the Pro plan and
    above. A Workspace already there keeps what it has; this guards going
    further.
    """
    if level >= 1:
        from packages.core.services.plan_features import WORKSPACE_RUNTIME, WORKSPACE_RUNTIME_REQUIRED, plan_includes

        if not await plan_includes(db, entity_id, WORKSPACE_RUNTIME):
            raise CompanyRuleError(*WORKSPACE_RUNTIME_REQUIRED)
    highest = (await rules_for(db, entity_id)).get("max_workspace_level")
    if highest is not None and level > highest:
        raise CompanyRuleError(
            "company_rule",
            f"Your company allows Workspaces up to level {highest} ({LEVELS[highest]}); "
            f"this would take the Workspace to level {level} ({LEVELS[level]}). A company admin can change "
            "this under Settings › Company rules.",
        )


async def allowed_models(entity_id: str) -> Optional[frozenset[str]]:
    """The company's allowed text models, or None for all. Read through a short cache: it runs on every call."""
    now = time.monotonic()
    cached = _cache.get(entity_id)
    if cached is not None and now - cached[0] < _CACHE_SECONDS:
        return cached[1]
    from packages.core.database import async_session

    async with async_session() as db:
        models = (await rules_for(db, entity_id)).get("allowed_models")
    value = frozenset(models) if models else None
    _cache[entity_id] = (now, value)
    return value
