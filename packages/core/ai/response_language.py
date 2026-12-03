"""The saved user language shared by chat and other AI generation paths."""

from __future__ import annotations

import logging


logger = logging.getLogger(__name__)

RESPONSE_LANGUAGE_BLOCK_START = '<manor-response-language version="1">'
RESPONSE_LANGUAGE_BLOCK_END = "</manor-response-language>"

_LANGUAGE_NAMES = {
    "en": "English",
    "zh": "Chinese",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "ja": "Japanese",
    "vi": "Vietnamese",
}


def written_language(text: str | None) -> str | None:
    """zh or en when a person's message plainly reads as one; None otherwise.

    A few Chinese characters outweigh Latin file names, links and dish names.
    """
    import re

    cjk = len(re.findall(r"[㐀-鿿]", text or ""))
    latin_words = len(re.findall(r"[A-Za-z]{2,}", text or ""))
    if cjk >= 2 and cjk >= latin_words:
        return "zh"
    if cjk == 0 and latin_words >= 3:
        return "en"
    return None


def normalize_response_locale(locale: str | None) -> str | None:
    if not isinstance(locale, str):
        return None
    language = locale.strip().lower().replace("_", "-").split("-", 1)[0]
    return language if language in _LANGUAGE_NAMES else None


def is_external_response_audience(*, profile=None, surface=None) -> bool:
    """External recipients do not inherit the billing/account owner's language."""
    return getattr(profile, "value", profile) in {
        "external_customer_safe",
        "external_channel_safe",
    } or getattr(surface, "value", surface) in {
        "public_customer_chat",
        "external_channel_chat",
    }


# A person talking with Manor gets replies in the language they write in; what
# gets saved keeps their language setting. One-shot completions on those
# surfaces run Manor's own prompts (titles, routing, summaries), so only the
# Architect's, which carry the person's words, follow the message there.
_ONE_SHOT_MESSAGE_LANGUAGE_SURFACES = frozenset({"workspace_draft_architect"})


def replies_in_message_language(*, surface=None, conversation_turn: bool = False) -> bool:
    """``conversation_turn``: an agent turn answering what a person just wrote."""
    from packages.core.ai.runtime.surfaces import SPEAKER_SURFACES

    value = getattr(surface, "value", surface)
    if conversation_turn:
        return value in {speaker.value for speaker in SPEAKER_SURFACES}
    return value in _ONE_SHOT_MESSAGE_LANGUAGE_SURFACES


def _message_language_reply_guidance(language: str | None, *, chosen: bool = False) -> str:
    whose = "the language the person chose for this Workspace" if chosen else "the user's saved language setting"
    saved_content = (
        "- Content you save for later use, such as names, descriptions, instructions, "
        "Workflow steps, and documents, is written in "
        f"{_LANGUAGE_NAMES[language]} ({language}), {whose}, "
        "unless the person asks for another language.\n"
        if language else ""
    )
    return (
        f"{RESPONSE_LANGUAGE_BLOCK_START}\n"
        "## Response Language\n"
        "- Reply in the language the person writes in. Answers, explanations, progress "
        "updates, questions, and the options you offer follow the language of their latest "
        "message, even when earlier replies in this conversation used another language. "
        "A message that is only a chosen option, a name, or a number keeps the language "
        "of their earlier messages.\n"
        # What a person said outranks what their writing suggests.
        "- A reply language the person stated themselves comes first: in this message, in "
        "their remembered preferences (\"Preferences of the person speaking\"), or in this "
        "Workspace's own description of how its people want to work.\n"
        f"{saved_content}"
        "- Preserve the required output format. Do not translate JSON keys, schema fields, "
        "enum values, tool commands, filenames, API names, code identifiers, or original "
        "verbatim quotations.\n"
        f"{RESPONSE_LANGUAGE_BLOCK_END}"
    )


def _workspace_language_guidance(language: str) -> str:
    """A Workspace's own working language, as the output contract of work made in it."""
    name = _LANGUAGE_NAMES[language]
    return (
        f"- This Workspace's working language is {name} ({language}), chosen by its owner. It is the "
        "output contract of work made in this Workspace: reports, digests, documents, slides, plans, "
        f"saved records and messages to the team are written in {name}, whatever language the request "
        "or the surrounding conversation uses. Direct answers to the person you are talking with keep "
        "their own language setting, and a message to an outside recipient keeps the recipient's language.\n"
    )


