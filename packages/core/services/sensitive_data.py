"""Helpers for redacting credentials before data leaves trusted runtime paths."""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

REDACTED = "<redacted>"

_APPROVAL_CREDENTIAL_KEYS = {"approval_token", "approvaltoken"}
_APPROVAL_CREDENTIAL_TEXT_RE = re.compile(
    r"(?i)(['\"]?approval(?:[_-]?token)['\"]?\s*[:=]\s*['\"]?)"
    r"([^'\"\s,}&;]+)"
)

_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "x_api_key",
    "xapikey",
    "llm_api_key",
    "llm_provider_keys",
    "llm_custom_endpoints",
    "_resolved_api_key",
    "new_api_key",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "api_token",
    "bearer_token",
    "secret_token",
    "token",
    "authorization",
    "proxy_authorization",
    "auth_header",
    "client_secret",
    "oauth_client_secret",
    "app_secret",
    "signing_secret",
    "webhook_secret",
    "secret_key",
    "secret",
    "private_key",
    "cookie",
    "cookies",
    "set_cookie",
    "session_cookie",
    "key_hash",
    "password",
    "password_hash",
    "credential",
    "credentials",
    "credential_ref",
    "encrypted_credentials",
    "encrypted_blob",
    "totp_secret",
}

_SECRET_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?is)-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----.*?"
            r"-----END (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
        ),
        REDACTED,
    ),
    (
        re.compile(
            r"(?i)(proxy[-_]authorization\s*[:=]\s*)"
            r"(?:(?:bearer|basic|token)\s+)?([^\s,;]+)"
        ),
        r"\1" + REDACTED,
    ),
    (
        re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([A-Za-z0-9._~+/=-]{8,})"),
        r"\1" + REDACTED,
    ),
    (
        re.compile(
            r"(?i)(authorization\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?([^\s,;]+)"
        ),
        r"\1" + REDACTED,
    ),
    (
        re.compile(r"(?i)(x[-_]?api[-_]?key\s*[:=]\s*)([^\s,;]+)"),
        r"\1" + REDACTED,
    ),
    (
        re.compile(
            r"""(?i)(['"]?(?:password|client_secret)['"]?\s*[:=]\s*['"]?)"""
            r"""([^'"\s,}&;]+)"""
        ),
        r"\1" + REDACTED,
    ),
    (
        re.compile(r"(?i)((?:set[-_])?cookie\s*[:=]\s*)([^\r\n]+)"),
        r"\1" + REDACTED,
    ),
    (
        re.compile(r"(?i)(bearer\s+)(sk-[A-Za-z0-9._-]{6,}|[A-Za-z0-9._~+/=-]{16,})"),
        r"\1" + REDACTED,
    ),
    (
        re.compile(
            r"(?i)(['\"]?(?:llm_)?api_key['\"]?\s*[:=]\s*['\"]?)([^'\"\s,}&]{6,})"
        ),
        r"\1" + REDACTED,
    ),
    (
        re.compile(r"(?i)(['\"]?_resolved_api_key['\"]?\s*[:=]\s*['\"]?)([^'\"\s,}&]{6,})"),
        r"\1" + REDACTED,
    ),
    (
        re.compile(r"(?i)([?&](?:api_key|access_token|refresh_token|token|secret)=)([^&#\s]+)"),
        r"\1" + REDACTED,
    ),
    (
        re.compile(r"\b(sk-(?:or|ant|proj|live|test)?-?[A-Za-z0-9._-]{8,})\b"),
        REDACTED,
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])(?:sk_(?:test|live)_|whsec_)[A-Za-z0-9_]+"),
        REDACTED,
    ),
    (
        re.compile(r"\b(ark-[A-Za-z0-9._-]{8,})\b"),
        REDACTED,
    ),
)

# Look ahead so an ordinary dotted prefix cannot swallow a token's header.
_JWT_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?=(([A-Za-z0-9_-]+)\."
    r"[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*)?))"
)


