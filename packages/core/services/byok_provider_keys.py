"""BYOK chat keys stored per provider.

A team saves one native key per chat provider in
``entity.settings.llm_provider_keys``::

    {"anthropic": {"api_key": "sk-ant-...", "updated_at": "2026-11-13T..."},
     "moonshotai": {"api_key": "sk-...", "base_url": "<official regional endpoint>",
                    "updated_at": "..."}}

Every chat call then uses the key of the provider of the model it calls, so a
Primary model on Anthropic, a Worker on DeepSeek and an agent fixed to an
OpenAI model each run on the team's own key for that provider.

Settings saved before this layout kept one key per model role
(``llm_api_keys[role]`` with ``llm_api_key_models`` / ``llm_base_urls`` and the
legacy single ``llm_api_key``). Those keys are read here as provider keys when
they provably belong to one native provider: an official endpoint (or none)
and a model binding or key prefix naming the provider. A role key saved with
a custom or self-hosted endpoint is not a provider key; it keeps serving only
the model it was tested with. Nothing is rewritten on read, so no saved key is
lost; a key saved explicitly for a provider wins over a legacy role key.

A key saved for a provider may name a third-party relay instead of the
provider's endpoint (``base_url`` any public HTTPS URL): the relay speaks the
provider's API for its models with its own key, so such a route is marked
``relay`` and the key's prefix is not checked against the provider.

Media providers (xAI, Seedance, Kling, Zyphra, OpenRouter for its speech and
music models, …) save their keys in the same field. Unlike chat, a media role
uses a saved key only when it picks one for its model.

A model no provider key serves (a self-hosted vLLM, an aggregator outside the
catalog) runs on a custom endpoint: an OpenAI-compatible base URL and key saved
in ``llm_custom_endpoints`` under a generated id.

A role picks a saved key with ``llm_role_keys[role] = {"key", "model"}``, where
``key`` is ``provider:<provider>`` or ``endpoint:<id>``; the binding serves only
that model, like the role keys it replaces. Chat roles store only endpoint
picks, since a chat provider's key serves its models in every role.

``migrate_role_credentials`` turns role keys into provider keys or custom
endpoints so keys live in one place. The owner's next visit to the model
settings, or any key or model write, saves its result; other views apply it on
read, and the runtime still reads role keys that were never moved.
"""
from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import urlsplit

LLM_PROVIDER_KEYS_FIELD = "llm_provider_keys"
LLM_CUSTOM_ENDPOINTS_FIELD = "llm_custom_endpoints"
LLM_ROLE_KEYS_FIELD = "llm_role_keys"
LLM_KEY_STORE_MIGRATED_FIELD = "llm_key_store_migrated"
# Chat roles whose custom model picks a saved key instead of holding its own.
ENDPOINT_ROLES: tuple[str, ...] = ("primary", "worker")
# Media roles, which run a saved key only on the model they picked it for.
MEDIA_KEY_ROLES: tuple[str, ...] = ("image", "video", "voice", "audio", "sfx", "stt")
# Catalog providers whose media models run on an OpenRouter key.
_OPENROUTER_MEDIA_PROVIDERS = frozenset({"sesame", "elevenlabs"})


# Company settings fields that hold model keys. The dedicated key routes are the
# only way to read (masked) or change them.
MODEL_KEY_SETTINGS_FIELDS = (
    LLM_PROVIDER_KEYS_FIELD,
    LLM_CUSTOM_ENDPOINTS_FIELD,
    "llm_api_keys",
    "llm_api_key",
)


def settings_without_model_keys(settings: dict | None) -> dict:
    """Company settings as any member may read them: no key values."""
    visible = dict(settings or {})
    for field in ("llm_api_keys", "llm_api_key"):
        visible.pop(field, None)
    for field in (LLM_PROVIDER_KEYS_FIELD, LLM_CUSTOM_ENDPOINTS_FIELD):
        entries = visible.get(field)
        if isinstance(entries, dict):
            visible[field] = {
                name: {k: v for k, v in entry.items() if k != "api_key"} if isinstance(entry, dict) else {}
                for name, entry in entries.items()
            }
        elif field in visible:
            visible.pop(field)
    return visible


def with_model_keys_kept(current: dict | None, requested: dict | None) -> dict:
    """``requested`` settings with the stored model keys carried over unchanged."""
    kept = dict(requested or {})
    for field in MODEL_KEY_SETTINGS_FIELDS:
        if field in (current or {}):
            kept[field] = current[field]
        else:
            kept.pop(field, None)
    return kept


