"""Model resolver — single helper every caller uses to pick the right
LLM / image / voice / embedding model for a (user, entity, role) tuple.

Before this module existed, every call site repeated:

    from sqlalchemy import select
    from packages.core.models.user import Entity, User
    u = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    e = (await db.execute(select(Entity).where(Entity.id == entity_id))).scalar_one_or_none()
    user_prefs = u.preferences if u else None
    entity_settings = e.settings if e else None
    model = resolve_model_for_role(role, user_prefs, entity_settings)

…with subtly different mistakes in each copy (only reading the legacy
``user.llm_model`` column, forgetting one of the two layers, etc.). One
of them was even silently ignoring the Account-page picker.

This module collapses that into:

    from packages.core.services.model_resolver import resolve_model_for_user
    model = await resolve_model_for_user("image", user_id=..., entity_id=...)

Resolution order is tenant-scoped whenever an entity is known:

    entity.settings.models.{role}
      > entity.settings.models.{tier}  (text roles, ``TEXT_ROLE_MODEL_TIERS``)
      > legacy owner.preferences.models.{role}, then .models.{tier}
      > platform default override for the role
      > env (LLM_MODEL / OPENROUTER_MODEL — primary only)
      > DEFAULTS[role]

Callers that already have ``User`` / ``Entity`` objects in hand can use
``resolve_model_from_objects`` to skip the DB round-trip.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.sql import or_
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.models import (
    CATALOG_ONLY_ROLES,
    DEFAULTS,
    model_preference_is_available,
    resolve_model_for_role,
)

logger = logging.getLogger(__name__)


def _role_default(role: str) -> str:
    """Return a role's explicit default, including an intentional empty one."""

    return DEFAULTS[role] if role in DEFAULTS else DEFAULTS["primary"]


PRIMARY_BYOK_FALLBACK_LLM_ROLES: frozenset[str] = frozenset({
    "primary",
    "worker",
    "planner",
    "strategist",
    "plan_executor",
    "plan_supervisor",
    "task_runner",
    "chat",
    "chat_stream",
    "chat_extractor",
    "chat_insight_extraction",
    "conversation_summary",
    "consolidator_l1",
    "briefing",
    "outcome_evaluation",
    "goal_measurement",
    "skill",
    "skill_generator",
    "skill_matcher",
    "subagent",
    "workflow",
    "workflow_runner",
    "workflow_service",
    "workspace_setup",
    "workspace_architect",
    "agentic_loop",
    "channel",
    "channel_hold",
    "runtime_completion",
    "prompt_preview",
    "document_ai_draft",
    "docgen",
    "extract_data_tool",
    "knowledge_gen",
    "memory",
    "internal_worker",
    "system",
})


# AI Models tier each internal text role follows. AI Models exposes only the
# Primary and Worker chat models; every other text role runs the model the
# account picked for its tier before falling back to the platform's default
# for that role. Interactive and agentic work (what a person waits on, or
# what acts on their behalf) follows Primary; background bookkeeping follows
# Worker. Roles whose caller fixes the model (media analysis, listen-to-audio,
# Workspace recommendation and translation) never resolve a role model.
TEXT_ROLE_MODEL_TIERS: dict[str, str] = {
    **dict.fromkeys(
        (
            "skill",
            "skill_generator",
            "subagent",
            "workflow",
            "workflow_runner",
            "workflow_service",
            "task_runner",
            "planner",
            "plan_executor",
            "plan_supervisor",
            "strategist",
            "agentic_loop",
            "channel",
            "channel_hold",
            "chat",
            "chat_stream",
            "runtime_completion",
            "prompt_preview",
            "workspace_architect",
            "workspace_setup",
            "docgen",
            "document_ai_draft",
            "knowledge_gen",
            "extract_data_tool",
        ),
        "primary",
    ),
    **dict.fromkeys(
        (
            "memory",
            "conversation_summary",
            "chat_extractor",
            "chat_insight_extraction",
            "consolidator_l1",
            "briefing",
            "outcome_evaluation",
            "goal_measurement",
            "skill_matcher",
            "system",
            "internal_worker",
        ),
        "worker",
    ),
}


def text_role_model_tier(role: str) -> str | None:
    """The AI Models tier (``primary``/``worker``) a text role follows, if any."""

    return TEXT_ROLE_MODEL_TIERS.get(str(role or "").strip())


def sanitize_llm_api_key(api_key: str, source: str = "API key") -> str:
    """Sanitize a user/provider API key through the model resolver boundary."""

    from packages.core.ai.llm_client import _sanitize_api_key

    return _sanitize_api_key(api_key, source)