def _redact_jwt_text(text: str, replacement: str) -> str:
    """Recognize an unverified JOSE header for redaction, never authentication."""
    parts, end = [], 0
    for match in _JWT_TEXT_RE.finditer(text):
        if match.start() < end:
            continue
        encoded = match.group(2)
        try:
            header = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        except (ValueError, RecursionError):
            continue
        if not isinstance(header, dict) or not isinstance(header.get("alg"), str):
            continue
        segments = match.group(1).split(".")
        # JWE has five segments; signed JWTs have three. Leave adjacent text alone.
        count = 5 if "enc" in header and len(segments) == 5 else 3
        token = ".".join(segments[:count])
        parts.extend((text[end:match.start()], replacement))
        end = match.start() + len(token)
    parts.append(text[end:])
    return "".join(parts)


def is_sensitive_key(key: object) -> bool:
    """Return true when a field name is an explicit credential field.

    Keep this exact-schema based rather than substring based. A broad
    keyword matcher would incorrectly redact ordinary fields like
    ``token_count`` or ``secretary_note``.
    """
    normalized = str(key or "").strip().lower().replace("-", "_")
    return normalized in _SENSITIVE_KEYS


def redact_sensitive_text(text: str | None, *, replacement: str = REDACTED) -> str | None:
    """Redact common secret shapes inside free-form text."""
    if text is None:
        return None
    redacted = str(text)
    for pattern, repl in _SECRET_TEXT_PATTERNS:
        redacted = pattern.sub(repl.replace(REDACTED, replacement), redacted)
    return _redact_jwt_text(redacted, replacement)


# ── Whole payloads kept as a record ──
#
# The helpers above also clean text people read and data Manor exports, so
# they match little. A record of everything a run sent and received needs a
# wider net; these are for those only.

_KEY_WORDS_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_COMPACT_CREDENTIAL_KEYS = {key.replace("_", "") for key in _SENSITIVE_KEYS} | {
    "passwd", "passphrase", "pwd", "oauthtoken", "xamzsignature", "xgoogsignature",
}
_CREDENTIAL_KEY_ENDINGS = tuple(f"_{ending}" for ending in (
    "access_token", "refresh_token", "id_token", "auth_token", "api_token", "bearer_token", "bot_token",
    "oauth_token", "session_token", "security_token", "api_key", "secret_key", "private_key", "access_key", "access_key_id",
    "signing_key", "encryption_key", "client_secret", "app_secret", "api_secret", "consumer_secret",
    "shared_secret", "jwt_secret", "signing_secret", "webhook_secret", "password", "passwd", "passphrase",
    "credential", "credentials",
))
_QUERY_CREDENTIALS = {"key", "sig", "signature"}