def provider_key_providers() -> tuple[str, ...]:
    """Chat providers a team can save a key for (live test + native runtime)."""
    from packages.core.services.model_provider_handlers import (
        CATALOG_PROVIDER_CAPABILITIES,
        PROVIDER_HANDLERS,
    )

    return tuple(
        provider
        for provider in PROVIDER_HANDLERS
        if ("primary", provider) in CATALOG_PROVIDER_CAPABILITIES
    )


def provider_display_name(provider: str) -> str:
    from packages.core.services.model_provider_handlers import handler_for_provider

    handler = handler_for_provider(provider)
    return handler.display_name if handler else provider


def chat_provider_for_model(model_id: str | None) -> str | None:
    """Provider whose saved key serves ``model_id``, or None (custom/bare ids)."""
    from packages.core.services.model_provider_handlers import provider_for_model_id

    provider = provider_for_model_id(model_id)
    return provider if provider in provider_key_providers() else None


def clean_provider_key(value: Any) -> str:
    """A usable native key, or ``""`` (malformed or an OpenRouter gateway key)."""
    from packages.core.ai.llm_client import _sanitize_api_key

    key = _sanitize_api_key(str(value or ""), "stored.provider_api_key") if isinstance(value, str) else ""
    return "" if not key or key.startswith("sk-or-") else key


def key_fits_provider(key: str, provider: str) -> bool:
    """Whether ``key``'s prefix can belong to ``provider``.

    DeepSeek, Qwen and Moonshot issue generic ``sk-`` keys that look like
    OpenAI keys, so for them the provider the user chose is the signal.
    """
    from packages.core.services.model_provider_handlers import (
        GENERIC_SK_PROVIDERS,
        detect_provider_from_key,
    )

    detected = detect_provider_from_key(key)
    if detected == "openrouter":
        return False
    if detected is None:
        return True
    if detected == "openai" and provider in GENERIC_SK_PROVIDERS:
        return True
    return detected == provider


def provider_endpoint(provider: str, base_url: Any) -> str | None:
    """``base_url`` normalized when it is an official endpoint of ``provider``.

    Returns ``""`` for the provider default and ``None`` when
    the URL routes elsewhere, so the key cannot be treated as that provider's.
    """
    from packages.core.services.model_provider_handlers import handler_for_provider

    if base_url is not None and not isinstance(base_url, str):
        return None
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    handler = handler_for_provider(provider)
    if handler is None:
        return None
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443) or parsed.query or parsed.fragment
        ):
            return None
        for endpoint in (handler.base_url, *handler.base_url_aliases):
            official = urlsplit(endpoint)
            if parsed.hostname == official.hostname and parsed.path.rstrip("/") == official.path.rstrip("/"):
                return "" if endpoint == handler.base_url else endpoint.rstrip("/")
    except ValueError:
        return None
    return None


def relay_endpoint(base_url: Any) -> str | None:
    """``base_url`` normalized when it can be a relay: public HTTPS, port 443.

    No credentials, query or fragment, and no private, loopback or link-local
    literal; DNS answers are checked again whenever a call connects.
    """
    from packages.core.services.dashboard_http import DashboardHttpPolicyError, validate_dashboard_http_url

    if not isinstance(base_url, str) or not base_url.strip():
        return None
    url = base_url.strip()
    parsed = urlsplit(url)
    if parsed.query or parsed.fragment or "?" in url or "#" in url:
        return None
    try:
        normalized = validate_dashboard_http_url(url)
    except DashboardHttpPolicyError:
        return None
    return normalized.rstrip("/")


def route_endpoint(provider: str, base_url: Any) -> tuple[str, bool] | None:
    """``(base_url, relay)`` for a saved key: an official endpoint, else a relay."""
    official = provider_endpoint(provider, base_url)
    if official is not None:
        return official, False
    relay = relay_endpoint(base_url)
    return (relay, True) if relay else None


def stored_provider_routes(settings: dict | None) -> dict[str, dict[str, Any]]:
    """Keys saved explicitly per provider: ``{provider: {"api_key", "base_url"}}``.

    A key going through a third-party relay also carries ``"relay": True``.
    """
    raw = (settings or {}).get(LLM_PROVIDER_KEYS_FIELD)
    if not isinstance(raw, dict):
        return {}
    supported = set(provider_key_providers())
    routes: dict[str, dict[str, str]] = {}
    for provider, entry in raw.items():
        if provider not in supported or not isinstance(entry, dict):
            continue
        key = clean_provider_key(entry.get("api_key"))
        endpoint = route_endpoint(provider, entry.get("base_url"))
        if not key or endpoint is None:
            continue
        base_url, relay = endpoint
        # A relay's key is the relay's own; an official endpoint needs the provider's.
        if relay:
            routes[provider] = {"api_key": key, "base_url": base_url, "relay": True}
        elif key_fits_provider(key, provider):
            routes[provider] = {"api_key": key, "base_url": base_url}
    return routes


