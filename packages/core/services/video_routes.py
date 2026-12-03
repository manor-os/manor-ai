"""Which route a managed (platform-key) video call takes.

A platform admin pins a route per catalog video model, or one for every video
model (``"*"``), in Admin -> Models. The pin lives in the ``model_catalog``
platform setting (``video_routes``); no pin keeps the built-in order (the
Vercel AI Gateway first, then the provider's own API). The Account's own key
(BYOK) is never routed by a pin.

Every route bills the model's one price, so a pin changes what Manor pays,
never what the Account is charged.
"""
from __future__ import annotations

from typing import Any

# vercel: the Vercel AI Gateway on Manor's gateway key.
# native: the provider's own API on Manor's key for that provider.
# openrouter: OpenRouter on Manor's OpenRouter key.
VIDEO_ROUTES = ("vercel", "native", "openrouter")
ALL_VIDEO_MODELS = "*"

# Providers whose own API Manor calls with a platform key. Grok's and Atlas's
# own APIs run only on the Account's key; Google's video API only on the
# Account's key for a model outside the catalog.
_NATIVE_PLATFORM_PROVIDERS = frozenset({"bytedance", "kwaivgi"})
# The OpenRouter video adapter serves these providers' catalog models.
_OPENROUTER_PROVIDERS = frozenset({"bytedance", "kwaivgi"})


def _provider(model: str) -> str:
    return model.split("/", 1)[0].strip().lower() if "/" in model else ""


def video_route_support(model: str | None) -> dict[str, str]:
    """Each route's reason it cannot serve ``model``; "" when it can.

    This is what the code can send, before keys and prices: the admin page
    shows those separately, and a pin is refused only on this.
    """
    from packages.core.services.model_provider_handlers import vercel_catalog_model_type

    model_id = str(model or "").strip()
    provider = _provider(model_id)
    # Seedance 2.5 runs only on Volcengine: the gateway and OpenRouter
    # adapters refuse it (select_video_generation_adapter).
    seedance_25 = model_id == "bytedance/seedance-2.5"
    support = {
        "vercel": "" if vercel_catalog_model_type("video", model_id) and not seedance_25
        else "The Vercel AI Gateway route does not serve this model.",
        "native": "" if provider in _NATIVE_PLATFORM_PROVIDERS
        else "This provider's own API runs only on the Account's own key.",
        "openrouter": "" if provider in _OPENROUTER_PROVIDERS and not seedance_25
        else "The OpenRouter route does not serve this model.",
    }
    return support


def supported_video_routes(model: str | None) -> tuple[str, ...]:
    support = video_route_support(model)
    return tuple(route for route in VIDEO_ROUTES if not support[route])


def normalize_video_routes(value: Any) -> dict[str, str]:
    """Stored pins with unknown routes dropped; keys are model IDs or ``"*"``."""
    routes: dict[str, str] = {}
    if not isinstance(value, dict):
        return routes
    for model_id, route in value.items():
        key = str(model_id or "").strip()
        name = str(route or "").strip().lower()
        if key and name in VIDEO_ROUTES:
            routes[key] = name
    return routes


def video_route_pin(settings: dict[str, Any] | None, model: str | None) -> tuple[str, bool]:
    """``(route, own)``: the route pinned for ``model`` ("" for the built-in
    order), and whether the pin is the model's own rather than ``"*"``.

    A model's own pin wins over ``"*"``. A pin the model cannot use (``"*"``
    set to native while the model is Grok, say) is no pin for that model.
    """
    model_id = str(model or "").strip()
    if not model_id:
        return "", False
    routes = (settings or {}).get("video_routes") or {}
    supported = supported_video_routes(model_id)
    own = routes.get(model_id) or ""
    if own:
        return (own, True) if own in supported else ("", False)
    route = routes.get(ALL_VIDEO_MODELS) or ""
    return (route, False) if route in supported else ("", False)


def pinned_video_route(settings: dict[str, Any] | None, model: str | None) -> str:
    """The admin-pinned route for ``model``, or "" for the built-in order."""
    return video_route_pin(settings, model)[0]


async def admin_video_route(model: str | None) -> tuple[str, bool]:
    """``video_route_pin`` for a managed call to ``model`` (cached settings).

    A model's own pin is strict: a call fails when its route has no key. The
    ``"*"`` pin only moves models its route can run, so the caller drops it
    when the route has no key for this model.
    """
    from packages.core.services.model_settings import get_model_settings_cached

    return video_route_pin(await get_model_settings_cached(), model)