_PRIVATE_KEY_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PRIVATE_KEY_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PRIVATE_KEY_BODY_RE = re.compile(r"[A-Za-z0-9+/=\s\\:,-]*")
# Quotes may be escaped: JSON inside a JSON string, at any depth.
_QUOTED_KEY_RE = re.compile(
    r"""(?P<quote>\\{0,8}["'])(?P<key>[A-Za-z0-9_.-]{2,80})(?P=quote)\s{0,20}[:=]>?\s{0,20}"""
)
_OPEN_QUOTE_RE = re.compile(r"""[bBrRuU]?(\\{0,8})(["'])""")
_QUOTE_OR_LINE_RE = re.compile(r"""(\\*)(["'])|[\r\n]""")
_BRACKET_RE = re.compile(r"[\[\]{}]")
_BARE_VALUE_RE = re.compile(r"""[^\s,}\]"']*""")
_NO_VALUE = {"", "true", "false", "null", "none", "undefined", REDACTED}
_QUERY_RE = re.compile(
    r"""(?i)((?:[?&]|&amp;|\\u0026|%3F|%26)([a-z0-9_.-]{1,60})(?:=|%3D))([^&#\s"'<>\\|]+)"""
)
_ASSIGNED_RE = re.compile(
    r"""(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]{3,80})(\s{0,3}[:=]\s{0,3}["']?)(?=\S{0,200}[0-9])([A-Za-z0-9._~+/=-]{8,})"""
)
_CREDENTIAL_SHAPES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"""(?<=://)([^\s/:@"'<>]{0,128}:)[^\s/@"'<>]{1,256}(?=@)"""), r"\1" + REDACTED),
    (re.compile(r"(?i)\b(bearer(?:\s{1,3}|%20|\+))(?=\S{0,300}[0-9])[A-Za-z0-9._~+/=-]{8,}"), r"\1" + REDACTED),
    (re.compile(r"(?i)\b(basic\s{1,3})(?=\S{0,300}[0-9=])[A-Za-z0-9+/]{12,}={0,2}"), r"\1" + REDACTED),
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:"
            r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|glpat-[A-Za-z0-9_-]{16,}"
            r"|xox[a-z]-[A-Za-z0-9-]{8,}|xapp-[A-Za-z0-9-]{16,}"
            r"|AIza[A-Za-z0-9_-]{30,}|ya29\.[A-Za-z0-9_-]{16,}|1//0[A-Za-z0-9_-]{30,}"
            r"|(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"
            r"|rk_(?:live|test)_[A-Za-z0-9]{8,}|shp(?:at|ca|pa|ss)_[A-Fa-f0-9]{24,}"
            r"|npm_[A-Za-z0-9]{30,}|hf_[A-Za-z0-9]{30,}|gsk_[A-Za-z0-9]{20,}|xai-[A-Za-z0-9]{20,}"
            r"|hv[sbr]\.[A-Za-z0-9_-]{20,}|dop_v1_[a-f0-9]{32,}|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
            r")"
        ),
        REDACTED,
    ),
)


def is_credential_key(key: object) -> bool:
    """``is_sensitive_key`` in any spelling (``accessToken``, ``X-Api-Key``) and with a prefix (``DB_PASSWORD``)."""
    words = [word.lower() for word in _KEY_WORDS_RE.findall(str(key or ""))]
    return "".join(words) in _COMPACT_CREDENTIAL_KEYS or f"_{'_'.join(words)}".endswith(_CREDENTIAL_KEY_ENDINGS)


def _redact_private_key_blocks(text: str) -> str:
    """Whole blocks, and what is there of one that was cut off."""
    parts, at, closes = [], 0, True
    for begin in _PRIVATE_KEY_BEGIN_RE.finditer(text):
        if begin.start() < at:
            continue
        close = _PRIVATE_KEY_END_RE.search(text, begin.end()) if closes else None
        closes = close is not None  # no later block closes either
        parts += (text[at:begin.start()], REDACTED)
        at = close.end() if close else _PRIVATE_KEY_BODY_RE.match(text, begin.end()).end()
    return "".join((*parts, text[at:]))


def _quoted_end(text: str, start: int, depth: int, quote: str) -> int:
    """Where the string that opened with ``depth`` backslashes and ``quote`` ends; its line's end if it was cut off."""
    for match in _QUOTE_OR_LINE_RE.finditer(text, start):
        if match.group(2) is None:
            return match.start()
        escapes = len(match.group(1))
        if match.group(2) != quote or escapes > depth and (depth or escapes % 2):
            continue
        return match.start(2) if not depth else match.start()
    return len(text)


def _bracket_end(text: str, start: int) -> int:
    depth = 0
    for match in _BRACKET_RE.finditer(text, start):
        depth += 1 if match.group() in "[{" else -1
        if depth == 0:
            return match.end()
    return len(text)


def _redact_quoted_pairs(text: str) -> str:
    """``"accessToken": "…"`` in text that is not JSON as a whole: prefixed, fenced, cut off, or nested in a string."""
    parts, at = [], 0
    for match in _QUOTED_KEY_RE.finditer(text):
        if match.start() < at or not is_credential_key(match.group("key")):
            continue
        start = match.end()
        opened = _OPEN_QUOTE_RE.match(text, start)
        if opened:
            start = opened.end()
            end = _quoted_end(text, start, len(opened.group(1)), opened.group(2))
        elif text[start:start + 1] in ("[", "{"):
            end = _bracket_end(text, start)
        else:
            end = _BARE_VALUE_RE.match(text, start).end()
        if text[start:end].lower() in _NO_VALUE:
            continue
        parts += (text[at:start], REDACTED)
        at = end
    return "".join((*parts, text[at:]))


