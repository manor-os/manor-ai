from __future__ import annotations

import re

_CHROME_SKILL_SLUGS = {"chrome"}
_LOCAL_CODING_ENTRYPOINT_SLUGS = {
    "local-coding-operations",
    "platform-development",
}
# Bare product names live here only for provider disambiguation after coding
# intent is already confirmed. They must not be treated as intent by themselves.
_LOCAL_CODING_PROVIDERS: dict[str, tuple[str, ...]] = {
    "codex_cli": ("codex cli", "codex_cli", "codex", "openai codex"),
    "claude_code": ("claude code", "claude_code", "claude cli"),
    "gemini_cli": ("gemini cli", "gemini_cli"),
    "aider": ("aider",),
    "cursor": ("cursor", "cursor cli"),
    "continue_cli": ("continue cli", "continue_cli", "continue.dev"),
}
_GENERIC_CODING_CLI_PHRASES = ("coding cli", "code cli", "编程cli", "编程 cli")
_LOCAL_CODING_ACTION_TERMS = (
    "edit", "append", "modify", "change", "review", "refactor", "fix", "test",
    "写入", "追加", "加上", "修改", "改", "编辑", "审查", "评审", "重构", "修复", "测试",
)
_LOCAL_CODING_LOCALITY_TERMS = ("项目目录", "代码仓库")


def _first_hint_segment(term: str) -> str:
    parts = re.split(r"[\s_]+", term.strip())
    return parts[0] if parts else term


def _compact_hint(term: str) -> str:
    return re.sub(r"[\s_]+", "", term)


def _localized_hint_variants(term: str) -> tuple[str, ...]:
    first = _first_hint_segment(term)
    compact = _compact_hint(term)
    ordered = (
        f"本地{first}",
        f"本地 {first}",
        f"本地{compact}",
        f"本地 {term}",
    )
    return tuple(dict.fromkeys(item.lower() for item in ordered if item.strip()))


def _build_local_coding_provider_hints() -> dict[str, tuple[str, ...]]:
    hints: dict[str, tuple[str, ...]] = {}
    for provider, terms in _LOCAL_CODING_PROVIDERS.items():
        ordered: list[str] = []
        seen: set[str] = set()
        for term in terms:
            for item in (term.lower(), *_localized_hint_variants(term)):
                if item and item not in seen:
                    seen.add(item)
                    ordered.append(item)
        hints[provider] = tuple(ordered)
    return hints


def _is_local_coding_cli_phrase(term: str) -> bool:
    lowered = term.lower()
    if any(marker in lowered for marker in ("cli", "coding", "编程", "本地")):
        return True
    return bool(re.search(r"(?<![a-z0-9])code(?![a-z0-9])", lowered))


def _build_local_coding_cli_phrases() -> tuple[str, ...]:
    ordered: list[str] = []
    seen: set[str] = set()
    for term in (
        *_GENERIC_CODING_CLI_PHRASES,
        *(
            hint
            for hints in _LOCAL_CODING_PROVIDER_HINTS.values()
            for hint in hints
        ),
    ):
        value = term.lower()
        if not value or value in seen or not _is_local_coding_cli_phrase(value):
            continue
        seen.add(value)
        ordered.append(value)
    return tuple(ordered)


_LOCAL_CODING_PROVIDER_HINTS = _build_local_coding_provider_hints()
_LOCAL_CODING_CLI_PHRASES = _build_local_coding_cli_phrases()
_LOCAL_CODING_PATH_RE = re.compile(
    r"(?:~/|(?:^|[\s(\"'`])/(?:[a-z0-9_.-]+/)+[a-z0-9_.-]+|"
    r"downloads/|desktop/|documents/|(?:\./|\.\./)|[a-z]:[\\/])",
    re.IGNORECASE,
)
_REMOTE_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_KNOWLEDGE_PATH_RE = re.compile(r"\bknowledge(?:[/\\][^\s]*)?", re.IGNORECASE)
_LOCAL_CODE_FILE_RE = re.compile(
    r"\.(?:md|go|py|js|jsx|ts|tsx|json|yaml|yml|toml|rs|java|kt|swift|rb|php|"
    r"c|cc|cpp|h|hpp|css|scss|html|vue|svelte|sql|sh)\b",
    re.IGNORECASE,
)
_RUNTIME_APPROVAL_APPROVED_PREFIX = "[Runtime approval approved]"


