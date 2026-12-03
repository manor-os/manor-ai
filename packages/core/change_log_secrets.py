"""Keep credentials out of the change log.

A value under a credential's name, or a credential inside a text, is replaced
by a fixed marker, so a row still says that something is set there. A side
with a marker cannot be written back (``contains_hidden``).
"""
from __future__ import annotations

import json
import re
from typing import Any

from packages.core.services.sensitive_data import is_sensitive_key, redact_sensitive_text

HIDDEN_KEY = "_hidden"
#: Stands for a credential in a logged value.
HIDDEN = {HIDDEN_KEY: "credential"}
#: Stands for a credential inside a longer logged text.
HIDDEN_TEXT = "[credential-not-kept]"
#: What a credential pseudo-field holds: that it changed, never its value.
CREDENTIAL_UPDATED = "updated"

# Credential names beyond the shared exact set. Suffixes are singular on
# purpose: ``max_tokens`` and ``token_count`` are ordinary settings.
_SENSITIVE_SUFFIXES = (
    "_token", "_secret", "_api_key", "_apikey", "_private_key", "_access_key",
    "password", "passwd", "passphrase",
)
_SENSITIVE_NAMES = frozenset({"env_var_values", "session_state_ref"})
_NOT_CREDENTIALS = frozenset({"page_token", "next_page_token", "continuation_token", "stop_token"})
_HEADER_NAME = re.compile(r"auth(?!or)|token|secret|password|cookie|signature|api_?key|subscription_key|access_key")
_HEADER_FIELDS = frozenset({"headers", "header_parameters"})
_SCHEMA_FIELDS = frozenset({"input_schema", "output_schema", "state_schema"})
_SCHEMA_TYPES = frozenset({"string", "number", "integer", "boolean", "object", "array", "null"})
_SCHEMA_PROPERTY_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions"})
_SCHEMA_LITERALS = frozenset({"default", "const", "enum", "example", "examples"})
_PAIR_NAMES = ("name", "key", "header", "field", "variable")
_PAIR_VALUES = frozenset({"value", "default", "default_value"})
# ``Bearer {{crm_token}}`` names where the value comes from; it is not the value.
_TEMPLATE = r"\{\{\s*[A-Za-z_][\w.]*\s*\}\}"
_TEMPLATES = re.compile(_TEMPLATE)
_TEMPLATE_ONLY = re.compile(rf"(?:(?:bearer|basic|token)\s+)?{_TEMPLATE}", re.IGNORECASE)
_MASKED_TEMPLATE = re.compile(r",\x00(\d+)\x00,")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_URL_USERINFO = re.compile(r"(?<=://)[^/\s@\"'<>{}]*:[^/\s@\"'<>{}]+(?=@)")


def _normalized(name: Any) -> str:
    return _CAMEL_BOUNDARY.sub("_", str(name or "").strip()).lower().replace("-", "_")


def _credential_name(name: Any, *, header: bool = False) -> bool:
    normalized = _normalized(name)
    if not normalized or normalized in _NOT_CREDENTIALS:
        return False
    return (
        is_sensitive_key(normalized) or normalized in _SENSITIVE_NAMES
        or normalized.endswith(_SENSITIVE_SUFFIXES)
        or (header and bool(_HEADER_NAME.search(normalized)))
    )


def _holds_nothing(value: Any) -> bool:
    """Not a credential whatever its name: empty, a flag, the pseudo-field
    mark or a template reference."""
    if value is None or isinstance(value, bool) or value in ("", [], {}):
        return True
    return isinstance(value, str) and (
        value == CREDENTIAL_UPDATED or bool(_TEMPLATE_ONLY.fullmatch(value.strip()))
    )


def _schema_declaration(value: Any) -> bool:
    return (isinstance(value, str) and value in _SCHEMA_TYPES) or (
        isinstance(value, dict)
        and any(key in value for key in ("type", "$ref", "anyOf", "oneOf", "allOf", "description"))
    )


def hide_credentials_in_text(value: str) -> str:
    stripped = value.strip()
    if stripped[:1] in ("{", "["):
        # A request body kept as text is checked by its names too.
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            cleaned = _hide(parsed, HIDDEN_TEXT)
            if cleaned != parsed:
                return json.dumps(cleaned, ensure_ascii=False)
    templates: list[str] = []

    def mask(match: re.Match[str]) -> str:
        templates.append(match.group(0))
        return f",\x00{len(templates) - 1}\x00,"

    text = redact_sensitive_text(_TEMPLATES.sub(mask, value), replacement=HIDDEN_TEXT) or ""
    text = _MASKED_TEMPLATE.sub(lambda match: templates[int(match.group(1))], text)
    return _URL_USERINFO.sub(HIDDEN_TEXT, text)


def _hide(value: Any, marker: Any, *, headers: bool = False, schema: bool = False) -> Any:
    if isinstance(value, str):
        return hide_credentials_in_text(value)
    if isinstance(value, list):
        return [_hide(item, marker, headers=headers, schema=schema) for item in value]
    if not isinstance(value, dict):
        return value
    named = any(
        isinstance(value.get(key), str) and _credential_name(value[key], header=headers)
        for key in _PAIR_NAMES
    )
    out: dict[str, Any] = {}
    for key, item in value.items():
        carries = _credential_name(key, header=headers) or (named and key in _PAIR_VALUES)
        if carries and schema and _schema_declaration(item):
            # A declared field *called* api_key; only an example value is one.
            out[key] = {
                part: marker if part in _SCHEMA_LITERALS and not _holds_nothing(detail)
                else _hide(detail, marker, schema=True)
                for part, detail in item.items()
            } if isinstance(item, dict) else item
        elif carries and not _holds_nothing(item):
            out[key] = marker
        else:
            out[key] = _hide(
                item, marker,
                headers=_normalized(key) in _HEADER_FIELDS,
                schema=schema or key in _SCHEMA_FIELDS or (key in _SCHEMA_PROPERTY_MAPS and isinstance(item, dict)),
            )
    return out


def hide_credentials(value: Any) -> Any:
    """``value`` (JSON) with every credential in it replaced by a marker."""
    return _hide(value, HIDDEN)


def contains_hidden(side: Any) -> bool:
    """A credential was left out of this side: it cannot be written back."""
    if isinstance(side, str):
        return HIDDEN_TEXT in side
    if isinstance(side, list):
        return any(contains_hidden(item) for item in side)
    if isinstance(side, dict):
        return HIDDEN_KEY in side or any(contains_hidden(item) for item in side.values())
    return False