def media_key_providers() -> tuple[str, ...]:
    """Providers whose keys run catalog media models; OpenRouter for its speech and music."""
    from packages.core.services.model_provider_handlers import CATALOG_PROVIDER_CAPABILITIES

    providers: list[str] = []
    for (role, provider), capability in CATALOG_PROVIDER_CAPABILITIES.items():
        if role not in MEDIA_KEY_ROLES or capability.test_strategy == "managed_only":
            continue
        provider = "openrouter" if provider in _OPENROUTER_MEDIA_PROVIDERS else provider
        if provider not in providers:
            providers.append(provider)
    if "openrouter" not in providers:
        providers.append("openrouter")
    return tuple(providers)


def saved_key_providers() -> tuple[str, ...]:
    """Every provider a key can be saved for: chat providers, then media-only ones."""
    chat = provider_key_providers()
    return chat + tuple(provider for provider in media_key_providers() if provider not in chat)


def media_key_fits_model(provider: str, role: str, model: str) -> bool:
    """Whether ``provider``'s saved key can run media ``model`` in ``role``."""
    from packages.core.services.model_provider_handlers import openrouter_byok_media_model

    prefix = model.split("/", 1)[0].strip().lower() if "/" in model else ""
    if provider == "openrouter":
        return openrouter_byok_media_model(role, model)
    return bool(prefix) and prefix == provider


def stored_key_routes(settings: dict | None) -> dict[str, dict[str, Any]]:
    """Every key saved per provider, chat and media: ``{provider: {"api_key", "base_url"}}``."""
    from packages.core.ai.llm_client import _sanitize_api_key

    routes: dict[str, dict[str, Any]] = dict(stored_provider_routes(settings))
    raw = (settings or {}).get(LLM_PROVIDER_KEYS_FIELD)
    if not isinstance(raw, dict):
        return routes
    for provider in media_key_providers():
        entry = raw.get(provider)
        if provider in routes or not isinstance(entry, dict):
            continue
        value = entry.get("api_key")
        if provider == "openrouter":
            key = _sanitize_api_key(str(value or ""), "stored.provider_api_key") if isinstance(value, str) else ""
            if not key.startswith("sk-or-") or provider_endpoint(provider, entry.get("base_url")) is None:
                continue
            routes[provider] = {"api_key": key, "base_url": ""}
            continue
        key = clean_provider_key(value)
        endpoint = route_endpoint(provider, entry.get("base_url"))
        if not key or endpoint is None:
            continue
        base_url, relay = endpoint
        if relay:
            routes[provider] = {"api_key": key, "base_url": base_url, "relay": True}
        elif key_fits_provider(key, provider):
            routes[provider] = {"api_key": key, "base_url": base_url}
    return routes


def _legacy_role_entries(settings: dict) -> list[tuple[str, str, str, str]]:
    """``(role, raw_key, base_url, bound_model)`` for saved chat-role keys."""
    from packages.core.services.model_resolver import PRIMARY_BYOK_FALLBACK_LLM_ROLES

    role_keys = settings.get("llm_api_keys")
    role_keys = role_keys if isinstance(role_keys, dict) else {}
    role_urls = settings.get("llm_base_urls")
    role_urls = role_urls if isinstance(role_urls, dict) else {}
    bindings = settings.get("llm_api_key_models")
    bindings = bindings if isinstance(bindings, dict) else {}
    models = settings.get("models")
    models = models if isinstance(models, dict) else {}

    entries: list[tuple[str, str, str, str]] = []
    for role, raw in role_keys.items():
        if role not in PRIMARY_BYOK_FALLBACK_LLM_ROLES or not isinstance(raw, str) or not raw.strip():
            continue
        base_url = str(role_urls.get(role) or (settings.get("llm_base_url") if role == "primary" else "") or "")
        bound = str(bindings.get(role) or models.get(role) or "")
        entries.append((role, raw, base_url.strip(), bound.strip()))
    legacy = settings.get("llm_api_key")
    if isinstance(legacy, str) and legacy.strip() and not str(role_keys.get("primary") or "").strip():
        bound = str(bindings.get("primary") or models.get("primary") or "")
        entries.append(("primary", legacy, str(settings.get("llm_base_url") or "").strip(), bound.strip()))
    return entries


