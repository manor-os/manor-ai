from __future__ import annotations

import pytest

from packages.core.services.model_resolver import (
    _resolve_entity_scoped_model,
    resolve_llm_metadata_from_settings,
)


@pytest.mark.parametrize("role", ["worker", "docgen", "knowledge_gen", "agentic_loop"])
def test_local_live_llm_roles_inherit_account_primary_gpt55_byok(role: str) -> None:
    """Local live/E2E routes must use the Account-selected Primary BYOK model.

    This protects the Office/File Engine loop from silently falling back to
    env/default models when the Account page already has GPT-5.5 BYOK set.
    """

    settings = {
        "models": {"primary": "openai/gpt-5.5"},
        "llm_api_keys": {"primary": "sk-test-account-primary-1234567890"},
        "llm_api_key_models": {"primary": "openai/gpt-5.5"},
    }

    selected_model = _resolve_entity_scoped_model(
        role,
        entity_settings=settings,
        owner_prefs=None,
        platform_settings={},
    )
    metadata = resolve_llm_metadata_from_settings(
        settings,
        role=role,
        source="entity",
        selected_model=selected_model,
    )

    assert selected_model == "openai/gpt-5.5"
    assert metadata["llm_api_key"] == "sk-test-account-primary-1234567890"


OPENAI_KEY = "sk-test-account-primary-1234567890"
ANTHROPIC_KEY = "sk-ant-" + "a" * 32
DEEPSEEK_KEY = "sk-" + "d" * 32


def test_legacy_primary_key_serves_every_model_of_its_provider() -> None:
    """A key saved in the old per-role layout is the team's OpenAI key."""
    settings = {
        "models": {"primary": "openai/gpt-5.5"},
        "llm_api_keys": {"primary": OPENAI_KEY},
        "llm_api_key_models": {"primary": "openai/gpt-5.5"},
    }

    other_openai = resolve_llm_metadata_from_settings(
        settings, role="worker", source="entity", selected_model="openai/gpt-5.6-terra",
    )
    assert other_openai["llm_api_key"] == OPENAI_KEY
    # Another provider's model gets no key; the routes still travel along.
    other_provider = resolve_llm_metadata_from_settings(
        settings, role="worker", source="entity", selected_model="deepseek/deepseek-v4-flash",
    )
    assert other_provider == {
        "llm_provider_keys": {"openai": {"api_key": OPENAI_KEY, "base_url": ""}},
    }


def test_key_is_chosen_by_the_provider_of_the_selected_model() -> None:
    settings = {
        "models": {"primary": "anthropic/claude-sonnet-5.5"},
        "llm_provider_keys": {
            "anthropic": {"api_key": ANTHROPIC_KEY},
            "deepseek": {"api_key": DEEPSEEK_KEY},
            "openai": {"api_key": "sk-or-v1-" + "x" * 32},  # gateway keys are refused
        },
    }

    primary = resolve_llm_metadata_from_settings(
        settings, role="primary", source="entity", selected_model="anthropic/claude-sonnet-5.5",
    )
    worker = resolve_llm_metadata_from_settings(
        settings, role="worker", source="entity", selected_model="deepseek/deepseek-v4-flash",
    )
    unkeyed = resolve_llm_metadata_from_settings(
        settings, role="worker", source="entity", selected_model="openai/gpt-6-luna",
    )

    routes = {
        "anthropic": {"api_key": ANTHROPIC_KEY, "base_url": ""},
        "deepseek": {"api_key": DEEPSEEK_KEY, "base_url": ""},
    }
    assert primary == {"llm_api_key": ANTHROPIC_KEY, "llm_provider_keys": routes}
    assert worker == {"llm_api_key": DEEPSEEK_KEY, "llm_provider_keys": routes}
    assert unkeyed == {"llm_provider_keys": routes}


