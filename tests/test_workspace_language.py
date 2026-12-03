"""The language a Workspace is written in and works in: the account's setting,
unless the brief is written in another language, in which case the person is asked once."""
from __future__ import annotations

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.ai.response_language import response_language_guidance
from packages.core.ai.runtime.response_language import (
    current_response_locale,
    resolve_runtime_response_language,
    response_language_prompt,
)
from packages.core.models.base import generate_ulid
from packages.core.models.user import User
from packages.core.models.workspace import Workspace
from packages.core.services import workspace_build_spec as build
from packages.core.services import workspace_draft_service as drafts
from packages.core.services import workspace_language as language

BRIEF = "我们是客户成功团队，想要一个每天汇总客户问题的工作空间。"


async def _person(db: AsyncSession, locale: str) -> tuple[str, str]:
    entity_id, user_id = generate_ulid(), generate_ulid()
    db.add(User(id=user_id, entity_id=entity_id, email=f"{user_id}@example.test", password_hash="x", role="owner",
                status="active", locale=locale))
    await db.commit()
    return entity_id, user_id


@pytest.fixture
def architect(monkeypatch):
    """Stands in for the model: records each turn it was given and the language its content is saved in."""
    turns: list[dict] = []

    async def turn(_db, *, draft, user_message, **_kwargs):
        prompt = ""
        if (chosen := language.chosen_language(dict(draft.fields or {}))) is not None:
            from packages.core.ai.runtime.response_language import RuntimeResponseLanguage

            prompt = response_language_prompt("", RuntimeResponseLanguage(
                draft.entity_id, draft.user_id, locale=chosen, reply_in_message_language=True,
                workspace_language=chosen))
        turns.append({"message": user_message, "language": dict(draft.fields).get("language"), "prompt": prompt})
        return "好的，我来规划。"

    monkeypatch.setattr(drafts, "_architect_turn", turn)
    return turns


async def test_a_brief_in_another_language_than_the_account_is_asked_once_before_anything_is_written(
    db_session: AsyncSession, architect,
):
    entity_id, user_id = await _person(db_session, "en")

    reply, draft = await drafts.start_draft(db_session, entity_id=entity_id, user_id=user_id, initial_brief=BRIEF)
    await db_session.commit()
    # No model ran: the question is the reply, in the language they write in, with the choice as buttons.
    assert architect == []
    assert "中文" in reply and "English" in reply and reply.startswith("开始之前")
    asked = draft.messages[-1]
    assert asked["question"]["options"] == ["中文", "English"]
    assert asked["question"]["recommendation"]["option"] == "中文"
    assert "language" not in draft.fields and "language" in draft.missing
    # The plan cannot be confirmed while the language is open.
    lint = json.loads(await _lint(db_session, draft))
    assert [issue["where"] for issue in lint["issues"] if issue["severity"] == "P0" and issue["where"] == "language"]

    # They pick one: it is recorded by the system, and only then does the Architect start on the brief.
    _, draft = await drafts.process_draft_message(
        db_session, draft_id=draft.id, entity_id=entity_id, user_message="中文", user_id=user_id)
    await db_session.commit()
    assert (draft.fields["language"], draft.fields[language.LANGUAGE_SOURCE_FIELD]) == ("zh", language.SOURCE_ASKED)
    assert [turn["message"] for turn in architect] == ["中文"] and architect[0]["language"] == "zh"
    # What it saves from here on is written in the chosen language, not the account's.
    assert "Chinese (zh), the language the person chose for this Workspace" in architect[0]["prompt"]
    assert "language" not in draft.missing

    # The plan records that language whatever the lead writes there.
    spec, errors = build.validate_build_spec({"language": "en", **_SPEC}, {**draft.fields, "services": _SERVICES})
    assert not errors and spec["language"] == "zh"

    # Asked once: later turns go straight to the Architect.
    await drafts.process_draft_message(
        db_session, draft_id=draft.id, entity_id=entity_id, user_message="每天早上九点发", user_id=user_id)
    assert len(architect) == 2