def legacy_key_provider(raw_key: str, base_url: str, bound_model: str) -> str | None:
    """Provider a legacy role key provably belongs to, or None (custom route)."""
    from packages.core.services.model_provider_handlers import (
        detect_provider_from_key,
        provider_for_model_id,
        provider_from_base_url,
    )

    key = clean_provider_key(raw_key)
    if not key:
        return None
    supported = set(provider_key_providers())
    endpoint_provider = provider_from_base_url(base_url) if base_url else None
    if base_url and (endpoint_provider not in supported or provider_endpoint(endpoint_provider, base_url) is None):
        return None
    model_provider = provider_for_model_id(bound_model) if bound_model else None
    if bound_model and model_provider is None:
        # A bare custom model id: the key serves that model only.
        return None
    if endpoint_provider and model_provider and endpoint_provider != model_provider:
        return None
    provider = endpoint_provider or model_provider
    if provider is None:
        detected = detect_provider_from_key(key)
        # A bare ``sk-`` key may be OpenAI, DeepSeek, Qwen or Moonshot.
        if detected == "openai" and not key.startswith(("sk-proj-", "sk-svcacct-")):
            return None
        provider = detected
    if provider not in supported or not key_fits_provider(key, provider):
        return None
    return provider


def legacy_provider_roles(settings: dict | None) -> dict[str, dict[str, str]]:
    """``{role: {"provider", "api_key", "base_url"}}`` for legacy role keys that
    are provider keys."""
    result: dict[str, dict[str, str]] = {}
    for role, raw, base_url, bound in _legacy_role_entries(settings or {}):
        provider = legacy_key_provider(raw, base_url, bound)
        if provider:
            result[role] = {
                "provider": provider,
                "api_key": clean_provider_key(raw),
                "base_url": provider_endpoint(provider, base_url) or "",
            }
    return result


def provider_routes_from_settings(settings: dict | None) -> dict[str, dict[str, Any]]:
    """Every chat key in ``settings`` by provider: explicit ones, then legacy."""
    routes = stored_provider_routes(settings)
    legacy = legacy_provider_roles(settings)
    # Primary first: it is the key the team configured for its main model.
    for role in sorted(legacy, key=lambda name: (name != "primary", name)):
        entry = legacy[role]
        routes.setdefault(entry["provider"], {"api_key": entry["api_key"], "base_url": entry["base_url"]})
    return routes


def provider_keys_from_settings(settings: dict | None) -> dict[str, str]:
    """``{provider: api_key}`` for every chat key in ``settings``."""
    return {provider: route["api_key"] for provider, route in provider_routes_from_settings(settings).items()}


def provider_key_sources(settings: dict | None) -> dict[str, str]:
    """``{provider: "provider" | "legacy_role"}`` for the keys listed above."""
    sources = {provider: "provider" for provider in stored_provider_routes(settings)}
    for entry in legacy_provider_roles(settings).values():
        sources.setdefault(entry["provider"], "legacy_role")
    return sources


def settings_have_provider_keys(settings: dict | None) -> bool:
    raw = (settings or {}).get(LLM_PROVIDER_KEYS_FIELD)
    return isinstance(raw, dict) and bool(raw)


def text_byok_configured(settings: dict | None) -> bool:
    """Inspect the payer's declarations, not just the keys that validated."""
    from packages.core.services.model_resolver import PRIMARY_BYOK_FALLBACK_LLM_ROLES as roles

    settings = settings or {}
    picks = settings.get(LLM_ROLE_KEYS_FIELD) or {}
    media_refs = {
        entry.get("key") for role, entry in picks.items()
        if role in MEDIA_KEY_ROLES and isinstance(entry, dict)
    }
    return bool(
        settings.get("llm_api_key")
        or any((settings.get("llm_api_keys") or {}).get(role) for role in roles)
        or roles.intersection(picks)
        or set(provider_key_providers()).intersection(settings.get(LLM_PROVIDER_KEYS_FIELD) or {})
        or any(f"endpoint:{name}" not in media_refs for name in settings.get(LLM_CUSTOM_ENDPOINTS_FIELD) or {})
    )


def bound_text_endpoint(settings: dict, model: str, role: str = "primary") -> dict | None:
    """Find an explicit model binding, including the other tier and SDK aliases."""
    from packages.core.ai.llm_client import _same_model
    from packages.core.services.model_provider_handlers import provider_from_base_url

    bindings = role_key_bindings(settings)
    for tier in dict.fromkeys((role, "primary", "worker")):
        pick = bindings.get(tier)
        if pick and _same_model(pick["model"], model) and pick["key"].startswith("endpoint:"):
            return {**_key_route(settings, pick["key"]), "model": pick["model"]}
    for _, raw, url, bound in sorted(_legacy_role_entries(settings), key=lambda entry: entry[0] != role):
        if url and not provider_from_base_url(url) and _same_model(bound, model):
            key = clean_provider_key(raw)
            if key:
                return {"api_key": key, "base_url": url, "model": bound}
    return None


