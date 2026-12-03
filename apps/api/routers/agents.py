"""Agent endpoints — CRUD, subscriptions, tool bindings."""
from __future__ import annotations

from datetime import datetime
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.database import get_db
from packages.core.models.permission import Capability, ResourceType, Visibility
from packages.core.models.skill import AgentSkillBinding
from packages.core.models.user import User
from packages.core.models.worker import SubscriptionWorker, Worker
from packages.core.models.workspace import Agent, AgentSubscription, AgentToolBinding, Workspace
from packages.core.services.resource_access import (
    ResourceDescriptor,
    is_read_capability,
    readable_resource_ids,
    user_can_access_resource,
)
from packages.core.services.workspace_access import (
    user_can_write_workspace_id,
    user_readable_workspace_ids,
    user_writable_workspace_ids,
)
from packages.core.services.agent_access_log import one_agent_access_change
from packages.core.services.agent_service import (
    AgentMCPActionToolIdFactory,
    AgentHasActiveWorkspaceMappingsError,
    AgentModelUnavailableError,
    list_agents, get_agent, create_agent,
    update_agent, delete_agent, subscribe_agent, list_subscriptions,
    unsubscribe_agent, bind_tools, unbind_tools, get_agent_tools,
    get_agent_mcp_action_refs, list_tool_definitions,
    update_agent_mcp_action_refs,
)
from apps.api.errors import CodedError
from apps.api.catalog import CatalogResponse, catalog_response
from packages.core.services.agent_prompt_preview import preview_agent_prompt
from packages.core.services.agent_runtime_config import normalize_agent_runtime_config
from apps.api.collaborator_boundary import collaborator_scope
from apps.api.deps import get_current_user
from packages.core.services.collaborator_scope import (
    CollaboratorScopeError,
    agent_workspace_ids,
    agent_workspace_ids_batch,
    payload_references,
    references_outside,
    require_collaborator_references,
)
from apps.api.routers.workspaces import (
    LearningCandidateResponse,
    RuntimeEvidenceResponse,
    _learning_candidate_response,
    _runtime_evidence_response,
)
from apps.api.streaming_concurrency import LeasedStreamingResponse, acquire_chat_stream_lease
from packages.core.constants.execution import WorkerStatus

router = APIRouter(prefix="/api/v1/agents", tags=["agents"])
logger = logging.getLogger(__name__)


