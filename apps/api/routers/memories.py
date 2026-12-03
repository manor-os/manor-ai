"""Memory endpoints -- CRUD, context retrieval, LLM extraction."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.services.memory_service import (
    add_memory,
    archive_memory,
    delete_memory,
    extract_memories_from_conversation,
    get_context_memories,
    list_memories,
    update_memory,
)
from apps.api.deps import get_current_user, require_workspace_writable

router = APIRouter(prefix="/api/v1/memories", tags=["memories"])


# ── Schemas ──

class MemoryResponse(BaseModel):
    id: str
    entity_id: str
    agent_id: str | None = None
    user_id: str | None = None
    memory_type: str
    content: str
    importance: int = 5
    source: str | None = None
    metadata: dict = {}
    expires_at: str | None = None
    status: str = "active"


class MemoryCreateRequest(BaseModel):
    content: str
    memory_type: str = "fact"
    agent_id: str | None = None
    user_id: str | None = None
    importance: int = 5
    source: str | None = None
    metadata: dict = {}
    expires_at: datetime | None = None


class MemoryUpdateRequest(BaseModel):
    content: str | None = None
    memory_type: str | None = None
    importance: int | None = None
    source: str | None = None
    metadata: dict | None = None
    expires_at: datetime | None = None


class ExtractRequest(BaseModel):
    conversation_id: str
    agent_id: str | None = None
    user_id: str | None = None


class ContextResponse(BaseModel):
    context: str


def _to_response(mem) -> MemoryResponse:
    return MemoryResponse(
        id=mem.id,
        entity_id=mem.entity_id,
        agent_id=mem.agent_id,
        user_id=mem.user_id,
        memory_type=mem.memory_type,
        content=mem.content,
        importance=mem.importance,
        source=mem.source,
        metadata=mem.metadata_ or {},
        expires_at=mem.expires_at.isoformat() if mem.expires_at else None,
        status=mem.status,
    )


# ── Access ──
#
# A memory is read into an agent's prompt for the person it belongs to. A
# member therefore reads their own and the shared ones, and writes only their
# own; a company admin manages all of them. Either way, only within the Agents
# and Workspaces the caller can read (see ``_readable_parents``).

async def _is_company_admin(db: AsyncSession, user: User) -> bool:
    from packages.core.permissions import user_is_effective_entity_admin

    return await user_is_effective_entity_admin(db, user)


async def _own_user_id(db: AsyncSession, user: User, requested: str | None) -> str | None:
    """The ``user_id`` this caller may act for: any for an admin, their own otherwise."""
    if await _is_company_admin(db, user):
        return requested
    if requested is not None and requested != user.id:
        raise HTTPException(403, "You can only manage your own memories")
    return user.id


async def _require_writable_memory(db: AsyncSession, user: User, memory_id: str) -> None:
    from packages.core.models.memory import AgentMemory

    memory = (await db.execute(
        select(AgentMemory).where(AgentMemory.id == memory_id, AgentMemory.entity_id == user.entity_id)
    )).scalar_one_or_none()
    if memory is None:
        raise HTTPException(404, "Memory not found")
    if memory.user_id != user.id and not await _is_company_admin(db, user):
        raise HTTPException(404, "Memory not found")
    if not await _readable_parents(db, user, [memory]):
        raise HTTPException(404, "Memory not found")
    if memory.workspace_id:
        await require_workspace_writable(db, user, memory.workspace_id)


# A memory also belongs to its Agent and, for Workspace memories, to its
# Workspace. Being in the same company is not enough to see or change one:
# the caller must be able to read that Agent (resource gateway) and that
# Workspace (Workspace gate). Memories with neither stay company-level.

def _gated_agent_id(agent_id: str | None) -> str | None:
    from packages.core.constants.agents import MANOR_AGENT_IDS

    if not agent_id or agent_id in MANOR_AGENT_IDS:
        return None
    return agent_id


async def _readable_agent_ids(db: AsyncSession, user: User, agent_ids: set[str]) -> set[str]:
    """The subset of ``agent_ids`` whose Agent ``user`` may read.

    An id with no Agent row (removed long ago) has no narrower parent left and
    keeps the company-level rule; a platform template is readable by everyone.
    """
    if not agent_ids:
        return set()
    from packages.core.models.permission import ResourceType
    from packages.core.models.workspace import Agent
    from packages.core.services.resource_access import ResourceDescriptor, readable_resource_ids

    agents = list((await db.execute(select(Agent).where(Agent.id.in_(agent_ids)))).scalars().all())
    found = {agent.id for agent in agents}
    readable = (agent_ids - found) | {agent.id for agent in agents if agent.entity_id is None}
    readable |= await readable_resource_ids(
        db,
        descriptors=[
            ResourceDescriptor.from_row(agent, ResourceType.AGENT)
            for agent in agents if agent.entity_id is not None
        ],
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
    )
    return readable


async def _readable_parents(db: AsyncSession, user: User, mems: list) -> list:
    """``mems`` whose Agent and Workspace ``user`` may read, in order."""
    agent_ids = {aid for aid in (_gated_agent_id(m.agent_id) for m in mems) if aid}
    workspace_ids = {m.workspace_id for m in mems if m.workspace_id}
    readable_agents = await _readable_agent_ids(db, user, agent_ids)
    readable_workspaces: frozenset[str] = frozenset()
    if workspace_ids:
        from packages.core.services.actor_authorization import AuthenticatedUserCredential
        from packages.core.services.permission_gate import ResourcePermissionGate

        batch = await ResourcePermissionGate.authorize_workspace_batch_read(
            db,
            credential=AuthenticatedUserCredential.from_user(user),
            workspace_ids=workspace_ids,
        )
        readable_workspaces = batch.workspace_ids if batch else frozenset()
    return [
        m for m in mems
        if (_gated_agent_id(m.agent_id) is None or m.agent_id in readable_agents)
        and (not m.workspace_id or m.workspace_id in readable_workspaces)
    ]


async def _require_readable_agent(db: AsyncSession, user: User, agent_id: str | None) -> None:
    gated = _gated_agent_id(agent_id)
    if gated and gated not in await _readable_agent_ids(db, user, {gated}):
        raise HTTPException(404, "Agent not found")


# ── Endpoints ──

@router.get("", response_model=list[MemoryResponse])
async def list_memories_endpoint(
    agent_id: str | None = Query(None),
    user_id: str | None = Query(None),
    type: str | None = Query(None, alias="type"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List memories for the current entity."""
    is_admin = await _is_company_admin(db, user)
    if not is_admin and user_id is not None and user_id != user.id:
        raise HTTPException(403, "You can only read your own memories")
    mems = await list_memories(
        db, user.entity_id,
        agent_id=agent_id,
        user_id=user_id,
        memory_type=type,
    )
    if not is_admin:
        mems = [m for m in mems if m.user_id in (None, user.id)]
    mems = await _readable_parents(db, user, mems)
    return [_to_response(m) for m in mems]