def detect_llm_provider_from_key(api_key: str) -> str | None:
    """Detect the provider family for a raw API key."""

    from packages.core.ai.llm_client import detect_provider_from_key

    return detect_provider_from_key(api_key)


def llm_provider_from_model(model: str | None) -> str | None:
    """Return the provider family implied by a model id."""

    from packages.core.ai.llm_client import provider_for_model

    return provider_for_model(model)


def llm_provider_from_base_url(base_url: str) -> str | None:
    """Return the provider family implied by a custom base URL."""

    from packages.core.ai.llm_client import _provider_from_base_url

    return _provider_from_base_url(base_url)


def resolve_llm_provider_base_url(model: str, api_key: str, base_url: str | None = None) -> str:
    """Resolve the provider base URL for a model/API-key pair."""

    from packages.core.ai.llm_client import resolve_provider_base_url

    return resolve_provider_base_url(model, api_key, base_url)


def normalize_llm_model_for_provider(model: str, base_url: str) -> str:
    """Normalize a catalog model id for a provider-native endpoint."""

    from packages.core.ai.llm_client import normalize_model_for_provider

    return normalize_model_for_provider(model, base_url)


def adapt_llm_chat_payload_for_provider(
    payload: dict,
    *,
    model: str,
    base_url: str,
    purpose: str = "runtime",
) -> None:
    """Apply the direct provider's native Chat Completions request adapter."""

    from packages.core.services.model_provider_adapters import (
        adapt_native_chat_completion_payload,
    )

    adapt_native_chat_completion_payload(
        payload,
        model_id=model,
        base_url=base_url,
        purpose="probe" if purpose == "probe" else "runtime",
    )


def default_llm_model() -> str:
    """Return the platform default LLM model through the resolver boundary."""

    from packages.core.ai.llm_client import get_llm_model

    return get_llm_model()


# ── DB-loading variant — most callers use this ──────────────────────────────

_PAYER_UNAVAILABLE = object()


async def _payer_scope(
    entity_id: Optional[str],
    *,
    workspace_id: Optional[str],
    db: Optional[AsyncSession],
) -> Any:
    """Return the entity whose models and keys serve this call: the payer.

    During a client delivery trial that is the provider, not the Workspace's
    data owner. Without ``workspace_id`` the bound billing context decides
    when it is for the same entity and names a Workspace. Returns
    ``_PAYER_UNAVAILABLE`` when the trial's provider is gone.
    """
    if not entity_id:
        return entity_id
    from packages.core.services.billing_payer import (
        TrialSponsorUnavailable,
        payer_entity_id,
        trial_provider_pays_enabled,
    )

    if not trial_provider_pays_enabled():
        return entity_id
    if workspace_id:
        try:
            if db is not None:
                return await payer_entity_id(db, entity_id, workspace_id)
            from packages.core.database import async_session

            async with async_session() as fresh:
                return await payer_entity_id(fresh, entity_id, workspace_id)
        except TrialSponsorUnavailable:
            return _PAYER_UNAVAILABLE
    from packages.core.ai.llm_client import CreditExhaustedError, _billing_ctx_var, billing_context_payer

    bound = _billing_ctx_var.get()
    if bound is None or bound.entity_id != entity_id or not bound.workspace_id:
        return entity_id
    try:
        return await billing_context_payer(bound, db=db)
    except CreditExhaustedError:
        return _PAYER_UNAVAILABLE


