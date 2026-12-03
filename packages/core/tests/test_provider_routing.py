"""Unit tests for multi-provider BYOK routing.

Tests: detect_provider_from_key, detect_provider_from_model,
resolve_provider_base_url, normalize_model_for_provider.
"""

import pytest

from packages.core.ai.llm_client import (
    _validate_llm_key_model_compatibility,
    _resolve_vision_model_if_needed,
    _route_metadata_for_resolved_model,
    detect_provider_from_key,
    detect_provider_from_model,
    normalize_model_for_provider,
    resolve_llm_routing_for_model,
    resolve_provider_base_url,
)
from packages.core.services.model_provider_handlers import (
    provider_for_model_id,
    provider_from_base_url,
)
from packages.core.services.platform_model_provider_keys import OfficialProviderCredential
from packages.core.services.voice.whisper import WhisperError, transcribe_blob


# ── detect_provider_from_key ──────────────────────────────────────────


class TestDetectProviderFromKey:
    def test_openrouter(self):
        assert detect_provider_from_key("sk-or-v1-abc123") == "openrouter"

    def test_openai(self):
        assert detect_provider_from_key("sk-abc123") == "openai"

    def test_openai_project_key(self):
        assert detect_provider_from_key("sk-proj-abc123") == "openai"

    def test_groq(self):
        assert detect_provider_from_key("gsk_abc123") == "groq"

    def test_google(self):
        assert detect_provider_from_key("AIzaSyABC123") == "google"

    def test_anthropic(self):
        assert detect_provider_from_key("sk-ant-abc123") == "anthropic"

    def test_empty(self):
        assert detect_provider_from_key("") is None

    def test_unknown(self):
        assert detect_provider_from_key("random-key-format") is None


# ── detect_provider_from_model ────────────────────────────────────────


class TestDetectProviderFromModel:
    def test_openai_model(self):
        assert detect_provider_from_model("openai/gpt-4.1") == "openai"

    def test_google_model(self):
        assert detect_provider_from_model("google/gemini-2.5-pro") == "google"

    def test_groq_model(self):
        assert detect_provider_from_model("groq/whisper-large-v3") == "groq"

    def test_mistral_model(self):
        assert detect_provider_from_model("mistral/mistral-large") == "mistral"

    def test_zyphra_model(self):
        assert detect_provider_from_model("zyphra/zonos-v0.1-hybrid") == "zyphra"

    def test_anthropic_model(self):
        assert detect_provider_from_model("anthropic/claude-sonnet-4.6") == "anthropic"

    def test_bytedance_not_in_endpoints(self):
        """ByteDance Seed models must go through OpenRouter."""
        assert detect_provider_from_model("bytedance-seed/seed-2.0-lite") is None

    def test_no_prefix(self):
        assert detect_provider_from_model("claude-sonnet-4.6") is None

    def test_empty(self):
        assert detect_provider_from_model("") is None


# ── resolve_provider_base_url ─────────────────────────────────────────


class TestResolveProviderBaseUrl:
    def test_user_override_wins(self):
        url = resolve_provider_base_url("openai/gpt-4.1", "sk-abc", "https://custom.com/v1")
        assert url == "https://custom.com/v1"

    def test_openai_key(self):
        url = resolve_provider_base_url("openai/gpt-4.1", "sk-abc123", None)
        assert url == "https://api.openai.com/v1"

    def test_openrouter_key(self):
        url = resolve_provider_base_url("anthropic/claude-sonnet-4.6", "sk-or-abc", None)
        assert url == "https://openrouter.ai/api/v1"

    def test_google_key(self):
        url = resolve_provider_base_url("google/gemini-2.5-pro", "AIzaSyABC", None)
        assert url == "https://generativelanguage.googleapis.com/v1beta/openai"

    def test_groq_key(self):
        url = resolve_provider_base_url("groq/whisper-large-v3", "gsk_abc", None)
        assert url == "https://api.groq.com/openai/v1"

    def test_anthropic_key(self):
        url = resolve_provider_base_url("anthropic/claude-sonnet-4.6", "sk-ant-abc", None)
        assert url == "https://api.anthropic.com/v1"

    def test_unknown_key_and_model(self):
        url = resolve_provider_base_url("some-model", "random-key", None)
        assert url == "https://openrouter.ai/api/v1"

    def test_key_detection_beats_non_generic_model_detection(self):
        """If key says OpenAI but model says Google, key wins."""
        url = resolve_provider_base_url("google/gemini-2.5-pro", "sk-abc123", None)
        assert url == "https://api.openai.com/v1"

    def test_generic_sk_uses_deepseek_model_provider(self):
        url = resolve_provider_base_url("deepseek/deepseek-v4-pro", "sk-abc123", None)
        assert url == "https://api.deepseek.com/v1"

    def test_generic_sk_uses_qwen_model_provider(self):
        url = resolve_provider_base_url("qwen/qwen3.6-plus", "sk-abc123", None)
        assert url == "https://dashscope.aliyuncs.com/compatible-mode/v1"

    @pytest.mark.parametrize("model", ["moonshotai/kimi-k2.6", "moonshotai/kimi-k3"])
    def test_generic_sk_uses_moonshot_model_provider(self, model):
        url = resolve_provider_base_url(model, "sk-abc123", None)
        assert url == "https://api.moonshot.ai/v1"

    @pytest.mark.parametrize(
        "base_url",
        ["https://api.moonshot.ai/v1", "https://api.moonshot.cn/v1"],
    )
    def test_moonshot_official_regions_are_recognized(self, base_url):
        assert provider_from_base_url(base_url) == "moonshotai"
        _validate_llm_key_model_compatibility(
            "sk-" + "m" * 32,
            base_url,
            "moonshotai/kimi-k3",
        )

    def test_unknown_zyphra_key_uses_zyphra_model_provider(self):
        url = resolve_provider_base_url("zyphra/zonos-v0.1-hybrid", "zyphra-test-key", None)
        assert url == "https://api.zyphracloud.com/api/v1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolved_model", "api_key", "expected_url", "expected_wire_model"),
    [
        (
            "openai/whisper-1",
            "sk-openai-user",
            "https://api.openai.com/v1/audio/transcriptions",
            "whisper-1",
        ),
        (
            "groq/whisper-large-v3",
            "gsk_groq_user",
            "https://api.groq.com/openai/v1/audio/transcriptions",
            "whisper-large-v3",
        ),
    ],
)
async def test_native_stt_byok_routes_request_verbose_segment_timestamps(
    monkeypatch,
    resolved_model,
    api_key,
    expected_url,
    expected_wire_model,
):
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "text": "Measured narration.",
                "duration": 2.5,
                "segments": [
                    {"start": 0.2, "end": 2.3, "text": "Measured narration."}
                ],
                "words": [
                    {"start": 0.2, "end": 1.1, "word": "Measured"},
                    {"start": 1.2, "end": 2.3, "word": "narration."},
                ],
            }

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr(
        "packages.core.services.voice.whisper.httpx.AsyncClient",
        FakeClient,
    )

    result = await transcribe_blob(
        b"RIFF-audio",
        mime="audio/wav",
        filename="narration.wav",
        user_api_key=api_key,
        resolved_model=resolved_model,
        require_timestamps=True,
    )

    assert captured["url"] == expected_url
    assert captured["data"] == {
        "model": expected_wire_model,
        "response_format": "verbose_json",
        "timestamp_granularities[]": ["word", "segment"],
    }
    assert result.segments == [
        {"start": 0.2, "end": 2.3, "text": "Measured narration."}
    ]
    assert result.words == [
        {"start": 0.2, "end": 1.1, "text": "Measured"},
        {"start": 1.2, "end": 2.3, "text": "narration."},
    ]


