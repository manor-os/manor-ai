"""The language a Workspace is written in and works in.

A person's account has a language setting, and what an AI saves or produces
for them follows it. A Workspace built from a brief written in another
language is the one place the two can disagree: the person is asked once,
before anything is written, and what they pick is the Workspace's language --
for the names and pages the Architect writes, and for the work its Agents
produce afterwards. Without that choice a Workspace has no language of its
own and keeps following each person's setting.

It is the language things are written in, not the one they are shown in:
each viewer still reads a Workspace's pages in their own language (see
``viewer_language``).
"""
from __future__ import annotations

from typing import Any

# Draft fields. ``language`` is the decided language; its source says who
# decided: ``setting`` (the account's, nothing to ask), ``asked`` (the person
# picked an option) or ``stated`` (they said it in their own words).
LANGUAGE_FIELD = "language"
LANGUAGE_SOURCE_FIELD = "_language_source"
# Set once the question was put: the option labels and the language each means.
LANGUAGE_ASKED_FIELD = "_language_asked"
SOURCE_SETTING = "setting"
SOURCE_ASKED = "asked"
SOURCE_STATED = "stated"

# Workspace.settings key: only a language the person chose is kept there.
WORKSPACE_LANGUAGE_SETTING = "language"

NATIVE_NAMES = {
    "en": "English", "zh": "中文", "ja": "日本語", "es": "Español", "fr": "Français", "de": "Deutsch",
    "vi": "Tiếng Việt",
}


def language_code(value: Any) -> str | None:
    """``value`` as a supported language code, or ``None``."""
    from packages.core.ai.response_language import normalize_response_locale

    return normalize_response_locale(value if isinstance(value, str) else None)


def native_name(code: str | None) -> str:
    return NATIVE_NAMES.get(code or "", code or "")


def decide(fields: dict[str, Any], language: str, source: str) -> None:
    fields[LANGUAGE_FIELD] = language
    fields[LANGUAGE_SOURCE_FIELD] = source


def chosen_language(fields: dict[str, Any]) -> str | None:
    """The language the person chose for this Workspace, when they chose one."""
    if fields.get(LANGUAGE_SOURCE_FIELD) not in {SOURCE_ASKED, SOURCE_STATED}:
        return None
    return language_code(fields.get(LANGUAGE_FIELD))


def answered_language(fields: dict[str, Any], answer: str) -> str | None:
    """The language ``answer`` picks among the options that were offered."""
    asked = fields.get(LANGUAGE_ASKED_FIELD)
    options = asked.get("options") if isinstance(asked, dict) else None
    if not isinstance(options, dict):
        return None
    picked = " ".join(str(answer or "").split()).casefold()
    return next((language_code(code) for label, code in options.items() if str(label).casefold() == picked), None)


def language_question(written: str, account: str) -> tuple[dict[str, Any], dict[str, str]]:
    """The one question, in the language the person writes in, with what each option means."""
    from packages.core.i18n import t
    from packages.core.services.decision_recommendation import reply_question

    options = {native_name(written): written, native_name(account): account}
    question = reply_question(
        t("workspace_draft.language.question", locale=written,
          written=native_name(written), account=native_name(account)),
        list(options), native_name(written),
        t("workspace_draft.language.reason", locale=written, written=native_name(written)),
    )
    return question, options


async def workspace_language(workspace_id: str | None, *, db: Any = None) -> str | None:
    """The language chosen for a Workspace, or ``None`` when it follows each person's setting.

    Reads through the caller's transaction when given one; otherwise through a
    cached short read of its own.
    """
    if not workspace_id:
        return None
    from sqlalchemy import select

    from packages.core.models.workspace import Workspace

    statement = select(Workspace.settings[WORKSPACE_LANGUAGE_SETTING].as_string()).where(Workspace.id == workspace_id)
    if db is not None:
        with db.no_autoflush:
            return language_code(await db.scalar(statement))

    async def load() -> str:
        from packages.core.database import create_worker_session

        session_factory = create_worker_session()
        try:
            async with session_factory() as session:
                found = language_code(await session.scalar(statement))
        finally:
            await session_factory.kw["bind"].dispose()
        # A non-empty value either way: most Workspaces have none, and an empty
        # result would be read again every few seconds.
        return found or "-"

    from packages.core.read_cache import get_or_load

    return language_code(await get_or_load(workspace_language_cache_key(workspace_id), load, ttl=24 * 60 * 60))


def workspace_language_cache_key(workspace_id: str) -> str:
    return f"workspace-language:{workspace_id}"
