"""Whisper transcription — blob-in / text-out helper.

Single source of truth for OpenAI ``/audio/transcriptions`` calls. Used
by:
  * ``apps/api/routers/audio.py`` for the floating-chat mic button
  * ``packages/core/services/file_context.py`` for chat audio attachments

Both callers feed in raw bytes; this module owns the HTTP call, error
normalisation, and credit billing. The returned text + duration let the
caller decide how to present it (UI label vs inline transcript).
"""
from __future__ import annotations

import logging
import os
import base64
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

import httpx

from packages.core.services.voice.speech_request import begin_speech_provider_request

logger = logging.getLogger(__name__)


# Cap upload size — OpenAI's hard limit is 25 MB.
WHISPER_MAX_UPLOAD_BYTES = 25 * 1024 * 1024

# OpenAI whisper-1: $0.006 per minute of audio.
_WHISPER_USD_PER_MINUTE = 0.006


class WhisperError(Exception):
    """Raised when the Whisper request fails for a known reason
    (missing key, oversized input, upstream HTTP error). The message
    is user-safe — callers can surface it directly."""


class WhisperTimestampError(WhisperError):
    """Raised when a transcription route cannot return measured segments."""


class WhisperUploadTooLargeError(WhisperError):
    """Raised before an oversized audio upload is sent to a provider."""


@dataclass
class WhisperResult:
    text: str
    duration_seconds: float
    model: str
    # Per-segment timing from the native Whisper ``verbose_json`` response.
    # Each dict: {"start": float, "end": float, "text": str}. ``None`` when
    # timestamps are unavailable (e.g. the OpenRouter chat-audio fallback).
    segments: list[dict] | None = None
    # Word-level timing from native verbose transcription responses.
    words: list[dict] | None = None
    cost_usd: float | None = None
    # The provider's token usage, from token-billed (chat-audio) transcription.
    usage: dict | None = None


