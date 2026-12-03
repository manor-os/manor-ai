"""The Workspace configuration coverage table matches the code it describes.

A new Workspace-building write route must say how conversation reaches what
it holds (or why it holds no configuration), and every tool the table names
must be one a model can call.
"""
from __future__ import annotations

import pytest

from packages.core.services import workspace_config_coverage as coverage

pytestmark = pytest.mark.integration

# Verbs a person cannot do in chat on a live Workspace today. Lower this when
# one is closed; a new detail must not arrive without its chat path.
KNOWN_CHAT_GAPS = 26


def _live_write_routes() -> set[str]:
    from fastapi.routing import APIRoute

    from apps.api.main import app

    routes = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.endpoint.__module__.rsplit(".", 1)[-1] not in coverage.SCOPED_ROUTERS:
            continue
        path = route.path.removeprefix("/api/v1")
        routes.update(f"{method} {path}" for method in route.methods - {"GET", "HEAD", "OPTIONS"})
    return routes


def test_every_workspace_building_write_route_is_in_the_table():
    live = _live_write_routes()
    described = {route for detail in coverage.DETAILS for route in detail.routes}
    set_aside = set(coverage.NOT_CONFIGURATION)

    assert not described & set_aside, "a route is both a detail and set aside"
    unclassified = sorted(live - described - set_aside)
    assert not unclassified, (
        "say how conversation reaches these, or set them aside with a reason, in "
        f"workspace_config_coverage: {unclassified}"
    )
    stale = sorted((described | set_aside) - live)
    assert not stale, f"the table names routes that no longer exist: {stale}"


def _callable_names() -> dict[str, set[str]]:
    from apps.api.routers import mcp as mcp_routes
    from packages.core.ai.runtime.workspace_operation_actions import WORKSPACE_OPERATION_ACTIONS
    from packages.core.ai.tool_pool import ToolPool
    from packages.core.ai.tools import manor_tool, register_all_tools
    from packages.core.ai.tools.workspace_arch_tools import ALL_TOOL_SCHEMAS
    from packages.core.services.workspace_operation_service import OPERATION_PATCH_OP_CATALOG

    pool = ToolPool()
    register_all_tools(pool)
    return {
        "architect": {schema["function"]["name"] for schema in ALL_TOOL_SCHEMAS},
        "op": {op.canonical for op in OPERATION_PATCH_OP_CATALOG},
        "tool": set(pool._tools),
        "manor": set(manor_tool._IMPLEMENTED_ACTIONS),
        "wsop": set(WORKSPACE_OPERATION_ACTIONS),
        "mcp": set(mcp_routes.dispatcher.tools),
    }


def test_every_cell_is_explicit_and_names_something_a_model_can_call():
    names = _callable_names()
    keys = [detail.key for detail in coverage.DETAILS]
    assert len(keys) == len(set(keys))

    problems = []
    for detail in coverage.DETAILS:
        for surface, cell in detail.cells().items():
            if not cell:
                problems.append(f"{detail.key}.{surface}: empty; use MISSING, NA or handover()")
            for ref in coverage.references(cell):
                kind, _, name = ref.partition(":")
                if not name:
                    kind, name = "architect", ref
                if surface == "architect" and kind != "architect":
                    problems.append(f"{detail.key}.architect: {ref} is not an Architect draft tool")
                elif surface == "mcp" and kind != "mcp":
                    problems.append(f"{detail.key}.mcp: {ref} is not an MCP tool")
                elif surface in coverage.CHAT_VERBS and kind in ("architect", "mcp"):
                    problems.append(f"{detail.key}.{surface}: {ref} is not available in chat on a live Workspace")
                elif name not in names.get(kind, set()):
                    problems.append(f"{detail.key}.{surface}: {ref} does not exist")
    assert not problems, "\n".join(problems)


def test_chat_tools_that_change_configuration_are_known_to_the_approval_gate():
    from packages.core.ai.runtime.approval_classifier import RuntimeToolEffect, classify_runtime_tool

    unguarded = []
    for detail in coverage.DETAILS:
        for verb in coverage.CHAT_VERBS:
            for ref in coverage.references(detail.cells()[verb]):
                kind, _, name = ref.partition(":")
                call = {
                    "tool": (name, {}),
                    "manor": ("manor", {"action": name, "params": {}}),
                    "op": ("workspace_operation", {"action": "create_draft", "patches": [{"op": name, "payload": {}}]}),
                    "wsop": ("workspace_operation", {"action": name}),
                }[kind]
                effect = classify_runtime_tool(*call).effect
                if effect not in (RuntimeToolEffect.ACTION, RuntimeToolEffect.CONTROL):
                    unguarded.append(f"{detail.key}.{verb}: {ref} is classified {effect.value}")
    assert not unguarded, "\n".join(unguarded)


def test_chat_gaps_do_not_grow():
    gaps = coverage.chat_gaps()
    assert len(gaps) <= KNOWN_CHAT_GAPS, f"new chat gaps: {gaps}"