@router.post("", response_model=MemoryResponse, status_code=201)
async def create_memory_endpoint(
    body: MemoryCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Add a memory manually."""
    await _require_readable_agent(db, user, body.agent_id)
    mem = await add_memory(
        db, user.entity_id,
        content=body.content,
        memory_type=body.memory_type,
        agent_id=body.agent_id,
        user_id=await _own_user_id(db, user, body.user_id),
        importance=body.importance,
        source=body.source or "manual",
        metadata=body.metadata,
        expires_at=body.expires_at,
    )
    await db.commit()
    return _to_response(mem)


@router.put("/{memory_id}", response_model=MemoryResponse)
async def update_memory_endpoint(
    memory_id: str,
    body: MemoryUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update a memory entry."""
    kwargs = {k: v for k, v in body.model_dump().items() if v is not None}
    if "metadata" in kwargs:
        kwargs["metadata_"] = kwargs.pop("metadata")
    await _require_writable_memory(db, user, memory_id)
    mem = await update_memory(db, memory_id, user.entity_id, **kwargs)
    if not mem:
        raise HTTPException(404, "Memory not found")
    await db.commit()
    return _to_response(mem)


@router.delete("/{memory_id}", status_code=204)
async def delete_memory_endpoint(
    memory_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a memory entry."""
    await _require_writable_memory(db, user, memory_id)
    ok = await delete_memory(db, memory_id, user.entity_id)
    if not ok:
        raise HTTPException(404, "Memory not found")
    await db.commit()


@router.post("/{memory_id}/archive", status_code=200)
async def archive_memory_endpoint(
    memory_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Archive a memory (soft remove from context)."""
    await _require_writable_memory(db, user, memory_id)
    ok = await archive_memory(db, memory_id, user.entity_id)
    if not ok:
        raise HTTPException(404, "Memory not found")
    await db.commit()
    return {"status": "archived"}


@router.get("/context", response_model=ContextResponse)
async def get_context_endpoint(
    agent_id: str | None = Query(None),
    user_id: str | None = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get formatted memory context string (for debugging)."""
    await _require_readable_agent(db, user, agent_id)
    ctx = await get_context_memories(
        db, user.entity_id, agent_id=agent_id, user_id=await _own_user_id(db, user, user_id)
    )
    return ContextResponse(context=ctx)


@router.post("/extract", response_model=list[MemoryResponse])
async def extract_memories_endpoint(
    body: ExtractRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Extract durable memories from the conversation; they are written at once."""
    from packages.core.memory.compaction import MemoryScopeDenied

    if body.user_id is not None and body.user_id != user.id:
        raise HTTPException(403, "Memory extraction belongs to the authenticated user")
    await _require_readable_agent(db, user, body.agent_id)
    try:
        candidates = await extract_memories_from_conversation(
            db, user.entity_id, body.conversation_id,
            agent_id=body.agent_id, user_id=user.id,
        )
    except MemoryScopeDenied as exc:
        raise HTTPException(403, str(exc)) from exc
    await db.commit()
    # Preserve the existing response fields; IDs refer to the memory write's
    # audit row, which records the layer file before and after.
    return [MemoryResponse(
        id=c.id, entity_id=c.entity_id, agent_id=c.agent_id, user_id=c.user_id,
        memory_type=c.payload["memory_type"], content=c.summary, status=c.status,
        source="conversation_extract",
        metadata={"learning_candidate_id": c.id, "review_required": c.status != "applied",
                  "source_message_id": c.payload["source_message_id"]},
    ) for c in candidates]