async def resolve_model_for_user(
    role: str,
    *,
    user_id: Optional[str] = None,
    entity_id: Optional[str] = None,
    db: Optional[AsyncSession] = None,
    workspace_id: Optional[str] = None,
) -> str:
    """Resolve the model id for a role, loading user prefs + entity
    settings as needed.

    ``workspace_id`` names the Workspace the call runs in: its payer's model
    settings apply (the provider during a client delivery trial).

    ``db`` is optional — when omitted, this opens its own short-lived
    session. Pass ``db`` when you're already inside a transaction so
    everything stays on one connection.

    Always returns a non-empty model id (falls back through ``DEFAULTS``).
    Never raises — DB failures log and fall through to defaults.
    """
    user_prefs = None
    entity_settings = None
    owner_prefs = None
    try:
        payer = await _payer_scope(entity_id, workspace_id=workspace_id, db=db)
    except Exception:
        logger.debug("model_resolver: payer lookup failed", exc_info=True)
        payer = entity_id
    if payer is not _PAYER_UNAVAILABLE:
        entity_id = payer

    if user_id or entity_id:
        try:
            if db is not None:
                user_prefs, entity_settings, _entity_plan_id, owner_prefs = await _load_prefs(
                    db, user_id, entity_id,
                )
            else:
                from packages.core.database import async_session
                async with async_session() as fresh:
                    user_prefs, entity_settings, _entity_plan_id, owner_prefs = await _load_prefs(
                        fresh, user_id, entity_id,
                    )
        except Exception as exc:
            logger.debug(
                "model_resolver: prefs lookup failed (role=%s user=%s entity=%s): %s",
                role, user_id, entity_id, exc,
            )

    from packages.core.services.model_settings import get_model_settings_cached
    platform_settings = await get_model_settings_cached(db)

    if entity_id:
        return (
            _resolve_entity_scoped_model(
                role,
                entity_settings=entity_settings,
                owner_prefs=owner_prefs,
                platform_settings=platform_settings,
            )
            or _role_default(role)
        )

    return (
        resolve_model_for_role(role, user_prefs, entity_settings, platform_settings)
        or _role_default(role)
    )


async def _load_prefs(
    db: AsyncSession,
    user_id: Optional[str],
    entity_id: Optional[str],
) -> tuple[Optional[dict], Optional[dict], Optional[str], Optional[dict]]:
    """Inner helper — loads (user.preferences, entity.settings,
    entity.plan_id) in one session. Returns ``None`` for missing rows.
    ``plan_id`` is needed so callers can apply the BYOK plan gate
    without a second round-trip."""
    # Imports kept local so this module can be imported during model
    # registration without circular issues.
    from packages.core.models.user import Entity, User

    user_prefs: Optional[dict] = None
    entity_settings: Optional[dict] = None
    entity_plan_id: Optional[str] = None
    owner_prefs: Optional[dict] = None

    if user_id:
        u = (await db.execute(
            select(User).where(User.id == user_id)
        )).scalar_one_or_none()
        if u:
            user_prefs = u.preferences
    if entity_id:
        e = (await db.execute(
            select(Entity).where(Entity.id == entity_id)
        )).scalar_one_or_none()
        if e is None:
            raise LookupError("Cannot verify model settings for a missing payer")
        entity_settings = e.settings
        entity_plan_id = getattr(e, "plan_id", None)
        owner_prefs = await load_entity_owner_preferences(db, entity_id)

    return user_prefs, entity_settings, entity_plan_id, owner_prefs


async def load_entity_owner_preferences(db: AsyncSession, entity_id: str) -> dict | None:
    """Return the active owner preferences for legacy BYOK/model fallback."""
    owner = await load_entity_owner(db, entity_id)
    return dict(owner.preferences or {}) if owner else None


async def load_entity_owner(db: AsyncSession, entity_id: str):
    """The active owner whose preferences are the legacy BYOK/model fallback."""
    from packages.core.models.user import User, UserMembership

    return (await db.execute(
        select(User)
        .outerjoin(
            UserMembership,
            (UserMembership.user_id == User.id)
            & (UserMembership.entity_id == entity_id)
            & (UserMembership.status == "active"),
        )
        .where(
            User.status == "active",
            or_(
                (User.entity_id == entity_id) & (User.role == "owner"),
                UserMembership.role == "owner",
            ),
        )
        .order_by(User.created_at.asc())
        .limit(1)
    )).scalar_one_or_none()


def _configured_model(
    role: str,
    settings: dict | None,
    platform_settings: dict | None,
) -> str | None:
    model_id = str(((settings or {}).get("models") or {}).get(role) or "").strip()
    disabled = set(
        ((platform_settings or {}).get("disabled_models") or {}).get(role) or []
    )
    if model_preference_is_available(role, model_id, disabled_models=disabled, settings=settings):
        return model_id
    return None


def _configured_tier_model(
    role: str,
    settings: dict | None,
    platform_settings: dict | None,
) -> str | None:
    """The AI Models tier model ``settings`` picked for text ``role``.

    It is validated as the tier's own pick (the tier's catalog and BYOK
    bindings), and a model the platform disabled for ``role`` is skipped.
    A role with its own saved key keeps that key's route: the tier's model
    could belong to another provider or endpoint.
    """
    tier = text_role_model_tier(role)
    if tier is None or _role_has_own_key(role, settings):
        return None
    model_id = _configured_model(tier, settings, platform_settings)
    disabled = set(
        ((platform_settings or {}).get("disabled_models") or {}).get(role) or []
    )
    return model_id if model_id and model_id not in disabled else None