@pytest.mark.asyncio
async def test_native_stt_ordinary_transcription_keeps_legacy_http_payload(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"text": "Ordinary transcript.", "duration": 1.5}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr(
        "packages.core.services.voice.whisper.httpx.AsyncClient",
        FakeClient,
    )

    result = await transcribe_blob(
        b"RIFF-audio",
        mime="audio/wav",
        filename="attachment.wav",
        user_api_key="sk-openai-user",
        resolved_model="openai/whisper-1",
        require_timestamps=False,
    )

    assert captured["url"] == "https://api.openai.com/v1/audio/transcriptions"
    assert captured["data"] == {
        "model": "whisper-1",
        "response_format": "verbose_json",
    }
    assert result.text == "Ordinary transcript."
    assert result.segments is None
    assert result.words is None


@pytest.mark.asyncio
async def test_native_stt_byok_uses_only_custom_openai_compatible_base_url(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "text": "Measured narration.",
                "duration": 1.0,
                "segments": [
                    {"start": 0.1, "end": 0.9, "text": "Measured narration."}
                ],
            }

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr(
        "packages.core.services.voice.whisper.httpx.AsyncClient",
        FakeClient,
    )

    await transcribe_blob(
        b"RIFF-audio",
        mime="audio/wav",
        user_api_key="sk-custom-endpoint-key",
        user_base_url="https://stt.example.test/v1/",
        resolved_model="openai/whisper-1",
        require_timestamps=True,
    )

    assert captured["url"] == "https://stt.example.test/v1/audio/transcriptions"
    assert captured["headers"]["Authorization"] == "Bearer sk-custom-endpoint-key"
    assert captured["data"]["model"] == "whisper-1"


@pytest.mark.asyncio
async def test_native_stt_byok_rejects_known_base_url_provider_mismatch(monkeypatch):
    class UnexpectedClient:
        def __init__(self, **_kwargs):
            raise AssertionError("provider mismatch must fail before network")

    monkeypatch.setattr(
        "packages.core.services.voice.whisper.httpx.AsyncClient",
        UnexpectedClient,
    )

    with pytest.raises(WhisperError, match="base URL routes to openai"):
        await transcribe_blob(
            b"RIFF-audio",
            mime="audio/wav",
            user_api_key="gsk_groq_user",
            user_base_url="https://api.openai.com/v1",
            resolved_model="groq/whisper-large-v3",
            require_timestamps=True,
        )