def _drop_role_credential(settings: dict, role: str) -> None:
    """Remove the key, endpoint, model binding and limits saved on ``role``."""
    for field in ("llm_api_keys", "llm_base_urls", "llm_api_key_models", "llm_model_limits"):
        values = settings.get(field)
        if isinstance(values, dict) and role in values:
            values = dict(values)
            values.pop(role, None)
            if values:
                settings[field] = values
            else:
                settings.pop(field, None)
    if role == "primary":
        settings.pop("llm_api_key", None)
        settings.pop("llm_base_url", None)


def with_provider_key(
    settings: dict | None,
    provider: str,
    api_key: str,
    *,
    base_url: str = "",
    updated_at: str,
) -> dict:
    """A copy of ``settings`` saving ``api_key`` as ``provider``'s key."""
    updated = dict(settings or {})
    keys = updated.get(LLM_PROVIDER_KEYS_FIELD)
    keys = dict(keys) if isinstance(keys, dict) else {}
    entry = {"api_key": api_key, "updated_at": updated_at}
    if base_url:
        entry["base_url"] = base_url
    keys[provider] = entry
    updated[LLM_PROVIDER_KEYS_FIELD] = keys
    return updated


def without_role_credential(settings: dict | None, role: str) -> dict:
    """A copy of ``settings`` without the credential saved on ``role``."""
    updated = dict(settings or {})
    _drop_role_credential(updated, role)
    return updated


def without_provider_key(settings: dict | None, provider: str) -> tuple[dict, bool]:
    """A copy of ``settings`` with every key for ``provider`` removed.

    Removes the key saved for the provider and legacy role keys that resolve
    to it, so the deleted key cannot keep serving calls. Role keys saved with
    a custom endpoint are not ``provider``'s and stay.
    """
    updated = dict(settings or {})
    removed = False
    keys = updated.get(LLM_PROVIDER_KEYS_FIELD)
    if isinstance(keys, dict) and provider in keys:
        keys = dict(keys)
        keys.pop(provider, None)
        if keys:
            updated[LLM_PROVIDER_KEYS_FIELD] = keys
        else:
            updated.pop(LLM_PROVIDER_KEYS_FIELD, None)
        removed = True
    for role, entry in legacy_provider_roles(settings).items():
        if entry["provider"] == provider:
            _drop_role_credential(updated, role)
            removed = True
    # Roles that picked this key go back to Manor's routing.
    updated = _without_role_keys_to(updated, f"provider:{provider}")
    return updated, removed


# ── Custom endpoints and role bindings ──


def entity_key_store_is_authoritative(settings: dict | None) -> bool:
    """This entity owns its key store, including an explicitly emptied store."""
    settings = settings or {}
    return bool(
        settings.get(LLM_KEY_STORE_MIGRATED_FIELD)
        or LLM_CUSTOM_ENDPOINTS_FIELD in settings
        or LLM_ROLE_KEYS_FIELD in settings
    )


def custom_endpoints(settings: dict | None) -> dict[str, dict[str, str]]:
    """Saved custom endpoints: ``{id: {"name", "base_url", "api_key", "updated_at"}}``."""
    raw = (settings or {}).get(LLM_CUSTOM_ENDPOINTS_FIELD)
    if not isinstance(raw, dict):
        return {}
    endpoints: dict[str, dict[str, str]] = {}
    for endpoint_id, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        key = clean_provider_key(entry.get("api_key"))
        base_url = str(entry.get("base_url") or "").strip().rstrip("/")
        if not key or not base_url:
            continue
        endpoints[str(endpoint_id)] = {
            "name": str(entry.get("name") or "").strip() or urlsplit(base_url).hostname or base_url,
            "base_url": base_url,
            "api_key": key,
            "updated_at": str(entry.get("updated_at") or ""),
        }
    return endpoints


def _key_route(settings: dict | None, ref: str) -> dict[str, Any] | None:
    """The saved key ``ref`` names (``provider:<p>`` or ``endpoint:<id>``), or None."""
    kind, _, name = str(ref or "").partition(":")
    if kind == "provider":
        route = stored_key_routes(settings).get(name) or provider_routes_from_settings(settings).get(name)
        return {**route, "provider": name} if route else None
    if kind == "endpoint":
        endpoint = custom_endpoints(settings).get(name)
        return {**endpoint, "endpoint": name} if endpoint else None
    return None