def test_explicit_provider_key_replaces_a_legacy_role_key_for_that_provider() -> None:
    settings = {
        "models": {"primary": "openai/gpt-5.5"},
        "llm_api_keys": {"primary": "sk-proj-" + "o" * 32},
        "llm_api_key_models": {"primary": "openai/gpt-5.5"},
        "llm_provider_keys": {"openai": {"api_key": "sk-proj-" + "n" * 32}},
    }

    metadata = resolve_llm_metadata_from_settings(
        settings, role="primary", source="entity", selected_model="openai/gpt-5.5",
    )

    assert metadata["llm_api_key"] == "sk-proj-" + "n" * 32


@pytest.mark.parametrize("endpoint", [
    "https://relay.example.com/v1",
    "https://notopenai.com/v1",
    "http://api.openai.com/v1",
])
def test_custom_endpoint_role_key_stays_bound_to_its_model(endpoint: str) -> None:
    """A key saved with a self-hosted endpoint is not a provider key."""
    settings = {
        "models": {"primary": "openai/gpt-5.5"},
        "llm_api_keys": {"primary": "sk-relay-" + "r" * 32},
        "llm_api_key_models": {"primary": "openai/gpt-5.5"},
        "llm_base_urls": {"primary": endpoint},
        "llm_provider_keys": {"anthropic": {"api_key": ANTHROPIC_KEY}},
    }

    bound = resolve_llm_metadata_from_settings(
        settings, role="primary", source="entity", selected_model="openai/gpt-5.5",
    )
    other = resolve_llm_metadata_from_settings(
        settings, role="primary", source="entity", selected_model="openai/gpt-5.6-terra",
    )

    assert bound["llm_api_key"] == "sk-relay-" + "r" * 32
    assert bound["llm_base_url"] == endpoint
    assert bound["_byok_model"] == "openai/gpt-5.5"
    assert "llm_api_key" not in other


def test_provider_keys_use_official_endpoints_or_public_https_relays() -> None:
    from packages.core.services.byok_provider_keys import provider_endpoint, stored_provider_routes

    def routes(endpoint, key=OPENAI_KEY, provider="openai"):
        return stored_provider_routes({"llm_provider_keys": {provider: {"api_key": key, "base_url": endpoint}}})

    for endpoint in (
        "http://api.openai.com/v1", "https://user:pass@api.openai.com/v1",
        "https://api.openai.com:8443/v1", "https://api.openai.com/v1?relay=1",
        "https://api.openai.com/v1#relay", "https://api.openai.com:bad/v1",
        "https://localhost/v1", "https://10.0.0.5/v1", "https://169.254.169.254/latest",
    ):
        assert provider_endpoint("openai", endpoint) is None, endpoint
        assert routes(endpoint) == {}, endpoint
    assert provider_endpoint("openai", "https://api.openai.com/v1/") == ""
    assert provider_endpoint("moonshotai", "https://api.moonshot.cn/v1") == "https://api.moonshot.cn/v1"
    assert routes("") == {"openai": {"api_key": OPENAI_KEY, "base_url": ""}}
    # Any other public HTTPS URL is a third-party relay of the provider's API.
    assert routes("https://relay.example.com/v1/") == {
        "openai": {"api_key": OPENAI_KEY, "base_url": "https://relay.example.com/v1", "relay": True},
    }
    # A relay issues its own keys: a generic sk- key may serve Anthropic through
    # one, never the official Anthropic endpoint, and never an OpenRouter key.
    relay_key = "sk-" + "r" * 40
    assert routes("https://relay.example.com", relay_key, "anthropic")["anthropic"]["relay"] is True
    assert routes("", relay_key, "anthropic") == {}
    assert routes("https://relay.example.com", "sk-or-v1-" + "x" * 40, "anthropic") == {}


def test_a_relay_key_marks_the_metadata_of_its_providers_models() -> None:
    relay_key = "sk-" + "r" * 40
    settings = {"llm_provider_keys": {
        "anthropic": {"api_key": relay_key, "base_url": "https://relay.example.com"},
        "openai": {"api_key": OPENAI_KEY},
    }}
    claude = resolve_llm_metadata_from_settings(settings, selected_model="anthropic/claude-fable-5.2")
    assert (claude["llm_api_key"], claude["llm_base_url"], claude["_byok_relay"]) == (
        relay_key, "https://relay.example.com", "anthropic",
    )
    gpt = resolve_llm_metadata_from_settings(settings, selected_model="openai/gpt-6.1-sol")
    assert gpt["llm_api_key"] == OPENAI_KEY and "_byok_relay" not in gpt