@pytest.mark.asyncio
async def test_chat_audio_stt_rejects_timestamp_required_alignment_before_network(monkeypatch):
    class UnexpectedClient:
        def __init__(self, **_kwargs):
            raise AssertionError("timestamp-less chat audio must be blocked before network")

    monkeypatch.setattr(
        "packages.core.services.voice.whisper.httpx.AsyncClient",
        UnexpectedClient,
    )

    with pytest.raises(WhisperError, match="timestamp-capable STT"):
        await transcribe_blob(
            b"RIFF-audio",
            mime="audio/wav",
            user_api_key="sk-or-user",
            resolved_model="openai/gpt-4o-audio-preview",
            require_timestamps=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved_model",
    ["openai/whisper-1", "openai/gpt-4o-audio-preview"],
)
async def test_platform_openrouter_fallback_returns_reference_aligned_timestamps(
    monkeypatch,
    resolved_model,
):
    captured = {}

    for key in (
        "WHISPER_API_KEY",
        "WHISPER_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "GROQ_API_KEY",
        "OPENROUTER_AUDIO_TRANSCRIPTION_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-platform")

    async def no_official_credential(provider, **_kwargs):
        if resolved_model == "openai/gpt-4o-audio-preview" and provider == "openrouter":
            return OfficialProviderCredential(
                provider="openrouter",
                api_key="sk-or-official",
                base_url="https://openrouter.ai/api/v1",
                source="env",
            )
        return None

    monkeypatch.setattr(
        "packages.core.services.model_gateway.resolve_gateway_credential",
        no_official_credential,
    )

    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"segments":['
                                '{"start":0.2,"end":1.8,"text":"First sentence."},'
                                '{"start":2.0,"end":3.9,"text":"Second sentence."}'
                                "]}"
                            )
                        }
                    }
                ]
            }

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr(
        "packages.core.services.voice.whisper.httpx.AsyncClient",
        FakeClient,
    )

    result = await transcribe_blob(
        b"RIFF-audio",
        mime="audio/wav",
        filename="narration.wav",
        resolved_model=resolved_model,
        require_timestamps=True,
        reference_transcript="First sentence. Second sentence.",
    )

    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["json"]["model"] == "google/gemini-3.1-flash-lite"
    assert captured["json"]["temperature"] == 0
    assert captured["json"]["top_p"] == 1
    assert "First sentence. Second sentence." in captured["json"]["messages"][0]["content"][1]["text"]
    assert result.model == "google/gemini-3.1-flash-lite"
    assert result.text == "First sentence. Second sentence."
    assert result.duration_seconds == 3.9
    assert result.segments == [
        {
            "start": 0.2,
            "end": 1.8,
            "text": "First sentence.",
            "timing_source": "measured_openrouter_audio_segments",
        },
        {
            "start": 2.0,
            "end": 3.9,
            "text": "Second sentence.",
            "timing_source": "measured_openrouter_audio_segments",
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolved_model", "env", "expected_url", "expected_wire_model"),
    [
        (
            "openai/whisper-1",
            {
                "WHISPER_API_KEY": "sk-platform-whisper",
                "WHISPER_BASE_URL": "https://api.openai.com/v1",
            },
            "https://api.openai.com/v1/audio/transcriptions",
            "whisper-1",
        ),
        (
            "groq/whisper-large-v3",
            {"GROQ_API_KEY": "gsk_platform_groq"},
            "https://api.groq.com/openai/v1/audio/transcriptions",
            "whisper-large-v3",
        ),
    ],
)
async def test_native_stt_platform_env_routes_without_byok(
    monkeypatch,
    resolved_model,
    env,
    expected_url,
    expected_wire_model,
):
    captured = {}

    for key in (
        "WHISPER_API_KEY",
        "WHISPER_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    async def no_official_credential(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        "packages.core.services.model_gateway.resolve_gateway_credential",
        no_official_credential,
    )

    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "text": "Measured narration.",
                "duration": 1.0,
                "segments": [
                    {"start": 0.0, "end": 1.0, "text": "Measured narration."}
                ],
            }

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr(
        "packages.core.services.voice.whisper.httpx.AsyncClient",
        FakeClient,
    )

    await transcribe_blob(
        b"RIFF-audio",
        mime="audio/wav",
        resolved_model=resolved_model,
        require_timestamps=True,
    )

    assert captured["url"] == expected_url
    assert captured["data"]["model"] == expected_wire_model


# ── normalize_model_for_provider ──────────────────────────────────────


class TestNormalizeModelForProvider:
    def test_openrouter_keeps_full_id(self):
        result = normalize_model_for_provider("anthropic/claude-sonnet-4.6", "https://openrouter.ai/api/v1")
        assert result == "anthropic/claude-sonnet-4.6"

    def test_fixed_qwen_id_stays_qwen_on_openrouter(self):
        result = normalize_model_for_provider(
            "qwen/qwen3.8-max",
            "https://openrouter.ai/api/v1",
        )
        assert result == "qwen/qwen3.8-max"

    def test_fixed_qwen_id_maps_to_alibaba_on_vercel(self):
        result = normalize_model_for_provider(
            "qwen/qwen3.8-max",
            "https://ai-gateway.vercel.sh/v1",
        )
        assert result == "alibaba/qwen3.8-max"

    def test_fixed_qwen_id_strips_namespace_on_dashscope(self):
        result = normalize_model_for_provider(
            "qwen/qwen3.8-max",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
        )
        assert result == "qwen3.8-max"

    def test_historical_alibaba_id_uses_qwen_native_provider(self):
        assert provider_for_model_id("alibaba/qwen3.8-max") == "qwen"
        _validate_llm_key_model_compatibility(
            "sk-" + "q" * 32,
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "alibaba/qwen3.8-max",
        )
        assert (
            normalize_model_for_provider(
                "alibaba/qwen3.8-max",
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
            )
            == "qwen3.8-max"
        )

    def test_vercel_gateway_keeps_full_id(self):
        result = normalize_model_for_provider(
            "anthropic/claude-sonnet-4.6",
            "https://ai-gateway.vercel.sh/v1",
        )
        assert result == "anthropic/claude-sonnet-4.6"
        assert provider_from_base_url("https://ai-gateway.vercel.sh/v1") == "vercel"

    def test_direct_openai_strips_prefix(self):
        result = normalize_model_for_provider("openai/gpt-4.1", "https://api.openai.com/v1")
        assert result == "gpt-4.1"

    @pytest.mark.parametrize(
        "base_url",
        ["https://api.moonshot.ai/v1", "https://api.moonshot.cn/v1"],
    )
    def test_direct_kimi_strips_catalog_prefix(self, base_url):
        result = normalize_model_for_provider("moonshotai/kimi-k3", base_url)
        assert result == "kimi-k3"

    def test_direct_google_strips_prefix(self):
        result = normalize_model_for_provider(
            "google/gemini-2.5-pro", "https://generativelanguage.googleapis.com/v1beta/openai"
        )
        assert result == "gemini-2.5-pro"

    def test_direct_anthropic_strips_prefix_and_hyphenates_version(self):
        result = normalize_model_for_provider("anthropic/claude-sonnet-4.6", "https://api.anthropic.com/v1")
        assert result == "claude-sonnet-4-6"

    def test_no_prefix_unchanged(self):
        result = normalize_model_for_provider("gpt-4o", "https://api.openai.com/v1")
        assert result == "gpt-4o"

    def test_empty_model(self):
        result = normalize_model_for_provider("", "https://api.openai.com/v1")
        assert result == ""