async def _require_agent(
    db: AsyncSession,
    user: User,
    agent_id: str,
    capability: str = Capability.VIEW,
) -> Agent:
    """Load an agent and authorize the caller through the unified gateway.

    Platform templates (``entity_id IS NULL``) stay readable by everyone and
    editable by no one — they belong to the catalog, not to any entity.

    A failed read yields 404 so the endpoint never confirms that an agent the
    caller cannot see exists; a failed write on an otherwise-readable agent
    yields 403, which is the honest answer and matches ``require_workspace_*``.
    """
    agent = await get_agent(db, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    if not agent.entity_id:
        if agent.is_template and agent.is_public and is_read_capability(capability):
            return agent
        raise HTTPException(404, "Agent not found")

    descriptor = ResourceDescriptor.from_row(agent, ResourceType.AGENT)
    if await user_can_access_resource(
        db,
        descriptor=descriptor,
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
        capability=capability,
    ):
        return agent

    if is_read_capability(capability):
        raise HTTPException(404, "Agent not found")
    if await user_can_access_resource(
        db,
        descriptor=descriptor,
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
        capability=Capability.VIEW,
    ):
        raise HTTPException(403, "Insufficient permissions for this agent")
    raise HTTPException(404, "Agent not found")


class AgentResponse(BaseModel):
    id: str
    entity_id: str | None = None
    workspace_id: str | None = None
    workspace_name: str | None = None
    visibility: str | None = None
    name: str
    slug: str | None = None
    description: str | None = None
    description_i18n: dict[str, str] = Field(default_factory=dict)
    avatar_url: str | None = None
    system_prompt: str | None = None
    config: dict = {}
    is_template: bool = False
    is_public: bool = False
    category: str | None = None
    tags: list[str] = []
    source: str = "custom"
    status: str = "active"
    tool_count: int = 0
    skill_count: int = 0
    capability_ids: list[str] = []
    capability_plan_status: str = "ready"
    capability_setup_required: list[dict] = []


class AgentCreateRequest(BaseModel):
    name: str
    description: str = ""
    system_prompt: str = ""
    avatar_url: str = ""
    category: str = ""
    tags: list[str] = []
    config: dict = {}
    source: str = "custom"
    # Scope. A null workspace keeps the agent shared entity-wide; naming one
    # binds it to that workspace's membership rules. Visibility defaults to
    # ``entity`` so behaviour matches agents created before this existed.
    workspace_id: str | None = None
    visibility: str = Visibility.ENTITY
    capability_ids: list[str] = []


class PromptPreviewRequest(BaseModel):
    system_prompt: str
    test_message: str


class AgentUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    avatar_url: str | None = None
    category: str | None = None
    tags: list[str] | None = None
    config: dict | None = None


class SubscriptionResponse(BaseModel):
    id: str
    entity_id: str
    agent_id: str
    workspace_id: str | None = None
    owner_user_id: str | None = None
    name: str | None = None
    scope_kind: str = "personal"
    can_manage: bool = False
    custom_prompt: str | None = None
    status: str = "active"


class WorkerSummaryResponse(BaseModel):
    id: str
    kind: str
    display_name: str
    description: str | None = None
    version: str | None = None
    capabilities: dict = Field(default_factory=dict)
    trust_level: str
    status: str
    last_heartbeat_at: datetime | None = None
    monthly_budget_usd: float | None = None
    monthly_spent_usd: float = 0
    expires_at: datetime | None = None


class SubscriptionWorkerResponse(BaseModel):
    subscription_id: str
    worker_id: str
    priority: int = 100
    is_preferred: bool = False
    created_at: datetime | None = None
    worker: WorkerSummaryResponse | None = None


class SubscriptionWorkerBindRequest(BaseModel):
    worker_id: str
    priority: int = Field(default=100, ge=0, le=1000)
    is_preferred: bool = False


class AgentDeploymentResponse(BaseModel):
    id: str
    entity_id: str
    agent_id: str
    workspace_id: str | None = None
    owner_user_id: str | None = None
    name: str | None = None
    scope_kind: str = "personal"
    can_manage: bool = False
    workspace_name: str | None = None
    workspace_status: str | None = None
    service_key: str | None = None
    custom_prompt: str | None = None
    config: dict = Field(default_factory=dict)
    status: str
    workers: list[SubscriptionWorkerResponse] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class SubscribeRequest(BaseModel):
    agent_id: str
    workspace_id: str | None = None
    custom_prompt: str = ""


class ToolBindRequest(BaseModel):
    tool_ids: list[str]


class ToolResponse(BaseModel):
    id: str
    name: str
    display_name: str | None = None
    description: str | None = None
    category: str | None = None
    status: str = "active"


async def _actor_agent_capability_catalog(
    db: AsyncSession,
    user: User,
):
    from packages.core.services.agent_capability_catalog import (
        AgentCapabilityCatalogFactory,
    )

    return await AgentCapabilityCatalogFactory.create(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
    )


def _actor_mcp_operations(catalog) -> dict[str, dict[str, dict]]:
    operations: dict[str, dict[str, dict]] = {}
    for integration in catalog.integrations:
        server_key = str(integration.get("mcp_server_key") or "").strip()
        if not server_key:
            continue
        server_operations = operations.setdefault(server_key, {})
        for operation in integration.get("tools") or []:
            action = str(operation.get("name") or "").strip()
            if action:
                server_operations[action] = dict(operation)
    return operations


def _mcp_action_tool_response(
    *,
    server_key: str,
    action: str,
    operation: dict | None,
) -> ToolResponse:
    operation = operation or {}
    return ToolResponse(
        id=AgentMCPActionToolIdFactory.create(server_key, action),
        name=str(operation.get("tool_name") or f"mcp__{server_key}__{action}"),
        display_name=str(operation.get("label") or action.replace("_", " ").title()),
        description=str(operation.get("description") or ""),
        category="mcp",
        status="active",
    )


def _agent_resp(a, tool_count: int = 0, skill_count: int = 0, workspace_name: str | None = None) -> AgentResponse:
    config = normalize_agent_runtime_config(a.config)
    description_i18n = (
        config.get("description_i18n")
        if isinstance(config.get("description_i18n"), dict)
        else {}
    )
    return AgentResponse(
        id=a.id, entity_id=a.entity_id, name=a.name, slug=a.slug,
        workspace_id=getattr(a, "workspace_id", None), workspace_name=workspace_name,
        visibility=getattr(a, "visibility", None),
        description=a.description, description_i18n=description_i18n,
        avatar_url=a.avatar_url,
        system_prompt=a.system_prompt, config=config,
        is_template=a.is_template, is_public=a.is_public,
        category=a.category, tags=a.tags or [], source=a.source, status=a.status,
        tool_count=tool_count,
        skill_count=skill_count,
    )


def _agent_draft_resp(draft: dict, entity_id: str) -> AgentResponse:
    return AgentResponse(
        id="",
        entity_id=entity_id,
        name=str(draft.get("name") or "New Agent"),
        description=str(draft.get("description") or "") or None,
        avatar_url=None,
        system_prompt=str(draft.get("system_prompt") or "") or None,
        config={},
        is_template=False,
        is_public=False,
        category=str(draft.get("category") or "") or None,
        tags=draft.get("tags") if isinstance(draft.get("tags"), list) else [],
        source="llm-generated",
        status="draft",
        tool_count=0,
        skill_count=0,
        capability_ids=(
            list(draft.get("capability_ids") or [])
            if isinstance(draft.get("capability_ids"), list)
            else []
        ),
        capability_plan_status=str(draft.get("capability_plan_status") or "ready"),
        capability_setup_required=(
            list(draft.get("capability_setup_required") or [])
            if isinstance(draft.get("capability_setup_required"), list)
            else []
        ),
    )


def _worker_resp(w: Worker) -> WorkerSummaryResponse:
    return WorkerSummaryResponse(
        id=w.id,
        kind=w.kind,
        display_name=w.display_name,
        description=w.description,
        version=w.version,
        capabilities=w.capabilities or {},
        trust_level=w.trust_level,
        status=w.status,
        last_heartbeat_at=w.last_heartbeat_at,
        monthly_budget_usd=float(w.monthly_budget_usd) if w.monthly_budget_usd is not None else None,
        monthly_spent_usd=float(w.monthly_spent_usd or 0),
        expires_at=w.expires_at,
    )


def _sub_worker_resp(row: SubscriptionWorker, worker: Worker | None) -> SubscriptionWorkerResponse:
    return SubscriptionWorkerResponse(
        subscription_id=row.subscription_id,
        worker_id=row.worker_id,
        priority=row.priority,
        is_preferred=row.is_preferred,
        created_at=row.created_at,
        worker=_worker_resp(worker) if worker else None,
    )


def _user_visible_worker_scope(stmt, user: User):
    return stmt.where(
        Worker.entity_id == user.entity_id,
        (Worker.kind != "custom_http") | (Worker.created_by_user_id == user.id),
    )


async def _owned_subscription(
    db: AsyncSession,
    subscription_id: str,
    user: User,
    *,
    require_write: bool = False,
) -> AgentSubscription:
    sub = (
        await db.execute(
            select(AgentSubscription).where(
                AgentSubscription.id == subscription_id,
                AgentSubscription.entity_id == user.entity_id,
                AgentSubscription.status == "active",
            )
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(404, "Subscription not found")
    if sub.workspace_id:
        if not await _subscription_is_visible(db, sub, user):
            raise HTTPException(404, "Subscription not found")
        if require_write and not await user_can_write_workspace_id(
            db,
            workspace_id=sub.workspace_id,
            entity_id=user.entity_id,
            user_id=user.id,
            role=user.role,
        ):
            raise HTTPException(403, "Workspace write access is required")
    elif sub.owner_user_id and sub.owner_user_id != user.id:
        raise HTTPException(404, "Subscription not found")
    return sub


async def _subscription_is_visible(
    db: AsyncSession,
    subscription: AgentSubscription,
    user: User,
) -> bool:
    if not subscription.workspace_id:
        # Ownerless rows predate personal deployments and remain entity-visible
        # for legacy channel management. New personal rows are private.
        return not subscription.owner_user_id or subscription.owner_user_id == user.id
    readable_workspace_ids = await user_readable_workspace_ids(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
        workspace_ids={str(subscription.workspace_id)},
    )
    return str(subscription.workspace_id) in readable_workspace_ids


async def _manageable_subscription_ids(
    db: AsyncSession,
    subscriptions: list[AgentSubscription],
    user: User,
) -> set[str]:
    """Subscriptions the user may manage: own personal ones, and those of
    Workspaces the user may write, decided once per Workspace."""
    writable_workspace_ids = await user_writable_workspace_ids(
        db,
        entity_id=user.entity_id,
        workspace_ids={
            str(subscription.workspace_id)
            for subscription in subscriptions
            if subscription.workspace_id
        },
        user_id=user.id,
        role=user.role,
    )
    return {
        subscription.id
        for subscription in subscriptions
        if (
            str(subscription.workspace_id) in writable_workspace_ids
            if subscription.workspace_id
            else subscription.owner_user_id == user.id
        )
    }


async def _visible_subscriptions(
    db: AsyncSession,
    subscriptions: list[AgentSubscription],
    user: User,
) -> list[AgentSubscription]:
    workspace_ids = {
        str(subscription.workspace_id)
        for subscription in subscriptions
        if subscription.workspace_id
    }
    if not workspace_ids:
        return [
            subscription
            for subscription in subscriptions
            if not subscription.owner_user_id
            or subscription.owner_user_id == user.id
        ]
    readable_workspace_ids = await user_readable_workspace_ids(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
        workspace_ids=workspace_ids,
    )
    return [
        subscription
        for subscription in subscriptions
        if (
            not subscription.workspace_id
            and (
                not subscription.owner_user_id
                or subscription.owner_user_id == user.id
            )
        )
        or str(subscription.workspace_id) in readable_workspace_ids
    ]


async def _subscription_workers(
    db: AsyncSession,
    subscription_ids: list[str],
    user: User | None = None,
) -> dict[str, list[SubscriptionWorkerResponse]]:
    if not subscription_ids:
        return {}
    stmt = (
        select(SubscriptionWorker, Worker)
        .join(Worker, Worker.id == SubscriptionWorker.worker_id)
        .where(SubscriptionWorker.subscription_id.in_(subscription_ids))
        .order_by(SubscriptionWorker.is_preferred.desc(), SubscriptionWorker.priority.asc())
    )
    if user is not None:
        stmt = _user_visible_worker_scope(stmt, user)
    rows = (await db.execute(stmt)).all()
    by_subscription: dict[str, list[SubscriptionWorkerResponse]] = {}
    for binding, worker in rows:
        by_subscription.setdefault(binding.subscription_id, []).append(
            _sub_worker_resp(binding, worker)
        )
    return by_subscription


async def _agent_binding_counts(
    db: AsyncSession,
    agent_ids: list[str],
) -> tuple[dict[str, int], dict[str, int]]:
    if not agent_ids:
        return {}, {}

    # Both counts in one statement, each row tagged with what it counts.
    rows = await db.execute(union_all(
        select(literal("tool").label("kind"), AgentToolBinding.agent_id, func.count().label("cnt"))
        .where(AgentToolBinding.agent_id.in_(agent_ids))
        .group_by(AgentToolBinding.agent_id),
        select(literal("skill").label("kind"), AgentSkillBinding.agent_id, func.count().label("cnt"))
        .where(
            AgentSkillBinding.agent_id.in_(agent_ids),
            AgentSkillBinding.status == "active",
        )
        .group_by(AgentSkillBinding.agent_id),
    ))
    tool_counts: dict[str, int] = {}
    skill_counts: dict[str, int] = {}
    for row in rows:
        (tool_counts if row.kind == "tool" else skill_counts)[str(row.agent_id)] = int(row.cnt)
    return tool_counts, skill_counts


async def _visible_agents(
    db: AsyncSession,
    user: User,
    *,
    include_templates: bool = False,
) -> list[Agent]:
    agents = await list_agents(db, user.entity_id, include_templates=include_templates)
    # Platform templates carry no entity and are catalog-public; entity-owned
    # agents go through the gateway so private and workspace-scoped ones stay
    # out of the list.
    readable_ids = await readable_resource_ids(
        db,
        descriptors=[
            ResourceDescriptor.from_row(candidate, ResourceType.AGENT)
            for candidate in agents if candidate.entity_id
        ],
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
    )
    return [
        candidate for candidate in agents
        if not candidate.entity_id or candidate.id in readable_ids
    ]


async def _agent_list_response(
    db: AsyncSession,
    user: User,
    *,
    include_templates: bool = False,
) -> list[AgentResponse]:
    agents = await _visible_agents(db, user, include_templates=include_templates)
    from packages.core.services.composer_resources import resource_workspace_names
    workspace_names = await resource_workspace_names(db, agents, user)
    agent_ids = [a.id for a in agents]
    tool_counts, skill_counts = await _agent_binding_counts(db, agent_ids)
    return [
        _agent_resp(
            a,
            tool_count=tool_counts.get(a.id, 0),
            skill_count=skill_counts.get(a.id, 0),
            workspace_name=workspace_names.get(a.workspace_id),
        )
        for a in agents
    ]


# ── CRUD ──

@router.get("", response_model=list[AgentResponse])
async def list_my_agents(
    include_templates: bool = Query(False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _agent_list_response(db, user, include_templates=include_templates)


@router.get("/catalog", response_model=CatalogResponse[AgentResponse])
async def agent_catalog(
    known_version: str | None = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items = await _agent_list_response(db, user)
    collaborator_ids = collaborator_scope(user)
    if collaborator_ids is not None:
        # An external collaborator sees only Agents of the Workspaces they were granted.
        workspaces = await agent_workspace_ids_batch(db, [item.id for item in items], entity_id=user.entity_id)
        items = [item for item in items if collaborator_ids & workspaces.get(item.id, set())]
    return catalog_response(
        items, catalog="agents", user=user, filters={}, known_version=known_version,
    )


@router.post("", response_model=AgentResponse, status_code=201)
async def create_new_agent(
    req: AgentCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if req.workspace_id and not await user_can_write_workspace_id(
        db,
        workspace_id=req.workspace_id,
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
    ):
        raise HTTPException(403, "Cannot create an agent in this workspace")
    if collaborator_scope(user) is not None and req.capability_ids:
        # Capabilities resolve against the company's integrations and MCP
        # servers; what a collaborator's Agent may reach is the runtime's call.
        raise HTTPException(403, "External collaborators cannot attach company capabilities to an Agent")
    await require_collaborator_references(
        db, user_id=user.id, entity_id=user.entity_id, workspace_id=req.workspace_id,
        refs=payload_references(req.config), user=user,
    )
    capability_plan = None
    if req.capability_ids:
        from packages.core.services.agent_capability_catalog import (
            AgentCapabilityCatalogFactory,
            AgentCapabilitySelectionError,
        )

        try:
            catalog = await AgentCapabilityCatalogFactory.create(
                db,
                entity_id=user.entity_id,
                user_id=user.id,
            )
            capability_plan = catalog.resolve(req.capability_ids)
        except AgentCapabilitySelectionError as exc:
            raise HTTPException(422, str(exc)) from exc

    config = dict(req.config or {})
    if capability_plan is not None:
        config["capability_selection"] = {
            "version": 1,
            "catalog_ids": list(capability_plan.selected_catalog_ids),
            "source": "agent_ai" if req.source == "llm-generated" else "agent_create",
        }
    try:
        agent = await create_agent(
            db, user.entity_id,
            name=req.name, description=req.description,
            system_prompt=req.system_prompt, avatar_url=req.avatar_url,
            category=req.category, tags=req.tags,
            config=config, source=req.source,
            owner_user_id=user.id,
            workspace_id=req.workspace_id,
            visibility=req.visibility,
        )
    except AgentModelUnavailableError as exc:
        raise HTTPException(422, str(exc)) from exc
    tool_count = 0
    skill_count = 0
    if capability_plan is not None:
        from packages.core.services.agent_capability_catalog import (
            AgentCapabilitySelectionError,
            materialize_agent_capability_plan,
        )

        try:
            materialized = await materialize_agent_capability_plan(
                db,
                entity_id=user.entity_id,
                user_id=user.id,
                agent_id=agent.id,
                plan=capability_plan,
            )
        except AgentCapabilitySelectionError as exc:
            raise HTTPException(422, str(exc)) from exc
        tool_count = len(materialized["tools"])
        skill_count = len(materialized["skills"])
    response = _agent_resp(agent, tool_count=tool_count, skill_count=skill_count)
    if capability_plan is not None:
        response.capability_ids = list(capability_plan.selected_catalog_ids)
        response.capability_plan_status = capability_plan.status.value
        response.capability_setup_required = list(capability_plan.setup_required)
        logger.info(
            "Agent capability plan materialized agent=%s entity=%s user=%s "
            "status=%s selected=%s tools=%s skills=%s setup_required=%s",
            agent.id,
            user.entity_id,
            user.id,
            capability_plan.status.value,
            list(capability_plan.selected_catalog_ids),
            tool_count,
            skill_count,
            list(capability_plan.setup_required),
        )
    return response


class AgentGenerateRequest(BaseModel):
    prompt: str


class AgentDraftQuestionsResponse(BaseModel):
    questions: list[str]
    ready: bool


@router.post("/draft-questions", response_model=AgentDraftQuestionsResponse)
async def draft_agent_questions(
    body: AgentGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Clarifying questions for an agent request — powers conversational create.

    ``ready=true`` / empty list means the request is specific enough to build.
    Clarification is a nicety, so any failure degrades to ``ready``.
    """
    from packages.core.services.agent_generator import agent_clarifying_questions

    try:
        questions = await agent_clarifying_questions(
            body.prompt, entity_id=user.entity_id, user_id=user.id,
        )
    except Exception:
        questions = []
    return AgentDraftQuestionsResponse(questions=questions, ready=not questions)


@router.post("/generate", response_model=AgentResponse, status_code=201)
async def generate_new_agent(
    body: AgentGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI-generate an agent (name, persona/system_prompt, ...) from a prompt."""
    from packages.core.services.agent_generator import generate_agent

    try:
        agent = await generate_agent(
            body.prompt,
            user.entity_id,
            db,
            user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return _agent_resp(agent)


@router.post("/generate-stream")
async def generate_new_agent_stream(
    body: AgentGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI-generate an agent, streaming progress as Server-Sent Events.

    Like the skill stream: emitting ``step`` frames keeps the connection alive
    past Cloudflare's 100s 524 timeout and narrates the build. Emits ``step``
    events, then a terminal ``done`` (the agent) or ``error`` frame.
    """
    from packages.core.services.agent_generator import generate_agent_streaming
    from packages.core.services.sse_events import format_sse

    async def event_stream():
        try:
            agent = None
            async for kind, payload in generate_agent_streaming(
                body.prompt,
                user.entity_id,
                db,
                user_id=user.id,
            ):
                if kind == "step":
                    yield format_sse("step", {"label": payload})
                elif kind == "agent":
                    agent = payload
            if agent is None:
                yield format_sse("error", {"message": "Agent generation did not produce an agent"})
                return
            yield format_sse("done", _agent_resp(agent).model_dump(mode="json"))
        except Exception as exc:  # noqa: BLE001 — surface any failure to the client
            yield format_sse("error", {"message": str(exc)})

    lease = await acquire_chat_stream_lease(scope="agent-generate")
    return LeasedStreamingResponse(
        lease.wrap(event_stream()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/generate-draft-stream")
async def generate_agent_draft_stream(
    body: AgentGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI-generate an agent draft, streaming progress without persisting it."""
    from packages.core.services.agent_generator import generate_agent_draft_streaming
    from packages.core.services.sse_events import format_sse

    async def event_stream():
        try:
            draft = None
            async for kind, payload in generate_agent_draft_streaming(
                body.prompt,
                user.entity_id,
                db=db,
                user_id=user.id,
            ):
                if kind == "step":
                    yield format_sse("step", {"label": payload})
                elif kind == "draft":
                    draft = payload
            if draft is None:
                yield format_sse("error", {"message": "Agent generation did not produce a draft"})
                return
            yield format_sse("done", _agent_draft_resp(draft, user.entity_id).model_dump(mode="json"))
        except Exception as exc:  # noqa: BLE001 — surface any failure to the client
            yield format_sse("error", {"message": str(exc)})

    lease = await acquire_chat_stream_lease(scope="agent-draft")
    return LeasedStreamingResponse(
        lease.wrap(event_stream()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{agent_id}/ai-update", response_model=AgentResponse)
async def ai_update_agent_endpoint(
    agent_id: str,
    body: AgentGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply a natural-language change to an existing agent."""
    await _require_agent(db, user, agent_id, Capability.EDIT)
    from packages.core.services.agent_generator import update_agent_via_ai

    try:
        agent = await update_agent_via_ai(
            agent_id, body.prompt, user.entity_id, db, user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return _agent_resp(agent)


@router.get("/deployments", response_model=dict[str, list[AgentDeploymentResponse]])
async def list_agent_deployments(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read deployments for the caller's visible Agent list in one request."""
    agents = await _visible_agents(db, user)
    deployments_by_agent: dict[str, list[AgentDeploymentResponse]] = {
        agent.id: [] for agent in agents
    }
    deployments = await _agent_deployments_for_ids(db, user, list(deployments_by_agent))
    for deployment in deployments:
        deployments_by_agent[deployment.agent_id].append(deployment)
    return deployments_by_agent


@router.get("/{agent_id}", response_model=AgentResponse)
async def get_one_agent(
    agent_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    agent = await _require_agent(db, user, agent_id, Capability.VIEW)
    tool_counts, skill_counts = await _agent_binding_counts(db, [agent.id])
    return _agent_resp(
        agent,
        tool_count=tool_counts.get(agent.id, 0),
        skill_count=skill_counts.get(agent.id, 0),
    )


@router.get("/{agent_id}/runtime/evidence", response_model=list[RuntimeEvidenceResponse])
async def list_agent_runtime_evidence(
    agent_id: str,
    limit: int = Query(default=30, ge=1, le=100),
    evidence_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List runtime evidence attributed to one visible agent."""
    from packages.core.services.runtime_learning import list_runtime_evidence

    await _require_agent(db, user, agent_id, Capability.VIEW)
    rows = await list_runtime_evidence(
        db,
        entity_id=user.entity_id,
        agent_id=agent_id,
        evidence_type=evidence_type,
        status=status,
        limit=limit,
    )
    return [_runtime_evidence_response(row) for row in rows]


@router.get("/{agent_id}/learning-candidates", response_model=list[LearningCandidateResponse])
async def list_agent_learning_candidates(
    agent_id: str,
    limit: int = Query(default=30, ge=1, le=100),
    status: str | None = Query(default=None),
    candidate_type: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List proposed, reviewed, and applied learning attributed to an agent."""
    from packages.core.services.runtime_learning import list_learning_candidates

    await _require_agent(db, user, agent_id, Capability.VIEW)
    status_filter = (status or "").strip()
    if status_filter.lower() in {"", "all", "*"}:
        status_filter = None
    rows = await list_learning_candidates(
        db,
        entity_id=user.entity_id,
        agent_id=agent_id,
        status=status_filter,
        candidate_type=candidate_type,
        limit=limit,
    )
    return [_learning_candidate_response(row) for row in rows]


@router.put("/{agent_id}", response_model=AgentResponse)
async def update_one_agent(
    agent_id: str,
    req: AgentUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(db, user, agent_id, Capability.EDIT)
    scope = collaborator_scope(user)
    if scope is not None and req.config is not None:
        # The new configuration may name only resources of a Workspace this Agent serves.
        refs = payload_references(req.config)
        workspaces = scope & await agent_workspace_ids(db, agent_id=agent_id, entity_id=user.entity_id)
        if not any([
            not await references_outside(db, entity_id=user.entity_id, workspace_id=workspace_id, refs=refs)
            for workspace_id in sorted(workspaces)
        ]):
            raise CollaboratorScopeError()
    try:
        agent = await update_agent(db, agent_id, user.entity_id, **req.model_dump(exclude_none=True))
    except AgentModelUnavailableError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not agent:
        raise HTTPException(404, "Agent not found")
    tool_counts, skill_counts = await _agent_binding_counts(db, [agent.id])
    return _agent_resp(
        agent,
        tool_count=tool_counts.get(agent.id, 0),
        skill_count=skill_counts.get(agent.id, 0),
    )


@router.delete("/{agent_id}", status_code=204)
async def delete_one_agent(
    agent_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(db, user, agent_id, Capability.DELETE)
    try:
        ok = await delete_agent(db, agent_id, user.entity_id)
    except AgentHasActiveWorkspaceMappingsError as exc:
        raise CodedError(
            409,
            code="agents.error.active_workspace_mapping",
            message=str(exc),
        ) from exc
    if not ok:
        raise HTTPException(404, "Agent not found")


# ── Prompt preview / improve ──

@router.post("/preview")
async def preview_prompt(
    req: PromptPreviewRequest,
    user: User = Depends(get_current_user),
):
    """Test or improve an agent prompt using the configured LLM."""
    try:
        content = await preview_agent_prompt(
            entity_id=user.entity_id,
            user_id=user.id,
            system_prompt=req.system_prompt,
            test_message=req.test_message,
        )
        return {"response": content}
    except Exception as e:
        raise HTTPException(500, f"LLM call failed: {e}")


# ── Subscriptions ──

@router.get("/subscriptions/mine", response_model=list[SubscriptionResponse])
async def my_subscriptions(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    subs = await list_subscriptions(db, user.entity_id)
    subs = await _visible_subscriptions(db, subs, user)
    manageable = await _manageable_subscription_ids(db, subs, user)
    return [SubscriptionResponse(
        id=s.id, entity_id=s.entity_id, agent_id=s.agent_id,
        workspace_id=s.workspace_id, owner_user_id=s.owner_user_id,
        name=s.name,
        scope_kind="workspace" if s.workspace_id else "personal",
        can_manage=s.id in manageable,
        custom_prompt=s.custom_prompt, status=s.status,
    ) for s in subs]


@router.post("/subscriptions", response_model=SubscriptionResponse, status_code=201)
async def subscribe(
    req: SubscribeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from packages.core.services.marketplace_resource_links import (
        MarketplaceIdentityConflictError,
    )

    try:
        sub = await subscribe_agent(
            db,
            user.entity_id,
            req.agent_id,
            workspace_id=req.workspace_id,
            custom_prompt=req.custom_prompt,
            owner_user_id=user.id,
        )
    except MarketplaceIdentityConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(404, "Agent not found") from exc
    return SubscriptionResponse(
        id=sub.id, entity_id=sub.entity_id, agent_id=sub.agent_id,
        workspace_id=sub.workspace_id, owner_user_id=sub.owner_user_id,
        name=sub.name,
        scope_kind="workspace" if sub.workspace_id else "personal",
        can_manage=True,
        custom_prompt=sub.custom_prompt, status=sub.status,
    )


@router.delete("/subscriptions/{subscription_id}", status_code=204)
async def unsubscribe(
    subscription_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _owned_subscription(db, subscription_id, user, require_write=True)
    ok = await unsubscribe_agent(db, subscription_id, user.entity_id)
    if not ok:
        raise HTTPException(404, "Subscription not found")


@router.get("/subscriptions/{subscription_id}/workers", response_model=list[SubscriptionWorkerResponse])
async def list_subscription_workers_endpoint(
    subscription_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _owned_subscription(db, subscription_id, user)
    return (await _subscription_workers(db, [subscription_id], user=user)).get(subscription_id, [])


@router.post("/subscriptions/{subscription_id}/workers", response_model=SubscriptionWorkerResponse, status_code=201)
async def bind_subscription_worker_endpoint(
    subscription_id: str,
    req: SubscriptionWorkerBindRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _owned_subscription(db, subscription_id, user, require_write=True)
    worker = (
        await db.execute(
            _user_visible_worker_scope(select(Worker), user).where(
                Worker.id == req.worker_id,
                Worker.status != WorkerStatus.REVOKED,
            )
        )
    ).scalar_one_or_none()
    if not worker:
        raise HTTPException(404, "Worker not found")

    existing_rows = (
        await db.execute(
            select(SubscriptionWorker).where(
                SubscriptionWorker.subscription_id == subscription_id,
            )
        )
    ).scalars().all()
    if req.is_preferred:
        for existing in existing_rows:
            existing.is_preferred = False

    binding = next((row for row in existing_rows if row.worker_id == req.worker_id), None)
    if binding:
        binding.priority = req.priority
        binding.is_preferred = req.is_preferred
    else:
        binding = SubscriptionWorker(
            subscription_id=subscription_id,
            worker_id=req.worker_id,
            priority=req.priority,
            is_preferred=req.is_preferred,
        )
        db.add(binding)

    await db.flush()
    response = _sub_worker_resp(binding, worker)
    await db.commit()
    return response


@router.delete("/subscriptions/{subscription_id}/workers/{worker_id}", status_code=204)
async def unbind_subscription_worker_endpoint(
    subscription_id: str,
    worker_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _owned_subscription(db, subscription_id, user, require_write=True)
    binding = (
        await db.execute(
            select(SubscriptionWorker)
            .join(Worker, Worker.id == SubscriptionWorker.worker_id)
            .where(
                SubscriptionWorker.subscription_id == subscription_id,
                SubscriptionWorker.worker_id == worker_id,
            )
        )
    ).scalar_one_or_none()
    if binding is not None:
        visible_worker = (
            await db.execute(
                _user_visible_worker_scope(select(Worker.id), user).where(Worker.id == worker_id)
            )
        ).scalar_one_or_none()
        if visible_worker is None:
            binding = None
    if not binding:
        raise HTTPException(404, "Worker binding not found")
    await db.delete(binding)
    await db.commit()


@router.get("/{agent_id}/deployments", response_model=list[AgentDeploymentResponse])
async def agent_deployments(
    agent_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(db, user, agent_id, Capability.VIEW)
    return await _agent_deployments_for_ids(db, user, [agent_id])


async def _agent_deployments_for_ids(
    db: AsyncSession,
    user: User,
    agent_ids: list[str],
) -> list[AgentDeploymentResponse]:
    if not agent_ids:
        return []

    # Only the Workspace's name and status are shown; its full row (settings,
    # operating model) repeated per deployment dominated this read.
    rows = (
        await db.execute(
            select(AgentSubscription, Workspace.name, Workspace.status)
            .join(Workspace, Workspace.id == AgentSubscription.workspace_id, isouter=True)
            .where(
                AgentSubscription.entity_id == user.entity_id,
                AgentSubscription.agent_id.in_(agent_ids),
                AgentSubscription.status == "active",
            )
            .order_by(AgentSubscription.created_at.desc())
        )
    ).all()
    visible_subscriptions = await _visible_subscriptions(
        db,
        [sub for sub, _name, _status in rows],
        user,
    )
    visible_subscription_ids = {sub.id for sub in visible_subscriptions}
    rows = [row for row in rows if row[0].id in visible_subscription_ids]
    sub_ids = [sub.id for sub, _name, _status in rows]
    workers_by_sub = await _subscription_workers(db, sub_ids, user=user)
    manageable = await _manageable_subscription_ids(
        db, [sub for sub, _name, _status in rows], user,
    )

    return [
        AgentDeploymentResponse(
            id=sub.id,
            entity_id=sub.entity_id,
            agent_id=sub.agent_id,
            workspace_id=sub.workspace_id,
            owner_user_id=sub.owner_user_id,
            name=sub.name,
            scope_kind="workspace" if sub.workspace_id else "personal",
            can_manage=sub.id in manageable,
            workspace_name=workspace_name,
            workspace_status=workspace_status,
            service_key=sub.service_key,
            custom_prompt=sub.custom_prompt,
            config=sub.config or {},
            status=sub.status,
            workers=workers_by_sub.get(sub.id, []),
            created_at=sub.created_at,
            updated_at=sub.updated_at,
        )
        for sub, workspace_name, workspace_status in rows
    ]


# ── Tool bindings ──

async def _agent_has_mcp_surface(db: AsyncSession, agent_id: str, tools) -> bool:
    """True when the agent binds any MCP-derived tool or an active MCP server."""
    from packages.core.models.mcp import AgentMCPBinding

    if any(str(tool.name or "").startswith("mcp__") for tool in tools):
        return True
    binding_id = (await db.execute(
        select(AgentMCPBinding.id).where(
            AgentMCPBinding.agent_id == agent_id,
            AgentMCPBinding.status == "active",
        ).limit(1)
    )).scalar_one_or_none()
    return binding_id is not None


@router.get("/{agent_id}/tools", response_model=list[ToolResponse])
async def agent_tools(
    agent_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(db, user, agent_id, Capability.VIEW)
    tools = await get_agent_tools(db, agent_id)
    if not await _agent_has_mcp_surface(db, agent_id, tools):
        # No MCP surface bound: skip the actor capability catalog. Building it
        # enumerates every MCP server with per-actor discovery and dominated
        # this endpoint's latency (5-22s in production on 2026-09-11).
        return [
            ToolResponse(
                id=tool.id,
                name=tool.name,
                display_name=tool.display_name,
                description=tool.description,
                category=tool.category,
            )
            for tool in tools
        ]
    catalog = await _actor_agent_capability_catalog(db, user)
    operations = _actor_mcp_operations(catalog)
    actor_tool_names = {
        str(operation.get("tool_name") or "").strip()
        for server_operations in operations.values()
        for operation in server_operations.values()
        if str(operation.get("tool_name") or "").strip()
    }
    public_tools = [
        ToolResponse(
            id=tool.id,
            name=tool.name,
            display_name=tool.display_name,
            description=tool.description,
            category=tool.category,
        )
        for tool in tools
        if not (
            str(tool.name or "").startswith("mcp__")
            and str(tool.name or "") in actor_tool_names
        )
    ]
    refs = await get_agent_mcp_action_refs(
        db,
        agent_id=agent_id,
        available_actions_by_server={
            server_key: set(actions)
            for server_key, actions in operations.items()
        },
    )
    return [
        *public_tools,
        *(
            _mcp_action_tool_response(
                server_key=ref.server_key,
                action=ref.action,
                operation=operations.get(ref.server_key, {}).get(ref.action),
            )
            for ref in refs
        ),
    ]


@router.post("/{agent_id}/tools", status_code=200)
async def bind_agent_tools(
    agent_id: str,
    req: ToolBindRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(db, user, agent_id, Capability.EDIT)
    action_refs = [
        ref
        for tool_id in req.tool_ids
        if (ref := AgentMCPActionToolIdFactory.parse(tool_id)) is not None
    ]
    database_tool_ids = [
        tool_id
        for tool_id in req.tool_ids
        if AgentMCPActionToolIdFactory.parse(tool_id) is None
    ]
    operations: dict = {}
    if action_refs:
        operations = _actor_mcp_operations(await _actor_agent_capability_catalog(db, user))
        invalid = [
            f"{ref.server_key}:{ref.action}"
            for ref in action_refs
            if ref.action not in operations.get(ref.server_key, {})
        ]
        if invalid:
            raise HTTPException(
                400,
                "Unknown or inaccessible MCP actions: " + ", ".join(invalid),
            )
    try:
        async with one_agent_access_change(db, agent_id):
            count = await bind_tools(db, agent_id, database_tool_ids)
            count += await update_agent_mcp_action_refs(
                db,
                agent_id=agent_id,
                refs=action_refs,
                bind=True,
                available_actions_by_server={
                    server_key: set(actions)
                    for server_key, actions in operations.items()
                },
            )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"bound": count}


@router.delete("/{agent_id}/tools", status_code=200)
async def unbind_agent_tools(
    agent_id: str,
    req: ToolBindRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_agent(db, user, agent_id, Capability.EDIT)
    action_refs = [
        ref
        for tool_id in req.tool_ids
        if (ref := AgentMCPActionToolIdFactory.parse(tool_id)) is not None
    ]
    database_tool_ids = [
        tool_id
        for tool_id in req.tool_ids
        if AgentMCPActionToolIdFactory.parse(tool_id) is None
    ]
    operations = (
        _actor_mcp_operations(await _actor_agent_capability_catalog(db, user)) if action_refs else {}
    )
    try:
        async with one_agent_access_change(db, agent_id):
            count = await unbind_tools(db, agent_id, database_tool_ids)
            count += await update_agent_mcp_action_refs(
                db,
                agent_id=agent_id,
                refs=action_refs,
                bind=False,
                available_actions_by_server={
                    server_key: set(actions)
                    for server_key, actions in operations.items()
                },
            )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"unbound": count}


# ── Tool definitions ──

@router.get("/tools/catalog", response_model=list[ToolResponse])
async def tool_catalog(
    include_inactive: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    tools = await list_tool_definitions(db, include_inactive=include_inactive)
    return [
        ToolResponse(
            id=t.id,
            name=t.name,
            display_name=t.display_name,
            description=t.description,
            category=t.category,
            status=t.status,
        )
        for t in tools
    ]


@router.get("/tools/all", response_model=list[ToolResponse])
async def all_tools_for_agent_create(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    catalog = await _actor_agent_capability_catalog(db, user)
    tools = await list_tool_definitions(db, include_inactive=True)
    operations = _actor_mcp_operations(catalog)
    actor_tool_names = {
        str(operation.get("tool_name") or "").strip()
        for server_operations in operations.values()
        for operation in server_operations.values()
        if str(operation.get("tool_name") or "").strip()
    }
    public_tools = [
        ToolResponse(
            id=t.id,
            name=t.name,
            display_name=t.display_name,
            description=t.description,
            category=t.category,
            status=t.status,
        )
        for t in tools
        if not (
            str(t.name or "").startswith("mcp__")
            and str(t.name or "") in actor_tool_names
        )
    ]
    return [
        *public_tools,
        *(
            _mcp_action_tool_response(
                server_key=server_key,
                action=action,
                operation=operation,
            )
            for server_key, server_operations in sorted(operations.items())
            for action, operation in sorted(server_operations.items())
        ),
    ]