def test_declared_model_limits_follow_the_credential_and_its_bound_model() -> None:
    limits = {"model": "acme/unknown-chat", "context_window_tokens": 1_000_000, "max_output_tokens": 100_000}
    settings = {
        "models": {"primary": "acme/unknown-chat"},
        "llm_api_keys": {"primary": "sk-test-account-primary-1234567890"},
        "llm_api_key_models": {"primary": "acme/unknown-chat"},
        "llm_model_limits": {"primary": limits},
    }

    # A role inheriting the Primary credential inherits its declared limits.
    worker = resolve_llm_metadata_from_settings(
        settings, role="worker", source="entity", selected_model="acme/unknown-chat",
    )
    # A model without a known provider keeps the role's saved credential.
    # It was saved with this model, so the runtime takes it as that model's own key.
    assert worker == {
        "llm_api_key": "sk-test-account-primary-1234567890",
        "llm_model_limits": limits,
        "_byok_tested_model": "acme/unknown-chat",
        "_byok_model": "acme/unknown-chat",
    }

    # Limits saved for a model the credential is no longer bound to are stale.
    rebound = {**settings, "models": {"primary": "acme/next-chat"}, "llm_api_key_models": {"primary": "acme/next-chat"}}
    metadata = resolve_llm_metadata_from_settings(
        rebound, role="primary", source="entity", selected_model="acme/next-chat",
    )
    assert metadata == {
        "llm_api_key": "sk-test-account-primary-1234567890",
        "_byok_tested_model": "acme/next-chat",
        "_byok_model": "acme/next-chat",
    }


# ── Internal text roles follow the AI Models tier ──────────────────────────
# Observed 2026-11-23: an account with Primary = Worker = a custom OpenAI
# relay model and an OpenAI provider key ran nested Skills on the platform
# default (gpt-5.6-luna) because the ``skill`` role ignored AI Models.

CUSTOM_PRIMARY = "openai/acme-relay-primary"  # not in the catalog
CUSTOM_WORKER = "anthropic/acme-relay-worker"


def _tier_model(role: str, settings: dict, *, platform_settings: dict | None = None) -> str:
    return _resolve_entity_scoped_model(
        role, entity_settings=settings, owner_prefs=None, platform_settings=platform_settings or {},
    )


def test_every_fallback_text_role_declares_its_ai_models_tier() -> None:
    from packages.core.services.model_resolver import (
        PRIMARY_BYOK_FALLBACK_LLM_ROLES,
        TEXT_ROLE_MODEL_TIERS,
    )

    assert set(TEXT_ROLE_MODEL_TIERS) == PRIMARY_BYOK_FALLBACK_LLM_ROLES - {"primary", "worker"}
    assert set(TEXT_ROLE_MODEL_TIERS.values()) == {"primary", "worker"}


def test_text_roles_run_the_ai_models_tier_on_provider_keys() -> None:
    settings = {
        "models": {"primary": CUSTOM_PRIMARY, "worker": CUSTOM_WORKER},
        "llm_provider_keys": {
            "openai": {"api_key": OPENAI_KEY},
            "anthropic": {"api_key": ANTHROPIC_KEY},
        },
    }

    for role, model, key in (
        ("skill", CUSTOM_PRIMARY, OPENAI_KEY),
        ("workflow_runner", CUSTOM_PRIMARY, OPENAI_KEY),
        ("memory", CUSTOM_WORKER, ANTHROPIC_KEY),
        ("conversation_summary", CUSTOM_WORKER, ANTHROPIC_KEY),
    ):
        selected = _tier_model(role, settings)
        assert selected == model, role
        metadata = resolve_llm_metadata_from_settings(
            settings, role=role, source="entity", selected_model=selected,
        )
        assert metadata["llm_api_key"] == key, role


