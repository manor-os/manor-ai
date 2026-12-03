"""Shared routing hooks; hosted credential storage stays in the Cloud module."""

from contextvars import ContextVar


MODEL_RELAY_BINDING_KEY = "platform_model_relay"
active_model_relay: ContextVar = ContextVar("active_model_relay", default=None)


async def resolve_model_relay(role: str, model: str):
    return None


def model_relay_binding(route, *, entity_id: str, model: str) -> dict:
    raise ValueError("Hosted model credentials are unavailable in this deployment.")


async def resolve_bound_video_relay(binding, *, entity_id: str, model: str):
    raise ValueError("Hosted model credentials are unavailable in this deployment.")


async def relay_http_options(base_url: str) -> dict:
    """Pin each relay connection to public DNS answers; never forward redirects."""
    from packages.core.services.dashboard_http import create_public_https_transport, resolve_public_https_target

    target = await resolve_public_https_target(base_url)
    return {"transport": create_public_https_transport(target), "trust_env": False, "follow_redirects": False}


async def active_relay_http_options() -> dict:
    route = active_model_relay.get()
    return await relay_http_options(route.base_url) if route else {}