# ── vision fallback routing metadata ──────────────────────────────────


class TestVisionFallbackRoutingMetadata:
    @staticmethod
    def _image_messages():
        return [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,aW1hZ2U="},
                    }
                ],
            }
        ]

    @pytest.mark.parametrize(
        ("requested_model", "expected_model"),
        [
            ("gpt-5.6", "openai/gpt-5.6-sol"),
            ("openai/gpt-5.6-sol", "openai/gpt-5.6-sol"),
            ("gpt-5.6-terra", "openai/gpt-5.6-terra"),
            ("openai/gpt-5.6-luna", "openai/gpt-5.6-luna"),
            ("gpt-5.5", "openai/gpt-5.5"),
            ("openai/gpt-5.5", "openai/gpt-5.5"),
            ("gpt-5.5-pro", "openai/gpt-5.5-pro"),
            ("openai/gpt-5.5-pro", "openai/gpt-5.5-pro"),
        ],
    )
    def test_gpt55_image_input_keeps_canonical_openai_model(self, requested_model, expected_model):
        assert _resolve_vision_model_if_needed(requested_model, self._image_messages()) == expected_model

    def test_unknown_image_model_does_not_silently_switch_provider(self):
        assert (
            _resolve_vision_model_if_needed(
                "custom/acme-multimodal-preview",
                self._image_messages(),
            )
            == "custom/acme-multimodal-preview"
        )

    def test_model_input_modalities_are_centralized(self):
        from packages.core.constants import models

        assert models.model_input_modalities("openai/gpt-4") == frozenset({"text"})
        assert models.model_input_modalities("openai/gpt-5.6-sol") == frozenset({"text", "image"})
        assert models.model_input_modalities("openai/gpt-5.6-terra") == frozenset({"text", "image"})
        assert models.model_input_modalities("openai/gpt-5.6-luna") == frozenset({"text", "image"})
        assert models.model_input_modalities("openai/gpt-5.5") == frozenset({"text", "image"})
        assert models.model_input_modalities("openai/gpt-5.5-pro") == frozenset({"text", "image"})
        assert models.model_input_modalities("moonshotai/kimi-k3") == frozenset({"text", "image", "video"})
        assert models.model_input_modalities("qwen/qwen3.8-max") == frozenset({"text", "image", "video"})
        assert models.model_input_modalities("qwen/qwen3.7-flash") == frozenset({"text", "image", "video"})
        assert models.model_input_modalities("custom/unknown") is None

    def test_explicit_text_only_model_uses_configured_vision_fallback(self, monkeypatch):
        monkeypatch.setenv("LLM_VISION_MODEL", "openai/gpt-4o")

        assert (
            _resolve_vision_model_if_needed(
                "deepseek/deepseek-v4-pro",
                self._image_messages(),
            )
            == "openai/gpt-4o"
        )

    def test_gpt55_image_routing_keeps_openai_byok_metadata(self):
        metadata = {
            "llm_api_key": "sk-" + "o" * 32,
            "llm_base_url": "https://api.openai.com/v1",
            "trace_id": "keep-me",
        }

        resolved_model = _resolve_vision_model_if_needed("gpt-5.5", self._image_messages())
        routed = _route_metadata_for_resolved_model(metadata, resolved_model, resolved_model)

        assert routed == {**metadata, "_resolved_model": "openai/gpt-5.5"}

    def test_drops_incompatible_deepseek_byok_after_vision_model_switch(self):
        metadata = {
            "llm_api_key": "sk-" + "d" * 32,
            "llm_base_url": "https://api.deepseek.com/v1",
            "trace_id": "keep-me",
        }

        routed = _route_metadata_for_resolved_model(
            metadata,
            "deepseek/deepseek-v4-pro",
            "anthropic/claude-sonnet-4.6",
        )

        assert routed is not None
        assert "llm_api_key" not in routed
        assert "llm_base_url" not in routed
        assert routed["_resolved_model"] == "anthropic/claude-sonnet-4.6"
        assert routed["trace_id"] == "keep-me"

    def test_keeps_compatible_anthropic_byok_after_vision_model_switch(self):
        metadata = {"llm_api_key": "sk-ant-" + "a" * 32}

        routed = _route_metadata_for_resolved_model(
            metadata,
            "deepseek/deepseek-v4-pro",
            "anthropic/claude-sonnet-4.6",
        )

        assert routed is not None
        assert routed["llm_api_key"] == metadata["llm_api_key"]
        assert routed["_resolved_model"] == "anthropic/claude-sonnet-4.6"


# ── official provider routing ─────────────────────────────────────────