def runtime_approval_resume_intent(text: str | None) -> bool:
    return bool(text and text.strip().startswith(_RUNTIME_APPROVAL_APPROVED_PREFIX))


def _skill_variants(slug: str | None, name: str | None = None) -> set[str]:
    values = {str(v).strip().lower() for v in (slug, name) if str(v or "").strip()}
    variants = set(values)
    for value in values:
        variants.add(value.replace("_", "-"))
        variants.add(value.replace("-", "_"))
        variants.add(value.replace(" ", "-"))
        variants.add(value.replace(" ", "_"))
    return variants


def _provider_mcp_skill_slugs(provider: str) -> set[str]:
    tokens = [part for part in re.split(r"[_-]+", provider) if part]
    if not tokens:
        return set()
    full = "-".join(tokens)
    base_tokens = tokens[:-1] if tokens[-1] == "cli" else tokens
    base = "-".join(base_tokens)
    raw = {f"mcp-{full}"}
    if base != full:
        raw.add(f"mcp-{base}")
    else:
        raw.add(f"mcp-{full}-cli")
    variants: set[str] = set()
    for item in raw:
        variants.update(_skill_variants(item))
    return variants


_LOCAL_CODING_ENTRYPOINT_VARIANTS = frozenset().union(
    *(_skill_variants(slug) for slug in _LOCAL_CODING_ENTRYPOINT_SLUGS)
)
_LOCAL_CODING_SKILL_VARIANTS = frozenset(_LOCAL_CODING_ENTRYPOINT_VARIANTS).union(
    *(_provider_mcp_skill_slugs(provider) for provider in _LOCAL_CODING_PROVIDERS)
)


def is_local_coding_skill(slug: str | None, name: str | None = None) -> bool:
    return bool(_skill_variants(slug, name).intersection(_LOCAL_CODING_SKILL_VARIANTS))


def is_local_coding_provider_key(key: str | None) -> bool:
    value = str(key or "").strip().lower()
    if not value:
        return False
    if value in _LOCAL_CODING_PROVIDERS:
        return True
    if value.endswith("_cli") and value[:-4] in _LOCAL_CODING_PROVIDERS:
        return True
    return f"{value}_cli" in _LOCAL_CODING_PROVIDERS


def is_chrome_skill(slug: str | None, name: str | None = None) -> bool:
    return bool(_skill_variants(slug, name).intersection(_CHROME_SKILL_SLUGS))


def local_coding_cli_intent(text: str | None) -> bool:
    if not text or runtime_approval_resume_intent(text):
        return False
    lowered = text.lower()
    if any(phrase in lowered for phrase in _LOCAL_CODING_CLI_PHRASES):
        return True
    has_action = any(term in lowered for term in _LOCAL_CODING_ACTION_TERMS)
    if not has_action:
        return False
    has_local_hint = (
        "本地" in lowered
        or "local" in lowered
        or any(term in lowered for term in _LOCAL_CODING_LOCALITY_TERMS)
    )
    path_candidate = _REMOTE_URL_RE.sub(" ", lowered)
    path_candidate = _KNOWLEDGE_PATH_RE.sub(" ", path_candidate)
    has_path = bool(_LOCAL_CODING_PATH_RE.search(path_candidate))
    has_code_file = bool(_LOCAL_CODE_FILE_RE.search(text))
    return (has_local_hint or has_path) and (has_code_file or has_path)


def skill_slug_and_name(skill) -> tuple[str, str]:
    slug = str(getattr(skill, "slug", "") or getattr(skill, "name", "") or "")
    name = str(
        getattr(skill, "name", "")
        or getattr(skill, "display_name", "")
        or getattr(skill, "slug", "")
        or ""
    )
    display = str(getattr(skill, "display_name", "") or "")
    return slug, display or name
