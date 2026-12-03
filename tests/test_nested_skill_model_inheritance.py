"""A Skill invoked from inside another Skill runs on the parent's model.

Observed 2026-11-23 (local dev, BYOK eval account): the outer ``marketing-campaign``
Skill ran on the account's custom model ``openai/gpt-6.1-sol``; the
``marketing-platform`` Skill it invoked ran on the platform default
``openai/gpt-5.6-luna``. The prompt-skill tool executor called the registry
without the child loop's model, so the nested ``invoke_skill`` re-resolved the
``skill`` role, which a provider-keyed BYOK account leaves on the default.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

CUSTOM_MODEL = "openai/gpt-6.1-sol"  # not in the model catalog
BYOK_METADATA = {
    "llm_api_key": "sk-relay-test",
    "llm_base_url": "https://relay.example/v1",
    "_resolved_model": CUSTOM_MODEL,
}


@pytest.fixture
def fake_async_session(monkeypatch):
    """Patch ``database.async_session`` without leaking it into later tests.

    Modules first imported while it is patched bind the fake with
    ``from packages.core.database import async_session``; monkeypatch only
    restores the ``database`` attribute, so put the real one back there too.
    """
    from packages.core import database

    real = database.async_session
    already_imported = set(sys.modules)

    def install(factory):
        monkeypatch.setattr(database, "async_session", factory)

    yield install
    # Runs before monkeypatch's own teardown: ``database`` still holds the fake.
    patched = database.async_session
    if patched is real:
        return
    for name in set(sys.modules) - already_imported:
        module = sys.modules.get(name)
        if getattr(module, "async_session", None) is patched:
            setattr(module, "async_session", real)


@pytest.mark.asyncio
async def test_nested_invoke_skill_runs_on_the_parent_skill_model(
    monkeypatch, fake_async_session,
) -> None:
    from packages.core.ai.runtime import skills as runtime_skills
    from packages.core.services import skill_service

    skills = {
        "campaign": SimpleNamespace(
            id="skill_campaign", entity_id=None, status="active",
            slug="campaign", name="campaign", tools=["invoke_skill"],
            config={}, system_prompt="Plan a campaign.",
        ),
        "platform": SimpleNamespace(
            id="skill_platform", entity_id=None, status="active",
            slug="platform", name="platform", tools=[],
            config={}, system_prompt="Write platform copy.",
        ),
    }

    async def fake_get_skill(_db, _skill_id):
        return None

    async def fake_get_skill_by_slug(_db, slug, _entity_id):
        return skills.get(slug)

    class FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_exc):
            return None

    loop_calls: list[dict] = []
    nested_invocations: list[dict] = []

    from packages.core.ai.runtime.tool_context import runtime_injected_tool_context_args
    from packages.core.ai.runtime.tool_execution import RUNTIME_LLM_METADATA_AWARE_TOOLS
    from packages.core.ai.tools import skill_tools

    invoke_skill_handler = skill_tools.get_tools()[0][1]

    async def registry_execute(name, args, **kwargs):
        # Stand-in for the registry: its authorization gates need a database
        # principal. Context injection and the handler below are the real ones.
        assert name == "invoke_skill"
        aware = name in RUNTIME_LLM_METADATA_AWARE_TOOLS
        injected = runtime_injected_tool_context_args(
            agent_id=kwargs.get("agent_id"),
            user_id=kwargs.get("user_id"),
            active_user_message=kwargs.get("active_user_message"),
            llm_metadata=kwargs.get("llm_metadata") if aware else None,
            llm_model=kwargs.get("llm_model") if aware else None,
            workspace_id=kwargs.get("workspace_id"),
            conversation_id=kwargs.get("conversation_id"),
            task_id=kwargs.get("task_id"),
        )
        return await invoke_skill_handler(
            entity_id=kwargs["entity_id"], **{**args, **injected},
        )

    async def fake_loop(**kwargs):
        # Provider boundary: the outer Skill's model "decides" to invoke the
        # nested Skill through the real prompt-skill tool executor.
        loop_calls.append(kwargs)
        await kwargs["tool_executor"]("invoke_skill", {"skill": "platform", "input": "copy"})
        return SimpleNamespace(
            content="done", usage={}, tool_calls_made=["invoke_skill"], rounds=1,
            stop_reason="completed", control={}, error=None, error_detail=None,
        )

    async def fake_nested_runtime_invoke_skill(_db, skill_id, _entity_id, _input, **kwargs):
        nested_invocations.append({"skill_id": skill_id, **kwargs})
        return {"skill": skill_id, "content": "copy", "usage": {}, "stop_reason": "completed"}

    monkeypatch.setattr(skill_service, "get_skill", fake_get_skill)
    monkeypatch.setattr(skill_service, "get_skill_by_slug", fake_get_skill_by_slug)
    fake_async_session(lambda: FakeSession())
    monkeypatch.setattr("packages.core.ai.runtime.runtime_execute_skill_agent_loop", fake_loop)
    monkeypatch.setattr(runtime_skills, "runtime_invoke_skill", fake_nested_runtime_invoke_skill)
    monkeypatch.setattr(
        "packages.core.ai.runtime.tool_registry.runtime_execute_tool", registry_execute,
    )

    await skill_service.invoke_skill(
        object(), "campaign", "ent_1", "launch the spring campaign",
        user_id="user_1", enforce_agent_access=False,
        allowed_tool_names={"invoke_skill"},
        model=CUSTOM_MODEL,
        metadata=dict(BYOK_METADATA),
    )

    assert [call["model"] for call in loop_calls] == [CUSTOM_MODEL]
    assert len(nested_invocations) == 1, nested_invocations
    nested = nested_invocations[0]
    assert nested["skill_id"] == "platform"
    assert nested["model"] == CUSTOM_MODEL
    # The BYOK route travels with the model, so the nested loop keeps the key.
    assert nested["metadata"]["llm_api_key"] == BYOK_METADATA["llm_api_key"]
    assert nested["metadata"]["llm_base_url"] == BYOK_METADATA["llm_base_url"]