def _role_has_own_key(role: str, settings: dict | None) -> bool:
    settings = settings or {}
    if str((settings.get("llm_api_keys") or {}).get(role) or "").strip():
        return True
    from packages.core.services.byok_provider_keys import role_key_bindings

    return role in role_key_bindings(settings)


def _uses_primary_byok_fallback(
    role: str,
    settings: dict | None,
    *,
    role_default_model: str | None = None,
) -> bool:
    """Whether an unconfigured chat role runs the Primary model on BYOK.

    A role with no model of its own inherits the Primary model when the
    team's Primary key would serve it and the role's platform default would
    not: pairing a Primary BYOK key with a platform default from another
    provider makes background jobs fail without Manor routing (self-hosted)
    or quietly spend credits.
    """
    if role not in PRIMARY_BYOK_FALLBACK_LLM_ROLES or role == "primary":
        return False
    settings = settings or {}
    role_keys = settings.get("llm_api_keys") or {}
    if str(role_keys.get(role) or "").strip():
        return False
    if str(role_keys.get("primary") or "").strip() or str(settings.get("llm_api_key") or "").strip():
        return True
    from packages.core.services.byok_provider_keys import role_key_bindings

    key_bindings = role_key_bindings(settings)
    if role in key_bindings:
        return False
    if "primary" in key_bindings:
        return True
    from packages.core.services.byok_provider_keys import (
        chat_provider_for_model,
        stored_provider_routes,
    )

    routes = stored_provider_routes(settings)
    if not routes:
        return False
    primary_provider = chat_provider_for_model(str((settings.get("models") or {}).get("primary") or ""))
    if primary_provider not in routes:
        return False
    return chat_provider_for_model(role_default_model) not in routes


def _resolve_entity_scoped_model(
    role: str,
    *,
    entity_settings: dict | None,
    owner_prefs: dict | None,
    platform_settings: dict | None,
) -> str:
    # Text roles that reuse the Primary BYOK credential must inherit its model
    # unless the same settings source explicitly configures the role. Pairing
    # a Primary OpenAI-compatible key with the platform worker default can make
    # background jobs fail even though interactive chat works.
    role_default = resolve_model_for_role(role, None, None, platform_settings) or _role_default(role)
    entity_fallback_to_primary = _uses_primary_byok_fallback(
        role, entity_settings, role_default_model=role_default,
    )
    owner_fallback_to_primary = _uses_primary_byok_fallback(
        role, owner_prefs, role_default_model=role_default,
    )
    # Per settings source: the role's own model, then the model the account
    # picked in AI Models for the role's tier, then the BYOK servability
    # fallback to Primary. Only then the platform's default for the role.
    return (
        _configured_model(role, entity_settings, platform_settings)
        or _configured_tier_model(role, entity_settings, platform_settings)
        or (
            _configured_model("primary", entity_settings, platform_settings)
            if entity_fallback_to_primary
            else None
        )
        or _configured_model(role, owner_prefs, platform_settings)
        or _configured_tier_model(role, owner_prefs, platform_settings)
        or (
            _configured_model("primary", owner_prefs, platform_settings)
            if owner_fallback_to_primary
            else None
        )
        or role_default
    )


async def resolve_llm_metadata_for_user(
    role: str,
    *,
    user_id: Optional[str] = None,
    entity_id: Optional[str] = None,
    db: Optional[AsyncSession] = None,
    workspace_id: Optional[str] = None,
    selected_model: str | None = None,
    payer_entity_id: str | None = None,
) -> dict | None:
    """Resolve BYOK metadata for a role, loading preferences as needed.

    Configured text BYOK must either serve the selected model or fail
    closed, including a saved key suppressed by the plan gate.

    A payer already verified by the billing context can be supplied directly;
    otherwise ``workspace_id`` (or the bound context) selects the payer's keys.
    Metadata resolved for a payer other than ``entity_id`` carries
    ``_byok_entity_id`` so the LLM client can refuse a key whose owner is
    not the payer of the call it serves."""

    if not user_id and not entity_id:
        return None
    requested_entity_id = entity_id
    try:
        payer = payer_entity_id or await _payer_scope(entity_id, workspace_id=workspace_id, db=db)
    except Exception:
        logger.debug("model_resolver: payer lookup failed for BYOK", exc_info=True)
        return _unverified_text_route(role)
    if payer is _PAYER_UNAVAILABLE:
        return _unverified_text_route(role)
    entity_id = payer
    metadata = await _resolve_llm_metadata(role, user_id=user_id, entity_id=entity_id, db=db, selected_model=selected_model)
    if metadata and entity_id and entity_id != requested_entity_id:
        metadata = {**metadata, "_byok_entity_id": entity_id}
    return metadata