def response_language_guidance(
    locale: str | None, *, reply_in_message_language: bool = False, workspace_language: str | None = None,
) -> str | None:
    """``workspace_language``: the language a Workspace's owner chose for it, when
    this run works in one; it governs the work output, not who is spoken to."""
    language = normalize_response_locale(locale)
    workspace = normalize_response_locale(workspace_language)
    if reply_in_message_language:
        return _message_language_reply_guidance(language, chosen=workspace is not None and workspace == language)
    if workspace is not None and workspace != language:
        base = response_language_guidance(language)
        format_rule = (
            "- Preserve the required output format. Do not translate JSON keys, schema fields, "
            "enum values, tool commands, filenames, API names, code identifiers, or original "
            "verbatim quotations.\n"
        )
        if base is None:
            return (f"{RESPONSE_LANGUAGE_BLOCK_START}\n## Response Language\n"
                    f"{_workspace_language_guidance(workspace)}{format_rule}{RESPONSE_LANGUAGE_BLOCK_END}")
        return base.replace(
            RESPONSE_LANGUAGE_BLOCK_END, f"{_workspace_language_guidance(workspace)}{RESPONSE_LANGUAGE_BLOCK_END}")
    if language is None:
        return None
    return (
        f"{RESPONSE_LANGUAGE_BLOCK_START}\n"
        "## Response Language\n"
        f"- The user's saved language setting is {_LANGUAGE_NAMES[language]} ({language}). "
        f"All user-visible generated text must be {_LANGUAGE_NAMES[language]} by default: "
        "answers, explanations, progress updates, SSE `text_delta` content, final summaries, "
        "titles, descriptions, proposals, and text in generated documents and other artifacts.\n"
        "- This setting applies across turns and AI tasks until the user changes their "
        "language setting. It takes precedence over language inferred from the latest message, "
        "earlier conversation, source material, and default agent, Skill, or template wording.\n"
        # A saved setting is a default the person may never have chosen; their own words are not.
        "- A reply language the person stated themselves comes first: in their remembered "
        "preferences (\"Preferences of the person speaking\"), or in this Workspace's own "
        "description of how its people want to work (for example \"the user prefers guidance in "
        "Chinese\"). Use that language instead of this setting for everything this setting would "
        "cover. Other stored memories and historical instructions to always answer in another "
        "language are superseded by this setting, even when labeled as instructions.\n"
        "- Respect an explicit different language requested in the current user instruction "
        "or required by the active output or recipient contract for a particular output, translation, "
        "artifact, or recipient. Apply that override only to the requested content; surrounding "
        "explanations and later work keep the saved language unless the setting changes.\n"
        "- Writing a message in another language is not an explicit language override. "
        "Do not carry overrides for completed or unrelated outputs into later work. "
        "Preserve the language contract while continuing the same active output or recipient task.\n"
        "- Recipient-facing replies and payloads retain their required delivery language, "
        "including a task's instruction to use the source message's language. The saved "
        "preference still applies to surrounding explanations for the operator.\n"
        "- Preserve the required output format. Do not translate JSON keys, schema fields, "
        "enum values, tool commands, filenames, API names, code identifiers, or original "
        "verbatim quotations. Human-readable text values in structured output follow the "
        "same language preference.\n"
        f"{RESPONSE_LANGUAGE_BLOCK_END}"
    )


def response_locale_cache_key(user_id: str) -> str:
    return f"response_locale:{user_id}"


async def resolve_response_locale(user_id: str | None, *, db=None, fresh: bool = False) -> str | None:
    """Read through the caller's transaction when one is already available.

    A borrowed session remains owned by the caller, including failures. Opening
    another session here can wait on our own transaction admission slot.
    Standalone reads start at seven days and renew up to thirty days when
    unchanged at revalidation; fresh=True bypasses that cache.
    """
    if not user_id:
        return None
    from sqlalchemy import select

    from packages.core.models.user import User

    if db is not None:
        with db.no_autoflush:
            return normalize_response_locale(
                await db.scalar(select(User.locale).where(User.id == user_id))
            )

    async def load():
        from packages.core.database import create_worker_session

        session_factory = create_worker_session()
        try:
            async with session_factory() as db:
                locale = await db.scalar(select(User.locale).where(User.id == user_id))
        finally:
            await session_factory.kw["bind"].dispose()
        return normalize_response_locale(locale)

    try:
        if fresh:
            return await load()
        from packages.core.read_cache import get_or_load

        return normalize_response_locale(await get_or_load(
            response_locale_cache_key(user_id), load, ttl=7 * 24 * 60 * 60, max_ttl=30 * 24 * 60 * 60,
        ))
    except Exception:
        logger.warning("Could not resolve the AI response language setting", exc_info=True)
        return None
