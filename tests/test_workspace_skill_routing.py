"""A Workspace hands a built-in required Skill policy to its own built-in Skill, or drops it."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.core.ai.runtime.workspace_skill_routing import workspace_skill_routing
from packages.core.ai.runtime.skills import render_runtime_available_skills_section
from packages.core.services.builtin_skill_loader import _read_skill_config
from tests.test_builtin_marketing_skills import SKILLS_ROOT


def _builtin(slug: str) -> SimpleNamespace:
    config = _read_skill_config(SKILLS_ROOT / slug)
    return SimpleNamespace(entity_id=None, id=slug, slug=slug, name=slug, display_name=config.get("display_name"),
                           description=config["description"], tools=config.get("tools") or [],
                           config={"source": "builtin", **config})


def _section(routing):
    return render_runtime_available_skills_section(
        [_builtin("video-production"), _builtin("marketing-campaign")],
        active_user_message="Make a 15 second TikTok ad for our brunch offer",
        loaded_tool_names=["invoke_skill"], available_tool_names=["invoke_skill"],
        include_ordinary=False, skill_routing=routing)


def test_without_routing_the_generic_skills_decide():
    section = _section({})
    assert 'skill_id="video-production"' in section and 'skill_id="marketing-campaign"' in section


@pytest.mark.parametrize("target", [
    "product-promotion-video",
])
def test_a_workspace_hands_the_video_job_to_its_own_skill(target):
    routing = workspace_skill_routing({"skill_routing": {"video-production": target, "marketing-campaign": None}})
    section = _section(routing)
    assert f'invoke_skill(skill_id="{target}"' in section
    # The trigger stays the trusted built-in's own text; the generic Skills are neither named nor listed.
    assert "plan, generate, or substantially remake a video" in section
    assert "video-production" not in section and "marketing-campaign" not in section


@pytest.mark.parametrize("raw", [
    {"video-production": "my-entity-skill"},  # not a packaged built-in
    {"video-production": "video-production"},  # to itself
    {"Video Production": "product-promotion-video"},  # not a slug
    ["video-production"],
])
def test_routing_only_names_another_packaged_builtin(raw):
    assert workspace_skill_routing({"skill_routing": raw}) == {}