async def _resolve_llm_metadata(
    role: str,
    *,
    user_id: Optional[str],
    entity_id: Optional[str],
    db: Optional[AsyncSession],
    selected_model: str | None = None,
) -> dict | None:
    try:
        if db is not None:
            user_prefs, entity_settings, entity_plan_id, owner_prefs = await _load_prefs(
                db, user_id, entity_id,
            )
        else:
            from packages.core.database import async_session
            async with async_session() as fresh:
                user_prefs, entity_settings, entity_plan_id, owner_prefs = await _load_prefs(
                    fresh, user_id, entity_id,
                )
    except Exception as exc:
        logger.debug(
            "model_resolver: llm metadata lookup failed (role=%s user=%s entity=%s): %s",
            role, user_id, entity_id, exc,
        )
        return _unverified_text_route(role)
    try:
        from packages.core.services.model_settings import get_model_settings_cached

        platform_settings = {} if selected_model else await get_model_settings_cached(db)
        selected_model = selected_model or (
            _resolve_entity_scoped_model(
                role,
                entity_settings=entity_settings,
                owner_prefs=owner_prefs,
                platform_settings=platform_settings,
            )
            if entity_id
            else resolve_model_for_role(
                role,
                user_prefs,
                entity_settings,
                platform_settings,
            )
        )
    except Exception:
        logger.debug("model_resolver: selected model lookup failed for BYOK", exc_info=True)
        return _unverified_text_route(role)
    if entity_id and not byok_allowed_for_plan(entity_plan_id):
        if _settings_have_byok(entity_settings) or _settings_have_byok(owner_prefs):
            logger.info(
                "model_resolver: BYOK suppressed by plan gate "
                "(entity_plan=%s role=%s user=%s)",
                entity_plan_id, role, user_id,
            )
        from packages.core.services.byok_provider_keys import text_byok_configured

        return _unverified_text_route(role) if any(text_byok_configured(s) for s in (entity_settings, owner_prefs)) else None
    if entity_id:
        from packages.core.services.byok_provider_keys import entity_key_store_is_authoritative

        metadata = resolve_llm_metadata_from_settings(
            entity_settings, role=role, source="entity", selected_model=selected_model,
        )
        if metadata is not None or entity_key_store_is_authoritative(entity_settings):
            return metadata
        return resolve_llm_metadata_from_settings(
            owner_prefs, role=role, source="owner_legacy", selected_model=selected_model,
        )
    return resolve_llm_metadata_from_preferences(
        user_prefs,
        role=role,
        selected_model=selected_model,
    )


# ── Object-loaded variant — for callers that already have rows ──────────────

def resolve_model_from_objects(
    role: str,
    *,
    user=None,
    entity=None,
) -> str:
    """Same logic as ``resolve_model_for_user`` but takes the already-
    loaded ``User`` / ``Entity`` SQLAlchemy objects directly. Use this
    when you've just queried them anyway — saves a round trip."""
    user_prefs = getattr(user, "preferences", None) if user is not None else None
    entity_settings = getattr(entity, "settings", None) if entity is not None else None
    # Sync path — uses the last-known platform settings cache (no refresh).
    from packages.core.services.model_settings import get_model_settings_sync
    platform_settings = get_model_settings_sync()
    if entity is not None:
        owner_prefs = user_prefs if getattr(user, "role", None) == "owner" else None
        return _resolve_entity_scoped_model(
            role,
            entity_settings=entity_settings,
            owner_prefs=owner_prefs,
            platform_settings=platform_settings,
        )
    return (
        resolve_model_for_role(role, user_prefs, entity_settings, platform_settings)
        or _role_default(role)
    )


def resolve_model_from_context(ctx, role: str = "primary") -> str:
    """Resolve a model from a runtime/prompt context with loaded objects."""

    resolved_model = str(getattr(ctx, "model", "") or "").strip()
    if resolved_model:
        return resolved_model

    return resolve_model_from_objects(
        role,
        user=getattr(ctx, "user", None),
        entity=getattr(ctx, "entity", None),
    )