def test_tier_model_beats_the_platform_default_but_not_the_roles_own_pick() -> None:
    settings = {
        "models": {"primary": CUSTOM_PRIMARY, "skill": "openai/gpt-5.5"},
        "llm_provider_keys": {"openai": {"api_key": OPENAI_KEY}},
    }
    platform = {"default_overrides": {"subagent": "openai/gpt-5.6-terra"}}

    assert _tier_model("skill", settings, platform_settings=platform) == "openai/gpt-5.5"
    assert _tier_model("subagent", settings, platform_settings=platform) == CUSTOM_PRIMARY
    # A model the platform disabled for the role is not used for it.
    disabled = {**platform, "disabled_models": {"subagent": [CUSTOM_PRIMARY]}}
    assert _tier_model("subagent", settings, platform_settings=disabled) == "openai/gpt-5.6-terra"


def test_unconfigured_tier_keeps_the_platform_default_and_byok_fallback() -> None:
    from packages.core.constants.models import DEFAULTS

    openai_only = {"llm_provider_keys": {"openai": {"api_key": OPENAI_KEY}}}
    assert _tier_model("memory", openai_only) == DEFAULTS["primary"]

    # Anthropic-only BYOK with a Primary pick: Worker-tier roles have no
    # Worker pick, and the platform default is not served by the saved key,
    # so they run Primary on that key instead of the platform route.
    anthropic_only = {
        "models": {"primary": "anthropic/claude-sonnet-5.5"},
        "llm_provider_keys": {"anthropic": {"api_key": ANTHROPIC_KEY}},
    }
    for role in ("skill", "memory"):
        selected = _tier_model(role, anthropic_only)
        assert selected == "anthropic/claude-sonnet-5.5", role
        metadata = resolve_llm_metadata_from_settings(
            anthropic_only, role=role, source="entity", selected_model=selected,
        )
        assert metadata["llm_api_key"] == ANTHROPIC_KEY, role


def test_worker_tier_roles_use_the_worker_custom_endpoint_key() -> None:
    settings = {
        "models": {"primary": CUSTOM_PRIMARY, "worker": "acme/relay-chat"},
        "llm_provider_keys": {"openai": {"api_key": OPENAI_KEY}},
        "llm_custom_endpoints": {
            "ep_1": {"name": "relay", "base_url": "https://relay.example/v1", "api_key": DEEPSEEK_KEY},
        },
        "llm_role_keys": {"worker": {"key": "endpoint:ep_1", "model": "acme/relay-chat"}},
    }

    selected = _tier_model("chat_extractor", settings)
    metadata = resolve_llm_metadata_from_settings(
        settings, role="chat_extractor", source="entity", selected_model=selected,
    )

    assert selected == "acme/relay-chat"
    assert metadata["llm_api_key"] == DEEPSEEK_KEY
    assert metadata["llm_base_url"] == "https://relay.example/v1"


def test_worker_tier_roles_use_the_legacy_worker_key_for_the_worker_model() -> None:
    worker_key = "sk-" + "w" * 32
    settings = {
        "models": {"primary": "openai/gpt-5.5", "worker": "deepseek/deepseek-v4-flash"},
        "llm_api_keys": {"primary": OPENAI_KEY, "worker": worker_key},
        "llm_api_key_models": {"primary": "openai/gpt-5.5", "worker": "deepseek/deepseek-v4-flash"},
    }

    selected = _tier_model("memory", settings)
    metadata = resolve_llm_metadata_from_settings(
        settings, role="memory", source="entity", selected_model=selected,
    )

    assert selected == "deepseek/deepseek-v4-flash"
    assert metadata["llm_api_key"] == worker_key


def test_user_scoped_resolution_follows_the_tier() -> None:
    from packages.core.constants.models import resolve_model_for_role

    prefs = {"models": {"primary": "openai/gpt-5.5", "worker": "deepseek/deepseek-v4-flash"}}

    assert resolve_model_for_role("skill", prefs) == "openai/gpt-5.5"
    assert resolve_model_for_role("memory", prefs) == "deepseek/deepseek-v4-flash"
    # Media roles have no tier.
    assert resolve_model_for_role("image", prefs) != "openai/gpt-5.5"