@pytest.mark.parametrize("locale, brief", [("zh", BRIEF), ("en", "A workspace that sums up customer issues daily.")])
async def test_a_brief_in_the_account_language_is_not_asked(db_session: AsyncSession, architect, locale, brief):
    entity_id, user_id = await _person(db_session, locale)
    reply, draft = await drafts.start_draft(db_session, entity_id=entity_id, user_id=user_id, initial_brief=brief)
    assert reply == "好的，我来规划。" and len(architect) == 1
    assert (draft.fields["language"], draft.fields[language.LANGUAGE_SOURCE_FIELD]) == (locale, language.SOURCE_SETTING)
    # Nothing was chosen for this Workspace: it keeps following each person's setting.
    assert language.chosen_language(draft.fields) is None and architect[0]["prompt"] == ""


async def test_an_answer_in_their_own_words_is_left_to_the_architect_and_must_be_recorded(
    db_session: AsyncSession, architect,
):
    from packages.core.ai.tools import workspace_arch_tools as tools

    entity_id, user_id = await _person(db_session, "en")
    _, draft = await drafts.start_draft(db_session, entity_id=entity_id, user_id=user_id, initial_brief=BRIEF)
    await db_session.commit()
    _, draft = await drafts.process_draft_message(
        db_session, draft_id=draft.id, entity_id=entity_id, user_message="页面用英文吧，团队里有外国同事", user_id=user_id)
    await db_session.commit()
    assert len(architect) == 1 and "language" not in draft.fields and "language" in draft.missing

    refused = json.loads(await tools._commit_basics(
        db_session, entity_id=entity_id, user_id=user_id, draft_id=draft.id, language="klingon"))
    assert refused["ok"] is False
    recorded = json.loads(await tools._commit_basics(
        db_session, entity_id=entity_id, user_id=user_id, draft_id=draft.id, language="en"))
    assert recorded["ok"] is True
    assert (draft.fields["language"], draft.fields[language.LANGUAGE_SOURCE_FIELD]) == ("en", language.SOURCE_STATED)
    assert language.chosen_language(draft.fields) == "en"


def test_a_workspace_language_governs_the_work_made_in_it_not_who_is_spoken_to():
    plain = response_language_guidance("en")
    with_workspace = response_language_guidance("en", workspace_language="zh")
    assert "This Workspace's working language is Chinese (zh)" in with_workspace
    assert "The user's saved language setting is English (en)" in with_workspace
    assert "Direct answers to the person you are talking with keep their own language setting" in with_workspace
    # The same language, or none chosen: the rules every run already gets, unchanged.
    assert response_language_guidance("en", workspace_language="en") == plain
    assert response_language_guidance("en", workspace_language=None) == plain
    # A run with nobody's setting still writes its work in the Workspace's language.
    assert "working language is Chinese (zh)" in response_language_guidance(None, workspace_language="zh")
    assert response_language_guidance(None) is None


async def test_a_run_inside_a_workspace_carries_the_language_chosen_for_it(db_session: AsyncSession):
    entity_id, user_id = await _person(db_session, "en")
    chosen = Workspace(id=generate_ulid(), entity_id=entity_id, name="客户成功", settings={"language": "zh"})
    plain = Workspace(id=generate_ulid(), entity_id=entity_id, name="Ops", settings={})
    db_session.add_all([chosen, plain])
    await db_session.commit()

    run = await resolve_runtime_response_language(
        entity_id=entity_id, user_id=user_id, db=db_session, workspace_id=chosen.id)
    assert (run.locale, run.workspace_language) == ("en", "zh")
    assert "working language is Chinese (zh)" in response_language_prompt("Do the work.", run)
    other = await resolve_runtime_response_language(
        entity_id=entity_id, user_id=user_id, db=db_session, workspace_id=plain.id)
    assert other.workspace_language is None
    assert "working language" not in response_language_prompt("Do the work.", other)
    assert current_response_locale() is None  # resolving froze nothing outside a run


_SERVICES = [{"service_key": "triage", "name": "Triage", "description": "Sum up customer issues."}]
_SPEC = {
    "services": [{"key": "triage", "stages": ["read", "rank"]}],
    "agents": [{"service_key": "triage", "role": "Sums up issues"}],
    "briefs": {"agents": "One worker that sums up the customer issues of the day.",
               "app": "A page that shows the daily summary of customer issues."},
}


async def _lint(db, draft) -> str:
    from packages.core.ai.tools import workspace_arch_tools as tools

    return await tools._lint_draft(db, entity_id=draft.entity_id, user_id=draft.user_id, draft_id=draft.id)