def resolve_llm_metadata_from_preferences(
    prefs: dict | None,
    role: str = "primary",
    *,
    selected_model: str | None = None,
) -> dict | None:
    """Resolve BYOK metadata for an LLM role from user preferences.

    Returns ``None`` when the request should use platform-managed keys.
    OpenRouter keys are deliberately ignored here so BYOK cannot bypass Manor
    credit accounting.
    """

    return resolve_llm_metadata_from_settings(
        prefs,
        role=role,
        source="user",
        selected_model=(
            selected_model
            if selected_model is not None
            else resolve_model_for_role(role, prefs)
        ),
    )


def _settings_have_byok(settings: dict | None) -> bool:
    from packages.core.services.byok_provider_keys import settings_have_provider_keys

    from packages.core.services.byok_provider_keys import custom_endpoints

    settings = settings or {}
    return bool(
        settings.get("llm_api_key")
        or settings.get("llm_api_keys")
        or settings_have_provider_keys(settings)
        or custom_endpoints(settings)
    )


# Metadata field carrying every saved chat key by provider, so the LLM client
# can pick the key of the model a call actually runs (an agent's fixed model,
# a workflow step's model) rather than the role's selected model.
LLM_PROVIDER_KEYS_METADATA = "llm_provider_keys"
BYOK_REQUIRED = "_byok_required"


def _unverified_text_route(role: str) -> dict | None:
    return {BYOK_REQUIRED: True} if role in PRIMARY_BYOK_FALLBACK_LLM_ROLES else None


# Model a role-bound custom credential (own endpoint) was resolved for.
BYOK_BOUND_MODEL_METADATA = "_byok_model"
# Provider whose saved key goes through a third-party relay (its own base URL).
BYOK_RELAY_METADATA = "_byok_relay"
# Model a credential was explicitly saved and tested with: that model is its own,
# whatever the key looks like, and it is sent under this id.
BYOK_TESTED_MODEL_METADATA = "_byok_tested_model"


def resolve_llm_metadata_from_settings(
    settings: dict | None,
    role: str = "primary",
    *,
    source: str = "settings",
    selected_model: str | None = None,
) -> dict | None:
    """Resolve native-provider BYOK metadata from a settings document.

    Chat roles use the team's key for the provider of ``selected_model``. A
    role bound to a custom endpoint, or a role key saved with its own endpoint,
    keeps serving only the model it was tested with. Media and embedding roles
    use the saved key they picked for their model (or an older role-bound key).
    """

    from packages.core.services.byok_provider_keys import role_key_route

    settings = settings or {}
    if role not in PRIMARY_BYOK_FALLBACK_LLM_ROLES:
        meta = _role_key_metadata(settings, role, source=source, selected_model=selected_model)
        picked = role_key_route(settings, role, selected_model) if meta is None else None
        if picked is not None:
            meta = {"llm_api_key": picked["api_key"]}
            if picked.get("base_url"):
                meta["llm_base_url"] = picked["base_url"]
        return meta

    from packages.core.services.byok_provider_keys import (
        bound_text_endpoint,
        chat_provider_for_model,
        legacy_provider_roles,
        provider_routes_from_settings,
        text_byok_configured,
    )

    selected = str(selected_model or "").strip()
    routes = provider_routes_from_settings(settings)
    selected_provider = chat_provider_for_model(selected)
    endpoint = role_key_route(settings, role, selected)
    if endpoint is not None:
        meta = {"llm_api_key": endpoint["api_key"], BYOK_TESTED_MODEL_METADATA: selected}
        if endpoint.get("base_url"):
            meta["llm_base_url"] = endpoint["base_url"]
        limits = model_limits_from_settings(settings, role, selected) or model_limits_from_settings(
            settings, "primary", selected
        )
        if limits:
            from packages.core.services.model_context_window import MODEL_LIMITS_METADATA_KEY

            meta[MODEL_LIMITS_METADATA_KEY] = limits
    else:
        meta = _role_key_metadata(
            settings,
            role,
            source=source,
            selected_model=selected,
            # A model without a known provider (a bare or self-hosted id) keeps
            # the role's saved credential, whatever provider its key looks like.
            provider_roles=frozenset(legacy_provider_roles(settings)) if selected_provider else frozenset(),
        )
        if meta is None and (bound := bound_text_endpoint(settings, selected, role)):
            meta = {"llm_api_key": bound["api_key"], "llm_base_url": bound["base_url"],
                    BYOK_TESTED_MODEL_METADATA: bound["model"]}
    if meta is not None and selected:
        # Tells the LLM client this credential is the team's own for ``selected``:
        # those calls run on it or fail, and other models switch to the matching
        # provider key.
        meta[BYOK_BOUND_MODEL_METADATA] = selected
    else:
        route = routes.get(selected_provider or "")
        if route:
            meta = {"llm_api_key": route["api_key"]}
            if route.get("base_url"):
                meta["llm_base_url"] = route["base_url"]
            if route.get("relay"):
                meta[BYOK_RELAY_METADATA] = selected_provider
            limits = (
                model_limits_from_settings(settings, role, selected)
                or model_limits_from_settings(settings, "primary", selected)
            )
            if limits:
                from packages.core.services.model_context_window import MODEL_LIMITS_METADATA_KEY

                meta[MODEL_LIMITS_METADATA_KEY] = limits
    if routes:
        meta = {**(meta or {}), LLM_PROVIDER_KEYS_METADATA: {p: dict(r) for p, r in routes.items()}}
    return meta or (_unverified_text_route(role) if text_byok_configured(settings) else None)


