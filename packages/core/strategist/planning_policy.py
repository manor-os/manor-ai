"""A Workspace's planning policy: what its own reviews plan from.

It lives at ``operating_model["strategist"]`` next to keys only Blueprints
set (cadence, trigger conditions, contracts), and the review prompt renders
it (``runtime_strategist_template_block``). The Architect writes it from the
brief, a Draft carries it as its ``strategist`` field, and Blueprints export
it. Only the keys a review reads are kept, each bounded, so a long brief
cannot crowd the review's own context.
"""
from __future__ import annotations

from typing import Any

PLANNING_POLICY_KEYS = ("business_model", "priors", "do_not_propose", "proposal_shape", "voice")

STRATEGIST_PROMPT_SKILL_SLUG = "strategist_system_prompt"
"""A Skill with this slug whose home is a Workspace replaces that Workspace's
review preamble; Workspace export carries it. ``system_prompt_override`` in
the planning policy still wins over it."""

_TEXT_LIMIT = 600
_ITEM_LIMIT = 300
_MAX_ITEMS = 12
_MAX_TASKS_PER_CYCLE = 10


def _text(value: Any, limit: int = _TEXT_LIMIT) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


def _items(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple)) else [value] if isinstance(value, str) else []
    items: list[str] = []
    for item in values:
        text = _text(item, _ITEM_LIMIT)
        if text and text not in items:
            items.append(text)
    return items[:_MAX_ITEMS]


def _business_model(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return {"model_type": _text(value)} if _text(value) else {}
    if not isinstance(value, dict):
        return {}
    model: dict[str, Any] = {}
    for key in ("model_type", "primary_signal", "decision_window"):
        if _text(value.get(key)):
            model[key] = _text(value.get(key))
    for key in ("secondary_signals", "anti_signals"):
        if _items(value.get(key)):
            model[key] = _items(value.get(key))
    return model


def _proposal_shape(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    shape: dict[str, Any] = {}
    cap = value.get("max_tasks_per_cycle")
    if isinstance(cap, int) and not isinstance(cap, bool) and 0 <= cap <= _MAX_TASKS_PER_CYCLE:
        shape["max_tasks_per_cycle"] = cap
    if _items(value.get("preferred_categories")):
        shape["preferred_categories"] = _items(value.get("preferred_categories"))
    return shape


def _voice(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return {"style": _text(value)} if _text(value) else {}
    if not isinstance(value, dict):
        return {}
    voice: dict[str, Any] = {}
    if _text(value.get("style")):
        voice["style"] = _text(value.get("style"))
    if _items(value.get("examples")):
        voice["examples"] = _items(value.get("examples"))
    return voice


def normalize_planning_policy(value: Any) -> dict[str, Any]:
    """The readable planning keys of ``value``, bounded; ``{}`` when none."""
    if not isinstance(value, dict):
        return {}
    policy = {
        "business_model": _business_model(value.get("business_model")),
        "priors": _items(value.get("priors")),
        "do_not_propose": _items(value.get("do_not_propose")),
        "proposal_shape": _proposal_shape(value.get("proposal_shape")),
        "voice": _voice(value.get("voice")),
    }
    return {key: item for key, item in policy.items() if item}


def has_planning_policy(strategist: Any) -> bool:
    """Whether a stored Strategist template says anything a review plans from."""
    return bool(normalize_planning_policy(strategist))