class TestOfficialProviderRouting:
    @pytest.mark.asyncio
    async def test_child_without_metadata_verifies_sponsors_binding_before_platform(self, monkeypatch):
        from unittest.mock import AsyncMock

        from packages.core.ai import llm_client
        from packages.core.services import model_resolver

        monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
        read = AsyncMock(return_value={"_byok_required": True})
        monkeypatch.setattr(model_resolver, "resolve_llm_metadata_for_user", read)
        monkeypatch.setattr(llm_client, "resolve_platform_model_relay", AsyncMock(side_effect=AssertionError))
        ctx = llm_client.LLMBillingContext("customer", payer_entity_id="sponsor")
        token = llm_client._billing_ctx_var.set(ctx)
        try:
            model = "anthropic/claude-fable-5.2"
            route = await resolve_llm_routing_for_model(model)
            assert not route.api_key and route.source == "byok_unusable"
            read.assert_awaited_once_with("primary", entity_id="customer", payer_entity_id="sponsor", selected_model=model)
        finally:
            llm_client._billing_ctx_var.reset(token)

    @pytest.mark.asyncio
    async def test_fixed_model_without_matching_team_endpoint_never_leases_platform(self, monkeypatch):
        from packages.core.ai import llm_client
        from packages.core.services.model_resolver import resolve_llm_metadata_from_settings

        monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
        async def forbidden(*args, **kwargs):
            pytest.fail("A team text key prohibits even a platform relay lookup")
        monkeypatch.setattr(llm_client, "resolve_platform_model_relay", forbidden)
        settings = {
            "llm_api_keys": {"primary": "sk-relay-" + "r" * 32},
            "llm_base_urls": {"primary": "https://relay.example/v1"},
            "llm_api_key_models": {"primary": "gpt-6.1-sol"},
        }
        meta = resolve_llm_metadata_from_settings(settings, selected_model="gpt-6.1-sol")
        model = "anthropic/claude-fable-5.2"
        route = await resolve_llm_routing_for_model(model, {**meta, "_resolved_model": model})
        assert route.source == "byok_unusable" and not route.api_key
        del settings["llm_api_key_models"]
        route = await resolve_llm_routing_for_model(model, resolve_llm_metadata_from_settings(settings, selected_model=model))
        assert route.source == "byok_unusable" and not route.api_key

    @pytest.mark.asyncio
    async def test_official_route_uses_vercel_gateway_first(self, monkeypatch):
        monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
        import packages.core.services.platform_model_provider_keys as provider_keys
        from packages.core.ai import llm_client

        async def fake_resolve(provider: str, *, reason: str = "", sources=("db", "env")):
            assert provider == "vercel"
            return OfficialProviderCredential(
                provider="vercel",
                api_key="vck_official-provider-key-1234567890",
                base_url="https://ai-gateway.vercel.sh/v1",
                source="official",
                source_detail="test",
            )

        token = llm_client._is_byok_call.set(True)
        try:
            monkeypatch.setattr(provider_keys, "resolve_official_provider_credential", fake_resolve)
            routing = await resolve_llm_routing_for_model("anthropic/claude-sonnet-4.6")
        finally:
            llm_client._is_byok_call.reset(token)

        assert routing.api_key == "vck_official-provider-key-1234567890"
        assert routing.base_url == "https://ai-gateway.vercel.sh/v1"
        assert routing.provider == "vercel"
        assert routing.source == "official"
        assert llm_client._is_byok_call.get(False) is False

    @pytest.mark.asyncio
    async def test_native_byok_wins_over_official_provider_token(self, monkeypatch):
        import packages.core.services.platform_model_provider_keys as provider_keys
        from packages.core.ai import llm_client

        async def fail_resolve(*_args, **_kwargs):
            raise AssertionError("BYOK routing should not query official provider tokens")

        monkeypatch.setattr(provider_keys, "resolve_official_provider_credential", fail_resolve)
        token = llm_client._is_byok_call.set(False)
        try:
            routing = await resolve_llm_routing_for_model(
                "anthropic/claude-sonnet-4.6",
                {"llm_api_key": "sk-ant-user-byok-key-1234567890"},
            )
            assert llm_client._is_byok_call.get(False) is True
        finally:
            llm_client._is_byok_call.reset(token)

        assert routing.api_key == "sk-ant-user-byok-key-1234567890"
        assert routing.base_url == "https://api.anthropic.com/v1"
        assert routing.source == "byok"

    @pytest.mark.asyncio
    async def test_call_uses_the_saved_key_of_the_called_models_provider(self, monkeypatch):
        """An agent fixed to another provider's model runs on that provider's key.

        Metadata was resolved for the team's Anthropic Primary model; the call
        runs an OpenAI model, so the team's OpenAI key must serve it instead of
        the call falling back to Manor credits.
        """
        monkeypatch.setenv("DEPLOYMENT_MODE", "oss")
        from packages.core.ai import llm_client

        anthropic_key = "sk-ant-team-key-" + "a" * 24
        openai_key = "sk-proj-team-key-" + "o" * 24
        metadata = {
            "llm_api_key": anthropic_key,
            "llm_provider_keys": {
                "anthropic": {"api_key": anthropic_key, "base_url": ""},
                "openai": {"api_key": openai_key, "base_url": ""},
            },
            "_resolved_model": "openai/gpt-6-luna",
        }

        assert llm_client.metadata_has_native_byok(metadata) is True
        token = llm_client._is_byok_call.set(False)
        try:
            routing = await resolve_llm_routing_for_model("openai/gpt-6-luna", metadata)
            unkeyed = await resolve_llm_routing_for_model(
                "deepseek/deepseek-v4-flash",
                {**metadata, "_resolved_model": "deepseek/deepseek-v4-flash"},
            )
        finally:
            llm_client._is_byok_call.reset(token)

        assert (routing.api_key, routing.base_url, routing.source) == (
            openai_key, "https://api.openai.com/v1", "byok",
        )
        # No saved DeepSeek key: the Anthropic key is never sent to DeepSeek.
        assert unkeyed.api_key != anthropic_key
        assert unkeyed.source != "byok"

    @pytest.mark.asyncio
    async def test_a_relay_key_routes_its_providers_models_through_the_relay(self, monkeypatch):
        """A team key saved with a relay base URL serves its provider's models
        through the relay: provider protocol, both auth headers, still BYOK."""
        monkeypatch.setenv("DEPLOYMENT_MODE", "oss")
        from packages.core.ai import llm_client

        relay_key = "sk-" + "r" * 40
        metadata = {
            "llm_api_key": relay_key,
            "llm_base_url": "https://relay.example.com",
            "_byok_relay": "anthropic",
            "llm_provider_keys": {
                "anthropic": {"api_key": relay_key, "base_url": "https://relay.example.com", "relay": True},
            },
            "_resolved_model": "anthropic/claude-fable-5.2",
        }
        assert llm_client.metadata_has_native_byok(metadata) is True
        byok = llm_client._is_byok_call.set(False)
        try:
            routing = await resolve_llm_routing_for_model("anthropic/claude-fable-5.2", metadata)
            headers = llm_client._anthropic_request_headers(relay_key)
            assert llm_client._is_byok_call.get() is True
        finally:
            llm_client._is_byok_call.reset(byok)
            llm_client._model_relay_route.set(None)

        assert (routing.api_key, routing.base_url, routing.provider) == (
            relay_key, "https://relay.example.com/v1", "anthropic",
        )
        assert routing.is_byok and routing.is_model_relay and routing.pricing_source == "byok"
        assert headers["x-api-key"] == relay_key and headers["authorization"] == f"Bearer {relay_key}"
        # Another provider's model never goes to this relay.
        other = await resolve_llm_routing_for_model(
            "openai/gpt-6-luna", {**metadata, "_resolved_model": "openai/gpt-6-luna"},
        )
        llm_client._model_relay_route.set(None)
        assert other.base_url != "https://relay.example.com/v1"

    @pytest.mark.asyncio
    async def test_an_endpoint_saved_with_a_model_alias_serves_its_catalog_model(self, monkeypatch):
        """Live 2026-11-22: Primary AI was claude-opus-5-5 on a relay's sk- key. Calls run the catalog
        id anthropic/claude-opus-5.5, so the key was taken for an OpenAI key and every Claude call
        went to the platform route on credits, while AI models said "Your own key"."""
        monkeypatch.setenv("DEPLOYMENT_MODE", "oss")
        from packages.core.ai import llm_client

        relay_key = "sk-" + "e" * 64
        openai_key = "sk-proj-team-key-" + "o" * 24
        metadata = {
            "llm_api_key": relay_key,
            "llm_base_url": "https://relay.example.com/v1",
            "_byok_model": "claude-opus-5-5",
            "_byok_tested_model": "claude-opus-5-5",
            "llm_provider_keys": {"openai": {"api_key": openai_key, "base_url": ""}},
        }
        catalog_id = llm_client._resolve_llm_model("claude-opus-5-5")
        assert catalog_id != "claude-opus-5-5"
        call = {**metadata, "_resolved_model": catalog_id}
        assert llm_client.metadata_has_native_byok(call) is True
        byok = llm_client._is_byok_call.set(False)
        try:
            routing = await resolve_llm_routing_for_model(catalog_id, call)
            assert llm_client._is_byok_call.get() is True
            # Another model takes its provider's saved key, not the endpoint's.
            other = await resolve_llm_routing_for_model(
                "openai/gpt-6-luna", {**metadata, "_resolved_model": "openai/gpt-6-luna"},
            )
        finally:
            llm_client._is_byok_call.reset(byok)

        assert (routing.api_key, routing.base_url, routing.source) == (
            relay_key, "https://relay.example.com/v1", "byok",
        )
        # The relay knows the model by the id it was tested with, not the catalog id.
        assert routing.wire_model == "claude-opus-5-5"
        llm_client._validate_llm_key_model_compatibility(relay_key, routing.base_url, routing.wire_model)
        assert (other.api_key, other.wire_model) == (openai_key, "")

    @pytest.mark.asyncio
    async def test_a_team_key_set_for_the_model_fails_the_call_instead_of_spending_credits(self, monkeypatch):
        """With the team's own key set for a model, a call it cannot run fails with a clear
        error; a utility model without a matching key must not spend on the platform either.
        The team's key is not another payer's BYOK configuration."""
        monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
        from packages.core.ai import llm_client
        from packages.core.services.model_gateway import ModelGatewayRoute

        catalog_id = llm_client._resolve_llm_model("claude-opus-5-5")
        # An old Primary key that follows models.primary: an OpenAI key, Primary now on Claude.
        stale = {"llm_api_key": "sk-proj-stale-key-" + "s" * 24, "_byok_model": "claude-opus-5-5"}
        official = []

        async def official_route(model_id, **kwargs):
            official.append(model_id)
            return ModelGatewayRoute(api_key="platform-key", base_url="https://gateway.example/v1",
                                     provider="vercel", source="official")

        async def no_relay(role, model_id):
            return None

        monkeypatch.setattr(llm_client, "resolve_official_model_route", official_route)
        monkeypatch.setattr(llm_client, "resolve_platform_model_relay", no_relay)
        byok = llm_client._is_byok_call.set(False)
        try:
            refused = await resolve_llm_routing_for_model(catalog_id, {**stale, "_resolved_model": catalog_id})
            utility = await resolve_llm_routing_for_model(
                "google/gemini-2.5-flash-lite", {**stale, "_resolved_model": "google/gemini-2.5-flash-lite"},
            )
            monkeypatch.setattr(llm_client, "_byok_owner_pays_bound_call", lambda metadata: False)
            delivered = await resolve_llm_routing_for_model(catalog_id, {**stale, "_resolved_model": catalog_id})
        finally:
            llm_client._is_byok_call.reset(byok)

        assert (refused.api_key, refused.source) == ("", "byok_unusable")
        message, code = llm_client._unroutable_detail(refused, catalog_id)
        assert code == "byok_key_unusable" and "never switch to Manor credits" in message
        assert official == [catalog_id]
        assert (utility.source, delivered.source) == ("byok_unusable", "official")

    @pytest.mark.asyncio
    async def test_a_key_never_tested_with_the_model_keeps_the_provider_checks(self, monkeypatch):
        """An old Primary key only follows models.primary: after the role moved to a Claude
        model, its OpenAI key must not be sent to Anthropic."""
        monkeypatch.setenv("DEPLOYMENT_MODE", "oss")
        from packages.core.ai import llm_client

        stale_key = "sk-proj-stale-key-" + "s" * 24
        catalog_id = llm_client._resolve_llm_model("claude-opus-5-5")
        metadata = {"llm_api_key": stale_key, "_resolved_model": catalog_id}
        assert llm_client.metadata_has_native_byok(metadata) is False
        byok = llm_client._is_byok_call.set(False)
        try:
            routing = await resolve_llm_routing_for_model(catalog_id, metadata)
        finally:
            llm_client._is_byok_call.reset(byok)
        assert routing.api_key != stale_key and not routing.is_byok

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode,blocked,key_field", [
        ("cloud", False, "llm_api_key"), ("cloud", True, "llm_api_key"),
        ("cloud", True, "_resolved_api_key"), ("oss", False, "llm_api_key"),
    ])
    async def test_native_byok_connections_use_the_public_boundary_only_in_cloud(self, monkeypatch, mode, blocked, key_field):
        import httpx
        from unittest.mock import AsyncMock
        from packages.core.ai import llm_client
        from packages.core.services import platform_model_relays
        from packages.core.services.dashboard_http import DashboardHttpPolicyError

        monkeypatch.setenv("DEPLOYMENT_MODE", mode)
        base = "https://custom.example.test/v1" if mode == "cloud" else "http://127.0.0.1:8000/v1"
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(302, headers={"location": "https://127.0.0.1/private"})

        client_factory = httpx.AsyncClient
        monkeypatch.setattr(llm_client.httpx, "AsyncClient", lambda **options: client_factory(
            **{**options, "transport": options.get("transport") or httpx.MockTransport(respond)},
        ))
        pin = AsyncMock(return_value={
            "transport": httpx.MockTransport(respond), "trust_env": False, "follow_redirects": False,
        })
        if blocked:
            pin.side_effect = DashboardHttpPolicyError("DNS no longer resolves to a public address")
        monkeypatch.setattr(platform_model_relays, "relay_http_options", pin)
        byok = llm_client._is_byok_call.set(False)
        try:
            route = await resolve_llm_routing_for_model("custom-model", {
                key_field: "custom-fixture-key-000000000000",
                "llm_base_url": base, "_resolved_model": "custom-model",
            })
            assert route.is_byok and route.base_url == base
            if blocked:
                with pytest.raises(DashboardHttpPolicyError):
                    await llm_client.get_llm_client()
            else:
                client = await llm_client.get_llm_client()
                if mode == "cloud":
                    response = await client.post(f"{base}/chat/completions", json={})
                    assert response.status_code == 302
                    assert len(requests) == 1  # no redirect into a private host
            if mode == "cloud":
                pin.assert_awaited_once_with(base)
            else:
                pin.assert_not_awaited()
        finally:
            await llm_client.close_llm_client()
            llm_client._is_byok_call.reset(byok)
            llm_client._model_relay_route.set(None)

    def test_a_platform_relay_keeps_sending_only_its_api_key_header(self):
        from packages.core.ai import llm_client
        from packages.core.services.model_gateway import ModelGatewayRoute

        key = "relay-" + "p" * 30
        llm_client._model_relay_route.set(ModelGatewayRoute(
            api_key=key, base_url="https://relay.example.com/v1", provider="anthropic",
            source="official", source_detail="model_relay:primary",
        ))
        try:
            headers = llm_client._anthropic_request_headers(key)
        finally:
            llm_client._model_relay_route.set(None)
        assert headers["x-api-key"] == key and "authorization" not in headers

    def test_custom_endpoint_credential_keeps_serving_its_own_model(self):
        from packages.core.ai.llm_client import bind_provider_key_for_model

        metadata = {
            "llm_api_key": "sk-relay-key-" + "r" * 24,
            "llm_base_url": "https://relay.example.com/v1",
            "_byok_model": "openai/gpt-5.5",
            "llm_provider_keys": {"openai": {"api_key": "sk-proj-" + "o" * 24, "base_url": ""}},
        }

        assert bind_provider_key_for_model(metadata, "openai/gpt-5.5") is metadata
        switched = bind_provider_key_for_model(metadata, "openai/gpt-6-luna")
        assert switched["llm_api_key"] == "sk-proj-" + "o" * 24
        assert "llm_base_url" not in switched and "_byok_model" not in switched

    @pytest.mark.asyncio
    async def test_openrouter_fallback_when_vercel_gateway_missing(self, monkeypatch):
        monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
        import packages.core.services.platform_model_provider_keys as provider_keys
        from packages.core.ai import llm_client

        async def fake_resolve(provider: str, *, reason: str = "", sources=("db", "env")):
            if provider == "vercel":
                return None
            assert provider == "openrouter"
            return OfficialProviderCredential(
                provider="openrouter",
                api_key="sk-or-official-fallback-key-1234567890",
                base_url="https://openrouter.ai/api/v1",
                source="official",
                source_detail="test",
            )

        token = llm_client._is_byok_call.set(True)
        try:
            monkeypatch.setattr(provider_keys, "resolve_official_provider_credential", fake_resolve)
            routing = await resolve_llm_routing_for_model("anthropic/claude-sonnet-4.6")
        finally:
            llm_client._is_byok_call.reset(token)

        assert routing.api_key == "sk-or-official-fallback-key-1234567890"
        assert routing.base_url == "https://openrouter.ai/api/v1"
        assert routing.provider == "openrouter"
        assert llm_client._is_byok_call.get(False) is False

    @pytest.mark.asyncio
    async def test_oss_without_byok_does_not_use_official_or_env_fallback(self, monkeypatch):
        monkeypatch.setenv("DEPLOYMENT_MODE", "oss")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-env-should-not-be-used")
        import packages.core.services.platform_model_provider_keys as provider_keys
        from packages.core.ai import llm_client

        async def fail_resolve(*_args, **_kwargs):
            raise AssertionError("OSS routing must not query official provider tokens")

        monkeypatch.setattr(provider_keys, "resolve_official_provider_credential", fail_resolve)
        token = llm_client._is_byok_call.set(True)
        try:
            routing = await resolve_llm_routing_for_model("anthropic/claude-sonnet-4.6")
        finally:
            llm_client._is_byok_call.reset(token)

        assert routing.api_key == ""
        assert routing.provider == "anthropic"
        assert routing.source == "missing"
        assert llm_client._is_byok_call.get(False) is False