def role_key_bindings(settings: dict | None) -> dict[str, dict[str, str]]:
    """``{role: {"key", "model"}}`` for roles that picked a saved key that still exists."""
    raw = (settings or {}).get(LLM_ROLE_KEYS_FIELD)
    if not isinstance(raw, dict):
        return {}
    bindings: dict[str, dict[str, str]] = {}
    for role, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        ref = str(entry.get("key") or "")
        model = str(entry.get("model") or "").strip()
        if model and _key_route(settings, ref) is not None:
            bindings[str(role)] = {"key": ref, "model": model}
    return bindings


def role_key_route(settings: dict | None, role: str, model: str | None) -> dict[str, Any] | None:
    """The saved key serving ``role`` when it runs ``model``, else None.

    A chat role without its own pick runs its AI Models tier's key for that
    tier's model (Worker's for a Worker-tier role), else Primary's for
    Primary's model, as it inherits those role keys.
    """
    from packages.core.services.model_resolver import (
        PRIMARY_BYOK_FALLBACK_LLM_ROLES,
        text_role_model_tier,
    )

    model = str(model or "").strip()
    if not model:
        return None
    bindings = role_key_bindings(settings)
    binding = bindings.get(role)
    if binding is None and role in PRIMARY_BYOK_FALLBACK_LLM_ROLES:
        inherited = (text_role_model_tier(role), "primary")
        binding = next(
            (
                bindings[tier]
                for tier in dict.fromkeys(t for t in inherited if t)
                if tier in bindings and bindings[tier]["model"] == model
            ),
            None,
        )
    if binding is None or binding["model"] != model:
        return None
    return _key_route(settings, binding["key"])


def new_endpoint_id(settings: dict | None) -> str:
    existing = set(custom_endpoints(settings))
    while True:
        endpoint_id = f"ep_{secrets.token_hex(4)}"
        if endpoint_id not in existing:
            return endpoint_id


def with_custom_endpoint(
    settings: dict | None,
    endpoint_id: str,
    *,
    name: str,
    base_url: str,
    api_key: str,
    updated_at: str,
) -> dict:
    """A copy of ``settings`` saving one custom endpoint."""
    updated = dict(settings or {})
    raw = updated.get(LLM_CUSTOM_ENDPOINTS_FIELD)
    endpoints = dict(raw) if isinstance(raw, dict) else {}
    endpoints[endpoint_id] = {
        "name": name,
        "base_url": base_url.rstrip("/"),
        "api_key": api_key,
        "updated_at": updated_at,
    }
    updated[LLM_CUSTOM_ENDPOINTS_FIELD] = endpoints
    updated[LLM_KEY_STORE_MIGRATED_FIELD] = True
    return updated


def with_role_key(settings: dict | None, role: str, ref: str | None, model: str = "") -> dict:
    """A copy of ``settings`` with ``role`` running ``model`` on saved key ``ref``, or unbound (None)."""
    updated = dict(settings or {})
    raw = updated.get(LLM_ROLE_KEYS_FIELD)
    bindings = dict(raw) if isinstance(raw, dict) else {}
    if ref:
        bindings[role] = {"key": ref, "model": model}
    else:
        bindings.pop(role, None)
    if bindings:
        updated[LLM_ROLE_KEYS_FIELD] = bindings
    else:
        updated.pop(LLM_ROLE_KEYS_FIELD, None)
    return updated


def _without_role_keys_to(settings: dict, ref: str) -> dict:
    raw = settings.get(LLM_ROLE_KEYS_FIELD)
    if isinstance(raw, dict):
        for role, entry in list(raw.items()):
            if isinstance(entry, dict) and entry.get("key") == ref:
                settings = with_role_key(settings, role, None)
    return settings


def without_custom_endpoint(settings: dict | None, endpoint_id: str) -> tuple[dict, bool]:
    """A copy of ``settings`` without the endpoint and the role bindings using it."""
    updated = dict(settings or {})
    raw = updated.get(LLM_CUSTOM_ENDPOINTS_FIELD)
    if not isinstance(raw, dict) or endpoint_id not in raw:
        return updated, False
    endpoints = dict(raw)
    endpoints.pop(endpoint_id, None)
    updated[LLM_KEY_STORE_MIGRATED_FIELD] = True
    if endpoints:
        updated[LLM_CUSTOM_ENDPOINTS_FIELD] = endpoints
    else:
        updated.pop(LLM_CUSTOM_ENDPOINTS_FIELD, None)
    return _without_role_keys_to(updated, f"endpoint:{endpoint_id}"), True


