"""Change rows for what an Agent may use: tools, Skills and connected app actions.

The bindings are not revisioned rows of their own: they move the Agent's
revision and are logged on it as pseudo-fields, ``{"tools": {"bound": [...]}}``,
naming only what really changed.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

_LABELS = {"tools": "tools", "skills": "skills", "mcp_actions": "connected app actions"}
Access = dict[str, set[str]]


class _Changes:
    """What one Agent gained and lost; undoing a step in the same change drops out."""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.bound: Access = {kind: set() for kind in _LABELS}
        self.unbound: Access = {kind: set() for kind in _LABELS}

    def add(self, kind: str, *, bound: Iterable[str] = (), unbound: Iterable[str] = ()) -> None:
        for gained, lost, items in (
            (self.bound[kind], self.unbound[kind], set(bound)),
            (self.unbound[kind], self.bound[kind], set(unbound)),
        ):
            gained |= items - lost
            lost -= items

    def sides(self) -> tuple[dict[str, Any], dict[str, Any]]:
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        for kind in _LABELS:
            gained, lost = sorted(self.bound[kind]), sorted(self.unbound[kind])
            if gained or lost:
                after[kind] = {key: ids for key, ids in (("bound", gained), ("unbound", lost)) if ids}
                before[kind] = {key: ids for key, ids in (("unbound", gained), ("bound", lost)) if ids}
        return before, after

    def summary(self) -> str:
        def names(access: Access) -> str:
            return " and ".join(label for kind, label in _LABELS.items() if access[kind])

        gained, lost = names(self.bound), names(self.unbound)
        if gained and lost:
            return f"Gave the agent {gained} and took {lost} away"
        return f"Gave the agent {gained}" if gained else f"Took {lost} away from the agent"


_current: ContextVar[_Changes | None] = ContextVar("manor_agent_access_change", default=None)


@asynccontextmanager
async def one_agent_access_change(db: AsyncSession, agent_id: str) -> AsyncIterator[None]:
    """Everything noted for this Agent inside is one change row."""
    outer = _current.get()
    if outer is not None and outer.agent_id == agent_id:
        yield
        return
    changes = _Changes(agent_id)
    token = _current.set(changes)
    try:
        yield
    finally:
        _current.reset(token)
    await _record(db, changes)


async def note_agent_access(
    db: AsyncSession, agent_id: str, kind: str, *, bound: Iterable[str] = (), unbound: Iterable[str] = (),
) -> None:
    """Log what the Agent gained or lost, in the change already running or on its own."""
    running = _current.get()
    changes = running if running is not None and running.agent_id == agent_id else _Changes(agent_id)
    changes.add(kind, bound=bound, unbound=unbound)
    if changes is not running:
        await _record(db, changes)


async def note_agent_access_difference(db: AsyncSession, agent_id: str, before: Access) -> None:
    """Log how the Agent's access differs from an earlier ``agent_access``."""
    after = await agent_access(db, agent_id)
    async with one_agent_access_change(db, agent_id):
        for kind in _LABELS:
            await note_agent_access(
                db, agent_id, kind, bound=after[kind] - before[kind], unbound=before[kind] - after[kind],
            )


async def _record(db: AsyncSession, changes: _Changes) -> None:
    before, after = changes.sides()
    if not after:
        return
    from packages.core.models.workspace import Agent
    from packages.core.revisions import bump_revision

    agent = await db.get(Agent, changes.agent_id)
    if agent is not None:
        await bump_revision(db, agent, patch=after, before=before, summary=changes.summary())


async def agent_access(db: AsyncSession, agent_id: str) -> Access:
    """What the Agent may use now. A connected app's action is one item, not also
    the tool definition that mirrors it; ``*`` is every action of an app."""
    from packages.core.models.mcp import AgentMCPBinding, MCPServer
    from packages.core.models.skill import AgentSkillBinding
    from packages.core.models.workspace import AgentToolBinding, ToolDefinition
    from packages.core.services.agent_permission_service import parse_mcp_tool_name
    from packages.core.services.agent_service import AgentMCPActionToolIdFactory
    from packages.core.services.provider_keys import canonical_provider_key

    await db.flush()
    actions: set[str] = set()
    apps: set[str] = set()
    for allowed, status, server_key in (await db.execute(
        select(AgentMCPBinding.allowed_tools, AgentMCPBinding.status, MCPServer.server_key)
        .join(MCPServer, MCPServer.id == AgentMCPBinding.mcp_server_id)
        .where(AgentMCPBinding.agent_id == agent_id)
    )).all():
        apps.add(canonical_provider_key(server_key))
        if status == "active":
            names = {"*"} if allowed is None else {str(name).strip() for name in allowed if str(name).strip()}
            actions |= {AgentMCPActionToolIdFactory.create(server_key, name) for name in names}
    tools = set()
    for tool_id, name in (await db.execute(
        select(AgentToolBinding.tool_id, ToolDefinition.name)
        .join(ToolDefinition, ToolDefinition.id == AgentToolBinding.tool_id)
        .where(AgentToolBinding.agent_id == agent_id)
    )).all():
        mirrored = parse_mcp_tool_name(name)
        if mirrored is None or canonical_provider_key(mirrored[0]) not in apps:
            tools.add(str(tool_id))
    skills = {str(skill_id) for skill_id in (await db.execute(
        select(AgentSkillBinding.skill_id).where(
            AgentSkillBinding.agent_id == agent_id, AgentSkillBinding.status == "active",
        )
    )).scalars()}
    return {"tools": tools, "skills": skills, "mcp_actions": actions}