# ── Anthropic native sampling-parameter gate ──────────────────────────


class TestAnthropicSamplingParamsGate:
    """Anthropic removed temperature/top_p/top_k from Opus 4.7 onward and
    the Fable/Mythos tier — the native /v1/messages payload must omit them
    or the request 400s. Older Claude models still accept temperature."""

    def test_fable_normalizes_and_rejects_sampling(self):
        from packages.core.ai.llm_client import _anthropic_accepts_sampling_params

        wire = normalize_model_for_provider(
            "anthropic/claude-fable-5",
            "https://api.anthropic.com/v1",
        )
        assert wire == "claude-fable-5"
        assert _anthropic_accepts_sampling_params(wire) is False

    def test_fable_51_routes_to_every_provider_and_rejects_sampling(self):
        from packages.core.ai.llm_client import _anthropic_accepts_sampling_params

        catalog_id = "anthropic/claude-fable-5.1"
        # Anthropic native uses hyphenated point releases; the gateways keep
        # the dotted catalog id verbatim.
        assert normalize_model_for_provider(catalog_id, "https://api.anthropic.com/v1") == "claude-fable-5-1"
        assert normalize_model_for_provider(catalog_id, "https://openrouter.ai/api/v1") == catalog_id
        assert normalize_model_for_provider(catalog_id, "https://ai-gateway.vercel.sh/v1") == catalog_id
        assert _anthropic_accepts_sampling_params("claude-fable-5-1") is False

    def test_opus_55_routes_to_every_provider_and_rejects_sampling(self):
        from packages.core.ai.llm_client import _anthropic_accepts_sampling_params

        catalog_id = "anthropic/claude-opus-5.5"
        assert normalize_model_for_provider(catalog_id, "https://api.anthropic.com/v1") == "claude-opus-5-5"
        assert normalize_model_for_provider(catalog_id, "https://openrouter.ai/api/v1") == catalog_id
        assert normalize_model_for_provider(catalog_id, "https://ai-gateway.vercel.sh/v1") == catalog_id
        from packages.core.services.model_provider_handlers import (
            CATALOG_PROVIDER_CAPABILITIES,
            vercel_model_id,
        )

        assert vercel_model_id(catalog_id) == catalog_id
        assert ("primary", "anthropic") in CATALOG_PROVIDER_CAPABILITIES
        assert _anthropic_accepts_sampling_params("claude-opus-5-5") is False
        assert _anthropic_accepts_sampling_params("claude-opus-5") is False

    def test_opus_47_and_newer_reject_sampling(self):
        from packages.core.ai.llm_client import _anthropic_accepts_sampling_params

        assert _anthropic_accepts_sampling_params("claude-opus-4-7") is False
        assert _anthropic_accepts_sampling_params("claude-opus-4-8") is False
        assert _anthropic_accepts_sampling_params("claude-mythos-5") is False
        # Future point releases stay covered by the prefix match.
        assert _anthropic_accepts_sampling_params("claude-fable-5.1") is False
        assert _anthropic_accepts_sampling_params("claude-fable-5-2") is False
        assert _anthropic_accepts_sampling_params("claude-sonnet-5-5") is False
        assert _anthropic_accepts_sampling_params("claude-haiku-5-5") is False

    def test_older_claude_models_keep_sampling(self):
        from packages.core.ai.llm_client import _anthropic_accepts_sampling_params

        assert _anthropic_accepts_sampling_params("claude-sonnet-4-6") is True
        assert _anthropic_accepts_sampling_params("claude-opus-4-6") is True
        assert _anthropic_accepts_sampling_params("claude-haiku-4-5") is True