# ── One-time move of role keys ──


def catalog_chat_model(model_id: str | None) -> str:
    """``model_id`` as its catalog chat id: ``gpt-6.1-sol`` → ``openai/gpt-6.1-sol``.

    A model retired from the picker still counts: retiring keeps its price so
    saved preferences keep running, and a key saved for it must move the same
    way. Picker models win over retired ones for a bare id.

    Returns ``""`` when no single catalog chat model matches a bare id.
    """
    from packages.core.constants.models import CATALOG
    from packages.core.services.model_pricing import OFFICIAL_TOKEN_PRICES

    model = str(model_id or "").strip()
    if not model:
        return ""
    offered = {str(item.get("id") or "") for role in ENDPOINT_ROLES for item in CATALOG.get(role, [])}
    # ``alibaba/*`` rows only mirror ``qwen/*`` prices for Vercel's wire ids.
    retired = {
        model_key
        for model_key in OFFICIAL_TOKEN_PRICES
        if "/" in model_key and not model_key.startswith("alibaba/")
    } - offered
    for ids in (offered, retired):
        if model in ids:
            return model
        if "/" in model:
            continue
        matches = {catalog_id for catalog_id in ids if catalog_id.split("/", 1)[-1].lower() == model.lower()}
        if len(matches) == 1:
            return matches.pop()
        if matches:
            return ""
    return ""


def _role_label(role: str) -> str:
    return {
        "primary": "Primary",
        "worker": "Worker",
        "audio": "Music",
        "sfx": "Sound effects",
        "stt": "Speech-to-text",
        "voice": "Voice",
    }.get(role, role.replace("_", " ").title())


def _migrate_media_role_keys(updated: dict, *, updated_at: str) -> tuple[dict, bool]:
    """Media-role keys become the provider's saved key, picked by the role.

    A catalog model's key becomes its provider's key (an OpenRouter key for
    OpenRouter's speech and music models), unless the provider already has
    another one; then it stays on the role and keeps working. A custom model on
    its own base URL becomes a custom endpoint.
    """
    from packages.core.ai.llm_client import _sanitize_api_key

    changed = False
    role_keys = updated.get("llm_api_keys") if isinstance(updated.get("llm_api_keys"), dict) else {}
    for role in MEDIA_KEY_ROLES:
        raw = role_keys.get(role)
        model = str((updated.get("llm_api_key_models") or {}).get(role) or "").strip()
        if not isinstance(raw, str) or not raw.strip() or not model:
            continue
        key = _sanitize_api_key(raw, f"stored.{role}.api_key")
        if not key:
            continue
        base_url = str((updated.get("llm_base_urls") or {}).get(role) or "").strip().rstrip("/")
        provider = "openrouter" if key.startswith("sk-or-") else (model.split("/", 1)[0].lower() if "/" in model else "")
        ref: str | None = None
        if provider in media_key_providers() and media_key_fits_model(provider, role, model):
            route = (
                (provider_endpoint(provider, base_url), False)
                if provider == "openrouter"
                else route_endpoint(provider, base_url)
            )
            if route is not None and route[0] is not None:
                existing = stored_key_routes(updated).get(provider)
                if existing is None:
                    updated = with_provider_key(updated, provider, key, base_url=route[0], updated_at=updated_at)
                    ref = f"provider:{provider}"
                elif existing["api_key"] == key and existing["base_url"] == route[0]:
                    ref = f"provider:{provider}"
                else:
                    continue
        if ref is None:
            if not base_url or key.startswith("sk-or-"):
                continue
            endpoint_id = new_endpoint_id(updated)
            host = urlsplit(base_url).hostname or base_url
            updated = with_custom_endpoint(
                updated,
                endpoint_id,
                name=f"{host} ({_role_label(role)})",
                base_url=base_url,
                api_key=key,
                updated_at=updated_at,
            )
            ref = f"endpoint:{endpoint_id}"
        updated = without_role_credential(updated, role)
        updated = with_role_key(updated, role, ref, model)
        changed = True
    return updated, changed