def _role_key_metadata(
    settings: dict,
    role: str,
    *,
    source: str,
    selected_model: str | None,
    provider_roles: frozenset[str] = frozenset(),
) -> dict | None:
    """Metadata for the key saved on ``role`` (or its tier's, or Primary's), bound to one model.

    ``provider_roles`` names roles whose key is a provider key; those are
    resolved by provider instead.
    """
    role_keys = settings.get("llm_api_keys") or {}
    tier = text_role_model_tier(role)
    if not role_keys.get(role) and tier and tier != "primary" and role_keys.get(tier):
        tier_model = str(
            (settings.get("llm_api_key_models") or {}).get(tier)
            or (settings.get("models") or {}).get(tier)
            or ""
        ).strip()
        if tier_model and tier_model == str(selected_model or "").strip():
            # A role running its tier's model uses the tier's own key.
            return _role_key_metadata(
                settings, tier, source=source,
                selected_model=selected_model, provider_roles=provider_roles,
            )
    fallback_to_primary = role in PRIMARY_BYOK_FALLBACK_LLM_ROLES
    key_role = role if role_keys.get(role) else "primary"
    if key_role in provider_roles:
        return None
    api_key = (
        role_keys.get(role)
        or (role_keys.get("primary") if fallback_to_primary else "")
        or (settings.get("llm_api_key", "") if fallback_to_primary else "")
    )
    if not api_key or not str(api_key).strip():
        return None
    key_model_bindings = settings.get("llm_api_key_models") or {}
    # Catalog-only role credentials must carry an explicit model binding.
    # Older settings documents sometimes retained a media-role key after its
    # catalog model was removed; treating ``models.{role}`` as an implicit
    # binding would silently resurrect that stale credential against the new
    # default. The account model endpoints persist ``llm_api_key_models``
    # whenever a role key is saved, while primary and general LLM-role
    # credentials remain compatible with legacy settings.
    if key_role in CATALOG_ONLY_ROLES and key_role not in key_model_bindings:
        return None
    bound_model = str(
        key_model_bindings.get(key_role)
        or ((settings.get("models") or {}).get(key_role) if key_role in PRIMARY_BYOK_FALLBACK_LLM_ROLES else "")
        or ""
    ).strip()
    if bound_model and bound_model != str(selected_model or "").strip():
        return None
    key = sanitize_llm_api_key(str(api_key), f"{source}.{role}_api_key")
    if not key or key.startswith("sk-or-"):
        return None
    meta: dict = {"llm_api_key": key}
    if key_model_bindings.get(key_role):
        # Saved with this model after a live test; an implicit binding (an old Primary
        # key that only follows models.primary) keeps the provider checks.
        meta[BYOK_TESTED_MODEL_METADATA] = bound_model
    role_urls = settings.get("llm_base_urls") or {}
    base_url = role_urls.get(key_role) or (settings.get("llm_base_url", "") if key_role == "primary" else "")
    if base_url and str(base_url).strip():
        if not bound_model and fallback_to_primary:
            from packages.core.services.model_provider_handlers import provider_from_base_url

            if not provider_from_base_url(str(base_url)):
                return None
        meta["llm_base_url"] = str(base_url).strip()
    limits = model_limits_from_settings(settings, key_role, bound_model or str(selected_model or "").strip())
    if limits:
        from packages.core.services.model_context_window import MODEL_LIMITS_METADATA_KEY

        meta[MODEL_LIMITS_METADATA_KEY] = limits
    return meta