def redact_credential_text(text: str) -> str:
    """``redact_sensitive_text`` plus quoted pairs, URL credentials, assignments, and known token shapes."""

    def query(match: re.Match[str]) -> str:
        name = match.group(2)
        secret = name.lower() in _QUERY_CREDENTIALS or is_credential_key(name)
        return match.group(1) + REDACTED if secret else match.group()

    def assigned(match: re.Match[str]) -> str:
        return match.group(1) + match.group(2) + REDACTED if is_credential_key(match.group(1)) else match.group()

    redacted = _redact_quoted_pairs(_redact_private_key_blocks(text))
    redacted = _ASSIGNED_RE.sub(assigned, _QUERY_RE.sub(query, redacted))
    for pattern, replacement in _CREDENTIAL_SHAPES:
        redacted = pattern.sub(replacement, redacted)
    return redact_sensitive_text(redacted) or ""


def _is_approval_credential_key(key: object) -> bool:
    normalized = str(key or "").strip().lower().replace("-", "_")
    return normalized in _APPROVAL_CREDENTIAL_KEYS


def _strip_approval_credentials(value: Any) -> Any:
    if isinstance(value, str):
        return _APPROVAL_CREDENTIAL_TEXT_RE.sub(
            rf"\1{REDACTED}",
            value,
        )
    if isinstance(value, Mapping):
        return {
            key: _strip_approval_credentials(item)
            for key, item in value.items()
            if not _is_approval_credential_key(key)
        }
    if isinstance(value, tuple):
        return tuple(_strip_approval_credentials(item) for item in value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_strip_approval_credentials(item) for item in value]
    return value


def sanitize_approval_credentials(value: Any) -> Any:
    """Remove one-time approval credentials from a public or replay projection.

    Manor's public HITL request id also uses ``approval_token`` in its own
    event envelope, so callers apply this narrower sanitizer only to tool
    arguments/results, never to the whole approval event.
    """

    if not isinstance(value, str):
        return _strip_approval_credentials(value)
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return _APPROVAL_CREDENTIAL_TEXT_RE.sub(
            rf"\1{REDACTED}",
            value,
        )
    sanitized = _strip_approval_credentials(parsed)
    if sanitized == parsed:
        return _APPROVAL_CREDENTIAL_TEXT_RE.sub(
            rf"\1{REDACTED}",
            value,
        )
    return json.dumps(sanitized, ensure_ascii=False)


def sanitize_sensitive_payload(
    value: Any,
    *,
    replacement: str = REDACTED,
    max_depth: int = 12,
    _depth: int = 0,
) -> Any:
    """Recursively redact credential-shaped fields while preserving structure."""
    if _depth > max_depth:
        return replacement
    if isinstance(value, str):
        return redact_sensitive_text(value, replacement=replacement)
    if isinstance(value, bytes):
        return value
    if isinstance(value, Mapping):
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            if is_sensitive_key(key):
                sanitized[key] = replacement
            else:
                sanitized[key] = sanitize_sensitive_payload(
                    item,
                    replacement=replacement,
                    max_depth=max_depth,
                    _depth=_depth + 1,
                )
        return sanitized
    if isinstance(value, tuple):
        return tuple(
            sanitize_sensitive_payload(
                item,
                replacement=replacement,
                max_depth=max_depth,
                _depth=_depth + 1,
            )
            for item in value
        )
    if isinstance(value, set):
        return {
            sanitize_sensitive_payload(
                item,
                replacement=replacement,
                max_depth=max_depth,
                _depth=_depth + 1,
            )
            for item in value
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            sanitize_sensitive_payload(
                item,
                replacement=replacement,
                max_depth=max_depth,
                _depth=_depth + 1,
            )
            for item in value
        ]
    return value