async def transcribe_blob(
    blob: bytes,
    *,
    mime: str,
    filename: str = "audio.webm",
    language: Optional[str] = None,
    user_api_key: Optional[str] = None,
    user_base_url: Optional[str] = None,
    resolved_model: Optional[str] = None,
    require_timestamps: bool = False,
    reference_transcript: Optional[str] = None,
    word_timestamps: bool = False,
    prompt: Optional[str] = None,
) -> WhisperResult:
    """Send ``blob`` to OpenAI Whisper, return the transcript + duration.

    ``word_timestamps`` asks for per-word times. The Vercel gateway returns
    either line segments or words, not both; with it, its segments are words.

    ``prompt`` is words the audio is expected to contain (Whisper's recognition
    hint); only the native transcription route sends it. Native segments keep
    Whisper's ``no_speech_prob`` and ``avg_logprob`` so a caller can tell heard
    speech from what the decoder made up.

    Does NOT bill — caller is responsible for that step (audio router
    bills against the requesting user; file_context bills against the
    workspace's entity). Decoupling lets the same call serve both
    paths without forcing one billing identity on the other.

    Raises ``WhisperError`` for any failure that should be reported to
    the user. The exception message is safe to surface verbatim.
    """
    if not blob:
        raise WhisperError("Empty audio upload")
    if len(blob) > WHISPER_MAX_UPLOAD_BYTES:
        raise WhisperUploadTooLargeError(
            f"Audio too large: {len(blob) / 1024 / 1024:.1f} MB > "
            f"{WHISPER_MAX_UPLOAD_BYTES // (1024 * 1024)} MB. "
            "Whisper's hard limit is 25 MB; record a shorter clip."
        )

    # Resolve API key + base URL for Whisper transcription.
    #
    # Native transcription uses multipart audio; OpenRouter's dedicated STT
    # endpoint uses JSON/base64. Timestamp alignment retains its native or
    # reference-aligned chat-audio path.
    #   - OpenAI (api.openai.com) — the canonical Whisper host
    #   - Groq (api.groq.com) — fast Whisper, same API shape
    #   - Any OpenAI-compatible endpoint via WHISPER_BASE_URL
    #
    # Key priority:
    #   1. User's BYOK key — assumed OpenAI-compatible
    #   2. Cloud-only platform official provider tokens

    # Use resolved model from user/entity preferences (Account page picker)
    # or fall back to env / defaults.
    model = resolved_model or os.getenv("WHISPER_MODEL", "")
    reported_model = model

    # Detect which API path to use based on the model ID
    # Chat-based models (gpt-4o-audio, gpt-audio-mini) use /chat/completions
    # Whisper models use /audio/transcriptions
    _CHAT_AUDIO_MODELS = {"openai/gpt-4o-audio-preview", "openai/gpt-audio-mini", "openai/gpt-audio"}
    use_chat_api = model in _CHAT_AUDIO_MODELS
    selected_provider = model.split("/", 1)[0].lower() if "/" in model else ""

    api_key = ""
    base_url = ""
    use_vercel_transcription = False
    vercel_auth_method = "api-key"
    requested_base_url = str(user_base_url or "").strip().rstrip("/")
    if requested_base_url and not str(user_api_key or "").strip():
        raise WhisperError("A custom STT base URL requires a matching user API key.")

    # 1. BYOK
    if user_api_key and user_api_key.strip():
        from packages.core.services.model_gateway import (
            detect_provider_from_key,
            provider_from_base_url,
        )

        api_key = user_api_key.strip()
        key_provider = detect_provider_from_key(api_key)
        base_provider = provider_from_base_url(requested_base_url) if requested_base_url else None
        if selected_provider in {"openai", "groq"} and key_provider in {"openai", "groq"}:
            if selected_provider != key_provider:
                raise WhisperError(
                    f"The selected STT model uses {selected_provider}, but the saved BYOK key is for {key_provider}."
                )
        if base_provider in {"openai", "groq"} and selected_provider:
            if base_provider != selected_provider:
                raise WhisperError(
                    f"The custom STT base URL routes to {base_provider}, but the selected model uses "
                    f"{selected_provider}."
                )
        if base_provider in {"openai", "groq"} and key_provider in {"openai", "groq"}:
            if base_provider != key_provider:
                raise WhisperError(
                    f"The custom STT base URL routes to {base_provider}, but the saved BYOK key is for "
                    f"{key_provider}."
                )
        if requested_base_url:
            if base_provider == "openrouter" and not use_chat_api and require_timestamps:
                error_type = WhisperTimestampError if require_timestamps else WhisperError
                raise error_type(
                    "Native Whisper transcription requires a timestamp-capable OpenAI-compatible "
                    "audio transcription endpoint; OpenRouter STT does not return measured segments."
                )
            base_url = requested_base_url
            if base_provider != "openrouter" and selected_provider and model.startswith(f"{selected_provider}/"):
                model = model.split("/", 1)[1]
        elif use_chat_api:
            if api_key.startswith("sk-or-"):
                base_url = "https://openrouter.ai/api/v1"
            elif api_key.startswith("sk-"):
                base_url = "https://api.openai.com/v1"
                if model.startswith("openai/"):
                    model = model.split("/", 1)[1]
            else:
                raise WhisperError("Chat-audio transcription requires an OpenRouter or OpenAI API key.")
        else:
            if api_key.startswith("sk-or-") and require_timestamps:
                raise WhisperError(
                    "Measured transcription timestamps require an OpenAI or Groq key."
                )
            if api_key.startswith("sk-or-"):
                base_url = "https://openrouter.ai/api/v1"
            elif api_key.startswith("gsk_"):
                if selected_provider and selected_provider != "groq":
                    raise WhisperError(
                        f"The selected STT model uses {selected_provider}, but the saved BYOK key is for Groq."
                    )
                base_url = "https://api.groq.com/openai/v1"
                if not model or model == "whisper-1":
                    model = "whisper-large-v3"
                elif model.startswith("groq/"):
                    model = model.split("/", 1)[1]
            else:
                if selected_provider and selected_provider != "openai":
                    raise WhisperError(
                        f"The selected STT model uses {selected_provider}, but the saved BYOK key is for OpenAI."
                    )
                base_url = "https://api.openai.com/v1"
                if model.startswith("openai/"):
                    model = model.split("/", 1)[1]

    cloud_model_routing = os.getenv("DEPLOYMENT_MODE", "oss").strip().lower() == "cloud"
    platform_relay = None
    if cloud_model_routing and not api_key:
        from packages.core.constants.models import CATALOG
        from packages.core.services.model_gateway import resolve_platform_model_relay

        relay_model = model or "openai/whisper-1"
        relay_model = next((item["id"] for item in CATALOG["stt"]
                            if item["id"] == relay_model or item["id"].endswith("/" + relay_model)), relay_model)
        platform_relay = await resolve_platform_model_relay("stt", relay_model)
        if platform_relay:
            api_key, base_url = platform_relay.api_key, platform_relay.base_url
            reported_model = relay_model
            model = relay_model.split("/", 1)[-1]
            use_chat_api = relay_model in _CHAT_AUDIO_MODELS


    if (
        require_timestamps
        and not platform_relay
        and str(reference_transcript or "").strip()
        and (
            api_key.startswith("sk-or-")
            or "openrouter.ai" in str(base_url or "").lower()
        )
    ):
        model = (
            os.getenv("OPENROUTER_AUDIO_TRANSCRIPTION_MODEL")
            or "google/gemini-3.1-flash-lite"
        ).strip()
        reported_model = model
        use_chat_api = True

    # Default model if still empty
    if not model:
        model = (
            "openai/whisper-1"
            if use_vercel_transcription
            else ("openai/gpt-4o-audio-preview" if use_chat_api else "whisper-1")
        )
        reported_model = model

    if not api_key:
        raise WhisperError(
            "Audio transcription is unavailable in self-hosted mode until a "
            "matching provider API key is saved for Speech-to-text."
        )

    if use_chat_api and require_timestamps and not str(reference_transcript or "").strip():
        raise WhisperTimestampError(
            "Measured subtitle alignment requires a timestamp-capable STT model; "
            "the selected chat-audio route needs the canonical transcript to return "
            "reference-aligned segment timestamps."
        )

    from packages.core.services.platform_model_relays import relay_http_options

    http_options = await relay_http_options(base_url) if platform_relay else {}
    is_openrouter = not platform_relay and (httpx.URL(base_url).host or "") == "openrouter.ai"
    if is_openrouter and not user_api_key and not require_timestamps and model == "openai/gpt-4o-audio-preview":
        # This legacy catalog default is no longer a valid OpenRouter model.
        # Preserve saved settings and native BYOK choices; only this managed
        # STT route uses the supported transcription model, billed by its ID.
        model = reported_model = "openai/whisper-1"
        use_chat_api = False

    if not use_chat_api and is_openrouter:
        if require_timestamps:
            raise WhisperTimestampError("OpenRouter STT does not provide measured timestamps.")
        canonical_model = reported_model or model
        if "/" not in canonical_model:
            canonical_model = f"openai/{canonical_model}"
        fmt = (filename.rsplit(".", 1)[-1] if "." in filename else "wav").lower()
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                begin_speech_provider_request()
                response = await client.post(
                    f"{base_url.rstrip('/')}/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={"model": canonical_model,
                          "input_audio": {"data": base64.b64encode(blob).decode("ascii"), "format": fmt},
                          **({"language": language} if language else {})},
                )
            if response.status_code >= 300:
                raise WhisperError(f"OpenRouter transcription failed ({response.status_code}). Check the STT model and gateway settings.")
            payload = response.json()
            usage = payload.get("usage") or {}
            seconds = float(usage.get("seconds") or 0)
            cost = usage.get("cost")
            cost = float(cost) if cost is not None else None
            if not math.isfinite(seconds) or seconds < 0 or (cost is not None and (not math.isfinite(cost) or cost < 0)):
                raise ValueError("Invalid transcription usage")
            return WhisperResult(text=str(payload.get("text") or "").strip(), duration_seconds=seconds,
                                 model=canonical_model, cost_usd=cost)
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise WhisperError("OpenRouter transcription failed. Check the speech-to-text settings and retry.") from exc

    if use_vercel_transcription:
        from packages.core.services.vercel_ai_gateway import vercel_gateway_post

        try:
            begin_speech_provider_request()
            payload = await vercel_gateway_post(
                api_key=api_key,
                base_url=base_url,
                model=reported_model or model,
                protocol="transcription",
                payload={
                    "audio": base64.b64encode(blob).decode("ascii"),
                    "mediaType": mime or "audio/webm",
                    **({"providerOptions": {"openai": {"timestampGranularities": ["word"]}}}
                       if word_timestamps else {}),
                },
                auth_method=vercel_auth_method,
                timeout=120.0,
            )
        except httpx.HTTPError as exc:
            logger.warning("Vercel transcription request failed: %s", exc)
            raise WhisperError(f"Transcription provider unreachable: {exc}") from exc
        except Exception as exc:
            logger.warning("Vercel transcription failed: %s", exc)
            raise WhisperError(str(exc)) from exc

        text = str(payload.get("text") or "").strip()
        raw_segments = payload.get("segments") or []
        segments = [
            {
                "start": float(segment.get("startSecond") or 0.0),
                "end": float(segment.get("endSecond") or 0.0),
                "text": str(segment.get("text") or "").strip(),
            }
            for segment in raw_segments
            if isinstance(segment, dict)
        ]
        duration = float(payload.get("durationInSeconds") or 0.0)
        if duration <= 0 and segments:
            duration = max(float(segment["end"]) for segment in segments)
        if duration <= 0:
            duration = _blob_duration_seconds(blob)
        if require_timestamps and not segments:
            raise WhisperTimestampError(
                "The selected Vercel transcription model did not return segment timestamps."
            )
        return WhisperResult(
            text=text,
            duration_seconds=duration,
            model=reported_model or model,
            segments=segments or None,
            words=[{"start": item["start"], "end": item["end"], "text": item["text"]} for item in segments]
            if word_timestamps and segments else None,
        )

    if use_chat_api:
        # OpenRouter path: send audio as base64 in a chat completion
        # using a model which accepts audio input parts.
        audio_b64 = base64.b64encode(blob).decode()
        # Map mime to format hint
        fmt = "wav"
        if "webm" in (mime or ""):
            fmt = "webm"
        elif "mp3" in (mime or "") or "mpeg" in (mime or ""):
            fmt = "mp3"
        elif "ogg" in (mime or ""):
            fmt = "ogg"

        prompt = "Transcribe the audio above. Return ONLY the transcript text, nothing else."
        if require_timestamps:
            prompt = (
                "The supplied audio was generated verbatim from the canonical transcript below. "
                "Return ordered, subtitle-ready segments as JSON. Copy every segment text verbatim "
                "from the canonical transcript, preserve the complete text and order, and measure "
                "each start/end time from the supplied audio. Use audible speech and pause boundaries; "
                "do not estimate timestamps from text length. Keep each segment short enough for at "
                "most two subtitle lines.\n\nCanonical transcript:\n"
                f"{str(reference_transcript or '').strip()}"
            )
        chat_body = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {
                                "data": audio_b64,
                                "format": fmt,
                            },
                        },
                        {
                            "type": "text",
                            "text": prompt,
                        },
                    ],
                }
            ],
        }
        if require_timestamps:
            chat_body["temperature"] = 0
            chat_body["top_p"] = 1
            chat_body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "timed_transcript",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "segments": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "start": {"type": "number"},
                                        "end": {"type": "number"},
                                        "text": {"type": "string"},
                                    },
                                    "required": ["start", "end", "text"],
                                    "additionalProperties": False,
                                },
                            }
                        },
                        "required": ["segments"],
                        "additionalProperties": False,
                    },
                },
            }

        try:
            async with httpx.AsyncClient(timeout=120.0, **http_options) as client:
                begin_speech_provider_request()
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=chat_body,
                )
        except httpx.HTTPError as exc:
            logger.warning("Audio chat transcription failed: %s", exc)
            raise WhisperError(f"Transcription provider unreachable: {exc}")

        if resp.status_code != 200:
            if platform_relay:
                raise WhisperError(f"Model relay transcription failed ({resp.status_code}). Check the relay configuration.")
            body = resp.text[:500]
            logger.warning("Audio chat API error %s: %s", resp.status_code, body)
            raise WhisperError(f"Audio transcription error {resp.status_code}: {body}")

        payload = resp.json()
        text = ""
        try:
            text = (payload.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        except Exception:
            pass
        if require_timestamps:
            return _reference_aligned_chat_result(
                content=text,
                reference_transcript=str(reference_transcript or "").strip(),
                model=reported_model or model,
            )
        # The chat API reports no duration; it is probed from the audio.
        duration = _blob_duration_seconds(blob)
        return WhisperResult(
            text=text,
            duration_seconds=duration,
            model=reported_model or model,
            usage=payload.get("usage") if isinstance(payload.get("usage"), dict) else None,
        )

    # Standard Whisper path: multipart file upload to /audio/transcriptions
    files = {"file": (filename or "audio.webm", blob, mime or "audio/webm")}
    current_openai_transcribe_models = {
        "gpt-4o-transcribe",
        "gpt-4o-mini-transcribe",
    }
    uses_json_only_transcription = model in current_openai_transcribe_models
    if require_timestamps and uses_json_only_transcription:
        raise WhisperTimestampError(
            f"{reported_model or model} does not provide segment timestamps. "
            "Choose OpenAI Whisper or Groq Whisper for measured subtitle alignment."
        )
    data: dict = {
        "model": model,
        "response_format": "json" if uses_json_only_transcription else "verbose_json",
    }
    if require_timestamps:
        data["timestamp_granularities[]"] = ["word", "segment"]
    if language:
        data["language"] = language
    if prompt and str(prompt).strip():
        data["prompt"] = str(prompt).strip()

    try:
        async with httpx.AsyncClient(timeout=120.0, **http_options) as client:
            begin_speech_provider_request()
            resp = await client.post(
                f"{base_url}/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                files=files,
                data=data,
            )
            if platform_relay and resp.status_code >= 300:
                raise WhisperError(f"Model relay transcription failed ({resp.status_code}). Check the relay configuration.")
    except httpx.HTTPError as exc:
        logger.warning("Whisper request failed: %s", exc)
        raise WhisperError(f"Transcription provider unreachable: {exc}")

    if resp.status_code != 200:
        body = resp.text[:500]
        logger.warning("Whisper API error %s: %s", resp.status_code, body)
        raise WhisperError(
            f"Whisper API error {resp.status_code}: {body}"
            if resp.status_code >= 500
            else f"Whisper rejected the audio: {body}"
        )

    payload = resp.json()
    text = (payload.get("text") or "").strip()
    duration = float(payload.get("duration") or 0.0)
    if duration <= 0:
        duration = _blob_duration_seconds(blob)

    # ``verbose_json`` includes a per-segment array with start/end timings.
    # Map it to a compact shape callers can turn into subtitle cues.
    segments: list[dict] | None = None
    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list):
        segments = []
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            seg_text = (seg.get("text") or "").strip()
            segments.append(
                {
                    "start": float(seg.get("start") or 0.0),
                    "end": float(seg.get("end") or 0.0),
                    "text": seg_text,
                    **{
                        key: float(seg[key])
                        for key in ("no_speech_prob", "avg_logprob")
                        if isinstance(seg.get(key), (int, float))
                    },
                }
            )

    words: list[dict] | None = None
    raw_words = payload.get("words")
    if isinstance(raw_words, list):
        words = []
        for word in raw_words:
            if not isinstance(word, dict):
                continue
            word_text = str(word.get("word") or word.get("text") or "").strip()
            words.append(
                {
                    "start": float(word.get("start") or 0.0),
                    "end": float(word.get("end") or 0.0),
                    "text": word_text,
                }
            )

    if require_timestamps and not segments:
        raise WhisperTimestampError(
            "The selected timestamp-capable STT route did not return segment timestamps."
        )

    return WhisperResult(
        text=text,
        duration_seconds=duration,
        model=reported_model or model,
        segments=segments,
        words=words,
    )