def model_limits_from_settings(settings: dict | None, role: str, model: str) -> dict | None:
    """Limits declared with ``role``'s BYOK credential, when bound to ``model``.

    Stored as ``settings.llm_model_limits[role] = {"model", "context_window_tokens",
    "max_output_tokens"}``; an entry saved for another model is stale.
    """
    from packages.core.services.model_context_window import normalize_model_limits

    entry = ((settings or {}).get("llm_model_limits") or {}).get(role)
    if not isinstance(entry, dict) or not model or str(entry.get("model") or "").strip() != model:
        return None
    try:
        limits = normalize_model_limits(entry.get("context_window_tokens"), entry.get("max_output_tokens"))
    except ValueError:
        logger.warning("model_resolver: ignoring invalid llm_model_limits for role=%s", role)
        return None
    return {"model": model, **limits} if limits else None


def resolve_llm_metadata_from_objects(
    role: str = "primary",
    *,
    user=None,
    entity=None,
) -> dict | None:
    """Resolve BYOK metadata from already-loaded user/entity objects.

    On the public Free plan (``plan_free``), a stored text key cannot
    be used and does not authorize managed billing. Customers grandfathered onto
    ``plan_free_legacy`` keep BYOK access."""

    plan_id = getattr(entity, "plan_id", None) if entity is not None else None
    entity_settings = getattr(entity, "settings", None) if entity is not None else None
    if not byok_allowed_for_plan(plan_id):
        from packages.core.services.byok_provider_keys import text_byok_configured

        owner = getattr(user, "preferences", None) if getattr(user, "role", None) == "owner" else None
        return _unverified_text_route(role) if any(text_byok_configured(s) for s in (entity_settings, owner)) else None
    selected_model = resolve_model_from_objects(role, user=user, entity=entity)
    entity_metadata = resolve_llm_metadata_from_settings(
        entity_settings,
        role=role,
        source="entity",
        selected_model=selected_model,
    )
    if entity_metadata:
        return entity_metadata
    prefs = getattr(user, "preferences", None) if user is not None else None
    if entity is not None and getattr(user, "role", None) != "owner":
        return None
    return resolve_llm_metadata_from_preferences(
        prefs,
        role=role,
        selected_model=selected_model,
    )


# ── BYOK plan gate ──────────────────────────────────────────────────

# Plans on which BYOK (Bring Your Own Key) is suppressed. The set is
# intentionally a hard-coded denylist rather than an allowlist so that
# any new plan added through ``subscription_plans`` (including custom
# Enterprise rows) gets BYOK by default. The public Free tier is the
# only plan where suppressing BYOK matters — without it, Free users
# would route their own API key through Manor's orchestration layer
# and never have a reason to upgrade.
#
# Existing Free entities migrated to ``plan_free_legacy`` keep BYOK
# access intact (grandfathered).
BYOK_BLOCKED_PLANS: frozenset[str] = frozenset({"plan_free"})


def byok_allowed_for_plan(plan_id: Optional[str]) -> bool:
    """True iff the given plan permits BYOK keys to take effect.

    NULL / missing plan_id → True (we don't want to break callers
    that aren't yet plan-aware; the credit gate will still apply).
    """
    if os.getenv("DEPLOYMENT_MODE", "oss").strip().lower() != "cloud":
        return True
    if plan_id is None:
        return True
    return plan_id not in BYOK_BLOCKED_PLANS


def resolve_llm_metadata_from_context(ctx, role: str = "primary") -> dict | None:
    """Resolve BYOK metadata from a runtime/prompt context."""

    resolved_metadata = getattr(ctx, "llm_metadata", None)
    if isinstance(resolved_metadata, dict) and resolved_metadata:
        return dict(resolved_metadata)

    return resolve_llm_metadata_from_objects(
        role,
        user=getattr(ctx, "user", None),
        entity=getattr(ctx, "entity", None),
    )


__all__ = [
    "resolve_model_for_user",
    "resolve_model_from_objects",
    "resolve_model_from_context",
    "resolve_llm_metadata_for_user",
    "resolve_llm_metadata_from_objects",
    "resolve_llm_metadata_from_context",
    "resolve_llm_metadata_from_preferences",
    "resolve_llm_metadata_from_settings",
    "load_entity_owner_preferences",
    "PRIMARY_BYOK_FALLBACK_LLM_ROLES",
    "TEXT_ROLE_MODEL_TIERS",
    "text_role_model_tier",
    "byok_allowed_for_plan",
    "BYOK_BLOCKED_PLANS",
]