def migrate_role_credentials(settings: dict | None, *, updated_at: str) -> tuple[dict, bool]:
    """A copy of ``settings`` with every role key moved where keys now live.

    Chat roles:

    - A key that is a provider's (official endpoint or a relay of a provider
      whose model the role runs) becomes that provider's key, unless the
      provider already has another one; a bare model id is renamed to its
      catalog id (``gpt-6.1-sol`` → ``openai/gpt-6.1-sol``).
    - Any other key becomes a custom endpoint the role is bound to, named after
      the endpoint host and the role.

    Media roles: see ``_migrate_media_role_keys``.

    The role keeps the model and limits it had. A key that cannot move
    (a provider already holding another key, or no endpoint to call) stays on
    the role and keeps working as before.
    """
    from packages.core.services.model_resolver import resolve_llm_provider_base_url

    updated, changed = _migrate_media_role_keys(dict(settings or {}), updated_at=updated_at)
    for role, raw, base_url, bound in _legacy_role_entries(dict(updated)):
        if role not in ENDPOINT_ROLES:
            continue
        key = clean_provider_key(raw)
        if not key:
            continue
        models = dict(updated.get("models") or {})
        model = bound or str(models.get(role) or "").strip()
        explicit = stored_provider_routes(updated)
        provider = legacy_key_provider(raw, base_url, bound)
        # Read today as the provider's key, unless the provider has another.
        provider_key = provider is not None
        catalog_model = model
        route: tuple[str, bool] | None = None
        if provider:
            route = (provider_endpoint(provider, base_url) or "", False)
        else:
            catalog_model = catalog_chat_model(model)
            provider = chat_provider_for_model(catalog_model)
            if provider:
                route = route_endpoint(provider, base_url)
                if route and not route[1] and not key_fits_provider(key, provider):
                    route = None
        limits = (updated.get("llm_model_limits") or {}).get(role)
        target: tuple[str, ...] | None = None
        if provider and route:
            existing = explicit.get(provider)
            if existing is None:
                target = ("provider", provider, route[0])
            elif existing["api_key"] == key and existing["base_url"] == route[0]:
                target = ("same", provider)
        if target is None:
            # The role calls this key with its own endpoint, exactly as before.
            endpoint_url = base_url or resolve_llm_provider_base_url(model, key, None)
            if not endpoint_url or not model:
                continue
            target = ("endpoint", new_endpoint_id(updated), endpoint_url)
            catalog_model = model
        updated = without_role_credential(updated, role)
        if target[0] == "provider":
            updated = with_provider_key(updated, target[1], key, base_url=target[2], updated_at=updated_at)
        elif target[0] == "endpoint":
            endpoint_id, endpoint_url = target[1], target[2]
            host = urlsplit(endpoint_url).hostname or endpoint_url
            updated = with_custom_endpoint(
                updated,
                endpoint_id,
                name=f"{host} ({_role_label(role)})",
                base_url=endpoint_url,
                api_key=key,
                updated_at=updated_at,
            )
            # A provider key the provider's own saved key already overrides
            # served nothing; it is kept, but the role keeps using that key.
            if not provider_key:
                updated = with_role_key(updated, role, f"endpoint:{endpoint_id}", catalog_model)
        if catalog_model and catalog_model != model:
            models = dict(updated.get("models") or {})
            if str(models.get(role) or "").strip() in ("", model):
                models[role] = catalog_model
                updated["models"] = models
        if isinstance(limits, dict):
            role_limits = dict(updated.get("llm_model_limits") or {})
            role_limits[role] = {**limits, "model": catalog_model or limits.get("model")}
            updated["llm_model_limits"] = role_limits
        changed = True
    if changed:
        updated[LLM_KEY_STORE_MIGRATED_FIELD] = True
        return updated, True
    return dict(settings or {}), False


__all__ = [
    "entity_key_store_is_authoritative",
    "ENDPOINT_ROLES",
    "LLM_CUSTOM_ENDPOINTS_FIELD",
    "LLM_PROVIDER_KEYS_FIELD",
    "LLM_ROLE_KEYS_FIELD",
    "MEDIA_KEY_ROLES",
    "catalog_chat_model",
    "custom_endpoints",
    "media_key_fits_model",
    "media_key_providers",
    "migrate_role_credentials",
    "new_endpoint_id",
    "role_key_bindings",
    "role_key_route",
    "saved_key_providers",
    "stored_key_routes",
    "with_custom_endpoint",
    "with_role_key",
    "without_custom_endpoint",
    "chat_provider_for_model",
    "clean_provider_key",
    "key_fits_provider",
    "legacy_key_provider",
    "legacy_provider_roles",
    "provider_display_name",
    "provider_endpoint",
    "provider_key_providers",
    "provider_key_sources",
    "provider_keys_from_settings",
    "provider_routes_from_settings",
    "settings_have_provider_keys",
    "stored_provider_routes",
    "with_provider_key",
    "without_provider_key",
    "without_role_credential",
]