def _canonical_transcript_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(
        character
        for character in normalized
        if not character.isspace() and not unicodedata.category(character).startswith("P")
    )


def _reference_aligned_chat_result(
    *,
    content: str,
    reference_transcript: str,
    model: str,
) -> WhisperResult:
    raw = str(content or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise WhisperTimestampError(
            "The OpenRouter audio alignment route did not return valid timestamp JSON."
        ) from exc

    raw_segments = payload.get("segments") if isinstance(payload, dict) else None
    if not isinstance(raw_segments, list) or not raw_segments:
        raise WhisperTimestampError(
            "The OpenRouter audio alignment route returned no timestamp segments."
        )

    segments: list[dict] = []
    prior_end = 0.0
    for item in raw_segments:
        if not isinstance(item, dict):
            raise WhisperTimestampError(
                "The OpenRouter audio alignment route returned an invalid timestamp segment."
            )
        try:
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise WhisperTimestampError(
                "The OpenRouter audio alignment route returned an invalid timestamp segment."
            ) from exc
        segment_text = str(item.get("text") or "").strip()
        if not segment_text or start < 0 or end <= start or start < prior_end:
            raise WhisperTimestampError(
                "The OpenRouter audio alignment route returned non-monotonic timestamp segments."
            )
        segments.append(
            {
                "start": start,
                "end": end,
                "text": segment_text,
                "timing_source": "measured_openrouter_audio_segments",
            }
        )
        prior_end = end

    aligned_text = "".join(segment["text"] for segment in segments)
    if _canonical_transcript_text(aligned_text) != _canonical_transcript_text(reference_transcript):
        raise WhisperTimestampError(
            "The OpenRouter audio alignment segments do not match the canonical transcript."
        )
    return WhisperResult(
        text=reference_transcript,
        duration_seconds=prior_end,
        model=model,
        segments=segments,
    )


def _blob_duration_seconds(blob: bytes) -> float:
    """The audio's real length when the provider reports none.

    Probed from the bytes; only an unreadable blob falls back to a size guess,
    since bytes per second differ by an order of magnitude between formats.
    """
    import shutil
    import subprocess

    ffprobe = shutil.which("ffprobe")
    if ffprobe and blob:
        try:
            probed = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", "-i", "pipe:0"],
                input=blob, capture_output=True, timeout=20, check=False,
            )
            duration = float((probed.stdout or b"").decode().strip() or 0)
            if duration > 0:
                return duration
        except Exception:
            logger.debug("transcription audio probe failed", exc_info=True)
    return max(1.0, len(blob) / 4096)


def whisper_cost_usd(duration_seconds: float, model: str = "", usage: dict | None = None) -> float:
    """Convert audio duration to provider USD cost. Metering applies
    the standard margin when it charges the call.

    The model's official per-minute rate (curated, else the gateway catalog).
    Only a model nothing prices, which the platform never offers, falls back
    to the whisper-1 rate as a BYOK estimate.
    """
    from packages.core.services.model_pricing import (
        estimate_token_cost_usd,
        transcription_usd_per_minute,
    )

    if isinstance(usage, dict) and (usage.get("prompt_tokens") or usage.get("completion_tokens")):
        # Chat-audio models bill their audio and text tokens, not minutes.
        details = usage.get("prompt_tokens_details") or {}
        token_cost = estimate_token_cost_usd(
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
            model,
            audio_input_tokens=int((details if isinstance(details, dict) else {}).get("audio_tokens") or 0),
            require_price=True,
        )
        if token_cost is not None:
            return float(token_cost)
    per_minute = transcription_usd_per_minute(model)
    if per_minute is None:
        per_minute = _WHISPER_USD_PER_MINUTE
    return max(0.0, duration_seconds) / 60.0 * per_minute
