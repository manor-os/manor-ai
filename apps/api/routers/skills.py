"""Skill endpoints — CRUD, invocation."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.ai.runtime import (
    runtime_assistant_stream_error_content,
    runtime_invoke_skill,
)
from packages.core.ai.runtime.capability_search import SKILL_DESCRIPTION_MAX_CHARS
from packages.core.database import get_db
from packages.core.models.permission import Capability, ResourceType, Visibility
from packages.core.models.scheduler import ScheduledJob
from packages.core.models.skill import AgentSkillBinding, Skill
from packages.core.models.user import User
from packages.core.models.workspace import Agent, AgentSubscription, Workspace
from packages.core.revisions import StaleRevisionError
from packages.core.services.resource_access import (
    ResourceDescriptor,
    is_read_capability,
    user_can_access_resource,
)
from packages.core.services.workspace_access import user_can_write_workspace_id
from packages.core.services.skill_service import (
    list_skills, get_skill, create_skill,
    update_skill, delete_skill,
    list_agent_skill_bindings, list_available_skills_for_agent,
    bind_skill_to_agent, unbind_skill_from_agent,
)
from packages.core.services.skill_generator import (
    generate_skill as ai_generate_skill,
    generate_skill_streaming as ai_generate_skill_streaming,
    update_skill as ai_update_skill,
)
from packages.core.services.sse_events import format_sse
from packages.core.services.github_skill_installer import install_from_github
from apps.api.deps import get_current_user
from apps.api.errors import CodedError
from apps.api.catalog import CatalogResponse, catalog_response
from apps.api.streaming_concurrency import LeasedStreamingResponse, acquire_chat_stream_lease

router = APIRouter(prefix="/api/v1/skills", tags=["skills"])


async def _require_writable_agent(db: AsyncSession, user: User, agent_id: str) -> Agent:
    """Authorize mutating an agent's skill bindings.

    Binding a skill changes the *agent*, so the agent is the resource being
    written. ``unbind_skill_from_agent`` takes no entity argument at all, which
    left these two endpoints with no ownership check of any kind.
    """
    agent = (
        await db.execute(select(Agent).where(Agent.id == agent_id).limit(1))
    ).scalar_one_or_none()
    if not agent or not agent.entity_id:
        raise HTTPException(404, "Agent not found")

    descriptor = ResourceDescriptor.from_row(agent, ResourceType.AGENT)
    if await user_can_access_resource(
        db,
        descriptor=descriptor,
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
        capability=Capability.EDIT,
    ):
        return agent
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


async def _require_skill(
    db: AsyncSession,
    user: User,
    skill_id: str,
    capability: str = Capability.VIEW,
) -> Skill:
    """Load a skill and authorize the caller through the unified gateway.

    Platform skills (``entity_id IS NULL``) are the catalog every entity sees:
    readable by all, writable by none. That was already the effective
    behaviour, but only as a side effect of ``skill.entity_id != entity_id``
    being trivially true for NULL — here it is an explicit rule, and writes
    fail loudly instead of silently returning None.

    A failed read yields 404 so the endpoint never confirms a skill the caller
    cannot see exists; a failed write on a readable skill yields 403.
    """
    skill = await get_skill(db, skill_id)
    if not skill:
        raise HTTPException(404, "Skill not found")

    if skill.entity_id is None:
        if is_read_capability(capability):
            return skill
        raise HTTPException(403, "Platform skills are read-only")

    descriptor = ResourceDescriptor.from_row(skill, ResourceType.SKILL)
    if await user_can_access_resource(
        db,
        descriptor=descriptor,
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
        capability=capability,
    ):
        return skill

    if is_read_capability(capability):
        raise HTTPException(404, "Skill not found")
    if await user_can_access_resource(
        db,
        descriptor=descriptor,
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
        capability=Capability.VIEW,
    ):
        raise HTTPException(403, "Insufficient permissions for this skill")
    raise HTTPException(404, "Skill not found")


# ── Schemas ──

class SkillResponse(BaseModel):
    id: str
    entity_id: str | None = None
    name: str
    slug: str | None = None
    display_name: str | None = None
    description: str | None = None
    system_prompt: str
    tools: list[str] = []
    input_schema: dict = {}
    output_format: str = "text"
    category: str | None = None
    tags: list[str] = []
    is_public: bool = False
    version: str = "1.0.0"
    # Moves on every save; send it back as ``expected_edit_version``.
    edit_version: int = 1
    config: dict = {}
    status: str = "active"
    env_vars: list[dict] = []
    credentials_configured: bool = False
    type: str = ""
    scripts: dict[str, str] = {}
    requirements: str = ""
    usage_summary: str = ""
    example_scenarios: list[str] = []
    examples: list[dict] = []
    bindings: list[dict] = []


class SkillCreateRequest(BaseModel):
    name: str
    system_prompt: str
    slug: str = ""
    display_name: str = ""
    # Callers read only this before invoking the skill; search shows it whole.
    description: str = Field("", max_length=SKILL_DESCRIPTION_MAX_CHARS)
    tools: list[str] = []
    input_schema: dict = {}
    output_format: str = "text"
    category: str = ""
    tags: list[str] = []
    is_public: bool = False
    version: str = "1.0.0"
    config: dict = {}
    type: str = ""
    scripts: dict[str, str] = {}
    requirements: str = ""
    extra_files: dict[str, str] = {}
    # Scope. A null workspace keeps the skill shared entity-wide; naming one
    # binds it to that workspace's membership rules.
    workspace_id: str | None = None
    visibility: str = Visibility.ENTITY


class SkillUpdateRequest(BaseModel):
    name: str | None = None
    system_prompt: str | None = None
    slug: str | None = None
    display_name: str | None = None
    description: str | None = Field(None, max_length=SKILL_DESCRIPTION_MAX_CHARS)
    tools: list[str] | None = None
    input_schema: dict | None = None
    output_format: str | None = None
    category: str | None = None
    tags: list[str] | None = None
    is_public: bool | None = None
    version: str | None = None
    config: dict | None = None
    type: str | None = None
    scripts: dict[str, str] | None = None
    requirements: str | None = None
    extra_files: dict[str, str] | None = None
    # The ``edit_version`` this edit started from; the save is refused with
    # 409 if the Skill has been saved since. Omitted, the save applies as before.
    expected_edit_version: int | None = Field(None, ge=1)


class SkillGenerateRequest(BaseModel):
    prompt: str
    category: str | None = None


class GitHubInstallRequest(BaseModel):
    github_url: str


class SkillAIUpdateRequest(BaseModel):
    prompt: str


class InvokeRequest(BaseModel):
    # Accept either a free-form string OR a structured dict matching the
    # skill's input_schema. Dicts are JSON-serialized before being passed
    # to the LLM as the user message — most skills' system prompts are
    # written to expect JSON anyway.
    input: str | dict
    # Exact Knowledge IDs only. The gateway resolves and reauthorizes each
    # Document; a caller-supplied URL or server path is not a file grant.
    reference_document_ids: list[str] = Field(default_factory=list)


class InvokeResponse(BaseModel):
    skill: str
    content: str
    usage: dict = {}
    tools_used: list = []
    rounds: int = 0
    stop_reason: str = ""


class BatchImportSkillItem(BaseModel):
    name: str
    prompt: str
    description: str = ""
    tags: list[str] = []
    is_public: bool = False
    version: str = "1.0.0"
    id: str | None = None


class BatchImportRequest(BaseModel):
    skills: list[BatchImportSkillItem]


class BatchImportResponse(BaseModel):
    imported: int
    skipped: int
    failed: int


def _iso(value) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def _clean_dict(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if v not in (None, "", [], {})}


# Earlier versions copied saved credential values into Skill.config under this
# key. Skill rows are read by every member, and public ones by other companies.
SKILL_CREDENTIAL_VALUES_KEY = "env_var_values"


def _to_response(skill, *, bindings: list[dict] | None = None) -> dict:
    cfg = {k: v for k, v in (skill.config or {}).items() if k != SKILL_CREDENTIAL_VALUES_KEY}
    env_vars = cfg.get("env_vars") or []
    credentials_configured = bool(cfg.get("credentials_configured", False))
    return {
        "id": skill.id,
        "entity_id": skill.entity_id,
        "name": skill.name,
        "slug": skill.slug,
        "display_name": skill.display_name,
        "description": skill.description,
        "system_prompt": skill.system_prompt,
        "tools": skill.tools or [],
        "input_schema": skill.input_schema or {},
        "output_format": skill.output_format or "text",
        "category": skill.category,
        "tags": skill.tags or [],
        "is_public": skill.is_public,
        "version": skill.version or "1.0.0",
        "edit_version": int(getattr(skill, "edit_version", None) or 1),
        "config": cfg,
        "status": skill.status,
        "env_vars": env_vars,
        "credentials_configured": credentials_configured,
        "type": cfg.get("type") or "",
        "scripts": cfg.get("scripts") or {},
        "requirements": cfg.get("requirements") or "",
        "usage_summary": cfg.get("usage_summary") or "",
        "example_scenarios": cfg.get("example_scenarios") or [],
        "examples": cfg.get("examples") or [],
        "bindings": bindings or [],
    }


async def _binding_contexts_for_skills(
    db: AsyncSession,
    skills: list[Skill],
    *,
    entity_id: str,
    user: User | None = None,
) -> dict[str, list[dict]]:
    """Return display-ready provenance for agent/workspace/automation skill use."""
    from packages.core.services.skill_service import builtin_skill_copy_sources

    skill_ids = [skill.id for skill in skills if getattr(skill, "id", None)]
    contexts: dict[str, list[dict]] = {skill_id: [] for skill_id in skill_ids}
    if not skill_ids:
        return contexts

    builtin_ids = [
        skill.id for skill in skills
        if skill.entity_id is None and (skill.config or {}).get("source") == "builtin"
    ]
    visible_copies = []
    if builtin_ids and user is not None:
        copies = (await db.execute(select(Skill).where(
            Skill.entity_id == entity_id,
            Skill.status == "active",
            Skill.config["source"].as_string() == "marketplace",
            Skill.config["source_skill_id"].as_string().in_(builtin_ids),
        ))).scalars().all()
        for copy in copies:
            if copy.id in skill_ids or await user_can_access_resource(
                db, descriptor=ResourceDescriptor.from_row(copy, ResourceType.SKILL),
                entity_id=entity_id, user_id=user.id, role=getattr(user, "role", None),
                capability=Capability.VIEW,
            ):
                visible_copies.append(copy)
    legacy_copies = builtin_skill_copy_sources([*skills, *visible_copies])
    skill_ids = list(set(skill_ids) | set(legacy_copies))

    rows = (await db.execute(
        select(AgentSkillBinding, Agent)
        .join(Agent, Agent.id == AgentSkillBinding.agent_id)
        .where(
            AgentSkillBinding.skill_id.in_(skill_ids),
            AgentSkillBinding.status == "active",
            Agent.entity_id == entity_id,
            Agent.status == "active",
        )
        .order_by(AgentSkillBinding.id)
    )).all()

    agent_ids = {agent.id for _binding, agent in rows if agent and agent.id}
    automation_agent_ids = {
        str((skill.config or {}).get("agent_id"))
        for skill in skills
        if (skill.config or {}).get("agent_id")
    }
    all_agent_ids = {agent_id for agent_id in (agent_ids | automation_agent_ids) if agent_id}
    agent_by_id: dict[str, Agent] = {
        agent.id: agent
        for _binding, agent in rows
        if agent and agent.id
    }
    if automation_agent_ids - set(agent_by_id):
        extra_agents = (await db.execute(
            select(Agent).where(
                Agent.id.in_(automation_agent_ids - set(agent_by_id)),
                Agent.entity_id == entity_id,
            )
        )).scalars().all()
        agent_by_id.update({agent.id: agent for agent in extra_agents})

    subscription_rows = []
    if all_agent_ids:
        subscription_rows = (await db.execute(
            select(AgentSubscription, Workspace)
            .join(Workspace, Workspace.id == AgentSubscription.workspace_id)
            .where(
                AgentSubscription.agent_id.in_(all_agent_ids),
                AgentSubscription.entity_id == entity_id,
                AgentSubscription.status == "active",
                Workspace.entity_id == entity_id,
                Workspace.status.in_(("active", "paused")),
                Workspace.deleted_at.is_(None),
            )
            .order_by(AgentSubscription.id)
        )).all()
    subscriptions_by_agent: dict[str, list[tuple[AgentSubscription, Workspace]]] = {}
    workspace_by_id: dict[str, Workspace] = {}
    for subscription, workspace in subscription_rows:
        subscriptions_by_agent.setdefault(subscription.agent_id, []).append((subscription, workspace))
        workspace_by_id[workspace.id] = workspace

    config_workspace_ids = {
        str(value)
        for binding, _agent in rows
        for raw in _binding_config_contexts(binding.config)
        for value in [raw.get("workspace_id")]
        if value
    } | {
        str((skill.config or {}).get("workspace_id"))
        for skill in skills
        if (skill.config or {}).get("workspace_id")
    }
    missing_workspace_ids = config_workspace_ids - set(workspace_by_id)
    if missing_workspace_ids:
        extra_workspaces = (await db.execute(
            select(Workspace).where(
                Workspace.id.in_(missing_workspace_ids),
                Workspace.entity_id == entity_id,
            )
        )).scalars().all()
        workspace_by_id.update({workspace.id: workspace for workspace in extra_workspaces})

    job_refs = {
        str(value)
        for skill in skills
        for value in [
            (skill.config or {}).get("scheduled_job_id"),
            (skill.config or {}).get("scheduled_job_pk"),
        ]
        if value
    }
    jobs_by_ref: dict[str, ScheduledJob] = {}
    if job_refs:
        jobs = (await db.execute(
            select(ScheduledJob).where(
                ScheduledJob.entity_id == entity_id,
                or_(ScheduledJob.job_id.in_(job_refs), ScheduledJob.id.in_(job_refs)),
            )
        )).scalars().all()
        for job in jobs:
            jobs_by_ref[job.job_id] = job
            jobs_by_ref[job.id] = job

    for binding, agent in rows:
        display_skill_id = legacy_copies.get(binding.skill_id, binding.skill_id)
        raw_contexts = _binding_config_contexts(binding.config)
        if not raw_contexts:
            raw_contexts = [{}]
        for raw_context in raw_contexts:
            context = _display_binding_context(
                binding=binding,
                agent=agent,
                raw_context=raw_context,
                workspace_by_id=workspace_by_id,
            )
            contexts.setdefault(display_skill_id, []).append(context)

        if not any(raw.get("workspace_id") for raw in raw_contexts):
            for subscription, workspace in subscriptions_by_agent.get(agent.id, [])[:5]:
                contexts.setdefault(display_skill_id, []).append(_clean_dict({
                    "binding_id": binding.id,
                    "binding_type": "agent_skill_binding",
                    "source": "agent_subscription",
                    "agent_id": agent.id,
                    "agent_name": agent.name,
                    "workspace_id": workspace.id,
                    "workspace_name": workspace.name,
                    "service_key": subscription.service_key,
                    "created_at": _iso(binding.created_at),
                }))

    for skill in skills:
        automation_context = _skill_automation_context(
            skill,
            agent_by_id=agent_by_id,
            workspace_by_id=workspace_by_id,
            jobs_by_ref=jobs_by_ref,
        )
        if automation_context:
            contexts.setdefault(skill.id, []).append(automation_context)

    return {skill_id: _dedupe_contexts(items) for skill_id, items in contexts.items()}


def _binding_config_contexts(config: dict | None) -> list[dict]:
    if not isinstance(config, dict):
        return []
    raw_contexts = config.get("contexts")
    if isinstance(raw_contexts, list):
        return [dict(item) for item in raw_contexts if isinstance(item, dict)]
    if isinstance(raw_contexts, dict):
        return [dict(raw_contexts)]
    return [dict(config)] if config else []


def _display_binding_context(
    *,
    binding: AgentSkillBinding,
    agent: Agent,
    raw_context: dict,
    workspace_by_id: dict[str, Workspace],
) -> dict:
    workspace_id = str(raw_context.get("workspace_id") or "") or None
    workspace = workspace_by_id.get(workspace_id or "")
    return _clean_dict({
        "binding_id": binding.id,
        "binding_type": raw_context.get("binding_type") or "agent_skill_binding",
        "source": raw_context.get("source") or "agent_skill_binding",
        "agent_id": agent.id,
        "agent_name": raw_context.get("agent_name") or agent.name,
        "workspace_id": workspace_id,
        "workspace_name": raw_context.get("workspace_name") or (workspace.name if workspace else None),
        "service_key": raw_context.get("service_key"),
        "automation_id": raw_context.get("automation_id"),
        "automation_name": raw_context.get("automation_name"),
        "match": raw_context.get("match"),
        "requested_skill": raw_context.get("requested_skill"),
        "created_at": _iso(binding.created_at),
    })


def _skill_automation_context(
    skill: Skill,
    *,
    agent_by_id: dict[str, Agent],
    workspace_by_id: dict[str, Workspace],
    jobs_by_ref: dict[str, ScheduledJob],
) -> dict | None:
    cfg = skill.config or {}
    job_ref = str(cfg.get("scheduled_job_id") or cfg.get("scheduled_job_pk") or "")
    if cfg.get("source") != "scheduled_job" and not job_ref:
        return None
    job = jobs_by_ref.get(job_ref)
    agent_id = str(cfg.get("agent_id") or (job.agent_id if job else "") or "")
    workspace_id = str(cfg.get("workspace_id") or (job.workspace_id if job else "") or "")
    agent = agent_by_id.get(agent_id)
    workspace = workspace_by_id.get(workspace_id)
    return _clean_dict({
        "binding_type": "automation_skill",
        "source": "scheduled_job",
        "automation_id": cfg.get("scheduled_job_id") or (job.job_id if job else None),
        "automation_pk": cfg.get("scheduled_job_pk") or (job.id if job else None),
        "automation_name": cfg.get("automation_name") or (job.name if job else None),
        "agent_id": agent_id,
        "agent_name": agent.name if agent else None,
        "workspace_id": workspace_id,
        "workspace_name": workspace.name if workspace else None,
        "match": {"type": cfg.get("generation_source") or "automation_generated"},
    })


def _dedupe_contexts(items: list[dict]) -> list[dict]:
    deduped: list[dict] = []
    seen: set[str] = set()
    for item in items:
        key = "|".join(str(item.get(part) or "") for part in (
            "binding_id",
            "source",
            "agent_id",
            "workspace_id",
            "automation_id",
            "service_key",
        ))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


async def _skill_list_response(
    db: AsyncSession,
    user: User,
    *,
    category: str | None = None,
    include_platform: bool = False,
) -> list[SkillResponse]:
    """List skills for the current entity + platform skills."""
    from packages.core.services.skill_service import builtin_skill_copy_sources

    skills = await list_skills(db, user.entity_id, category=category)
    legacy_copies = builtin_skill_copy_sources(skills)
    if not include_platform:
        skills = [s for s in skills if s.entity_id == user.entity_id and s.id not in legacy_copies]
    else:
        # Optional built-in plugin Skills are platform-owned, but they must not
        # appear in user-facing pickers while that user has the plugin disabled.
        from packages.core.services.builtin_plugin_service import (
            builtin_plugin_is_enabled,
            builtin_plugin_key_for_skill,
            load_user_builtin_plugin_preferences,
        )

        plugin_preferences = await load_user_builtin_plugin_preferences(db, user.id)
        skills = [
            skill
            for skill in skills
            if not (plugin_key := builtin_plugin_key_for_skill(skill))
            or builtin_plugin_is_enabled(plugin_key, plugin_preferences)
        ]
    # Platform skills stay visible to everyone; entity skills go through the
    # gateway so private and workspace-scoped ones drop out of the list.
    visible: list[Skill] = []
    for candidate in skills:
        if candidate.entity_id is None:
            visible.append(candidate)
            continue
        if await user_can_access_resource(
            db,
            descriptor=ResourceDescriptor.from_row(candidate, ResourceType.SKILL),
            entity_id=user.entity_id,
            user_id=user.id,
            role=getattr(user, "role", None),
            capability=Capability.VIEW,
        ):
            visible.append(candidate)
    skills = visible
    bindings = await _binding_contexts_for_skills(db, list(skills), entity_id=user.entity_id, user=user)
    return [
        SkillResponse(**_to_response(s, bindings=bindings.get(s.id, [])))
        for s in skills if s.id not in legacy_copies
    ]


# ── Endpoints ──

@router.get("", response_model=list[SkillResponse])
async def list_skills_endpoint(
    category: str = Query(None),
    include_platform: bool = Query(False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _skill_list_response(db, user, category=category, include_platform=include_platform)


@router.get("/catalog", response_model=CatalogResponse[SkillResponse])
async def skill_catalog(
    known_version: str | None = Query(None),
    category: str | None = Query(None),
    include_platform: bool = Query(False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    items = await _skill_list_response(db, user, category=category, include_platform=include_platform)
    return catalog_response(
        items, catalog="skills", user=user,
        filters={"category": category or "", "include_platform": include_platform},
        known_version=known_version,
    )


def _bundle_paths(cfg: dict) -> list[str]:
    """Relative paths of every bundled file recorded in config."""
    paths: set[str] = set()
    scripts = cfg.get("scripts")
    if isinstance(scripts, dict):
        for name in scripts:
            n = str(name).replace("\\", "/").lstrip("/")
            if n:
                paths.add(n if n.startswith("scripts/") else f"scripts/{n}")
    extras = cfg.get("extra_files")
    if isinstance(extras, dict):
        for rel in extras:
            r = str(rel).replace("\\", "/").lstrip("/")
            if r:
                paths.add(r)
    return sorted(paths)


@router.post("", response_model=SkillResponse, status_code=201)
async def create_skill_endpoint(
    body: SkillCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new skill."""
    config = dict(body.config)
    if body.type:
        config["type"] = body.type
    if body.scripts:
        config["scripts"] = body.scripts
    if body.requirements:
        config["requirements"] = body.requirements
    if body.extra_files:
        config["extra_files"] = {
            **dict(config.get("extra_files") or {}),
            **body.extra_files,
        }
    if (body.scripts or body.extra_files) and "extra_file_paths" not in config:
        config["extra_file_paths"] = _bundle_paths(config)

    if body.workspace_id and not await user_can_write_workspace_id(
        db,
        workspace_id=body.workspace_id,
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
    ):
        raise HTTPException(403, "Cannot create a skill in this workspace")

    skill = await create_skill(
        db,
        entity_id=user.entity_id,
        name=body.name,
        system_prompt=body.system_prompt,
        owner_user_id=user.id,
        workspace_id=body.workspace_id,
        visibility=body.visibility,
        slug=body.slug or None,
        display_name=body.display_name or None,
        description=body.description or None,
        tools=body.tools,
        input_schema=body.input_schema,
        output_format=body.output_format,
        category=body.category or None,
        tags=body.tags,
        is_public=body.is_public,
        version=body.version,
        config=config,
    )
    return _to_response(skill)


@router.post("/generate", response_model=SkillResponse, status_code=201)
async def generate_skill_endpoint(
    body: SkillGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI-generate a skill from a natural-language prompt."""
    try:
        skill = await ai_generate_skill(
            prompt=body.prompt,
            entity_id=user.entity_id,
            db=db,
            category=body.category,
            owner_user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return _to_response(skill)


@router.post("/generate-stream")
async def generate_skill_stream_endpoint(
    body: SkillGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI-generate a skill, streaming progress as Server-Sent Events.

    Generation can take well over a minute; a plain request hits Cloudflare's
    100s origin timeout (524). Streaming ``step`` frames keeps the connection
    alive and lets the UI narrate what the AI is doing. Emits ``step`` events
    while working, then a terminal ``done`` (the skill) or ``error`` frame.
    """
    async def event_stream():
        try:
            skill = None
            async for kind, payload in ai_generate_skill_streaming(
                prompt=body.prompt,
                entity_id=user.entity_id,
                db=db,
                category=body.category,
                owner_user_id=user.id,
            ):
                if kind == "step":
                    yield format_sse("step", {"label": payload})
                elif kind == "skill":
                    skill = payload
            if skill is None:
                yield format_sse("error", {"message": "Skill generation did not produce a skill"})
                return
            yield format_sse("done", _to_response(skill))
        except Exception as exc:  # noqa: BLE001 — surface any failure to the client
            yield format_sse("error", {"message": str(exc)})

    lease = await acquire_chat_stream_lease(scope="skill-generate")
    return LeasedStreamingResponse(
        lease.wrap(event_stream()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class DraftQuestionsResponse(BaseModel):
    questions: list[str]
    ready: bool


@router.post("/draft-questions", response_model=DraftQuestionsResponse)
async def draft_skill_questions_endpoint(
    body: SkillGenerateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Clarifying questions for a skill request — powers conversational create.

    Returns up to 3 questions (``ready=true`` / empty list means the request is
    already specific enough to generate). Clarification is a nicety, so any
    failure degrades to ``ready`` rather than blocking creation.
    """
    from packages.core.ai.runtime import runtime_skill_clarifying_questions

    try:
        questions = await runtime_skill_clarifying_questions(
            body.prompt, entity_id=user.entity_id,
            user_id=user.id,
        )
    except Exception:
        questions = []
    return DraftQuestionsResponse(questions=questions, ready=not questions)


@router.post("/install-github", response_model=SkillResponse, status_code=201)
async def install_github_skill_endpoint(
    body: GitHubInstallRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Install a skill from a GitHub repository URL."""
    try:
        skill = await install_from_github(
            url=body.github_url,
            entity_id=user.entity_id,
            db=db,
        )
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return _to_response(skill)


@router.post("/{skill_id}/ai-update", response_model=SkillResponse)
async def ai_update_skill_endpoint(
    skill_id: str,
    body: SkillAIUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI-powered skill update from a natural-language change description."""
    await _require_skill(db, user, skill_id, Capability.EDIT)
    try:
        skill = await ai_update_skill(
            skill_id=skill_id,
            change_description=body.prompt,
            entity_id=user.entity_id,
            user_id=user.id,
            db=db,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    return _to_response(skill)


# ── Skill Credential Endpoints ──

class SkillCredentialRequest(BaseModel):
    values: dict[str, str]


@router.put("/{skill_id}/credentials", response_model=SkillResponse)
async def save_skill_credentials(
    skill_id: str,
    body: SkillCredentialRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Save credential values for a skill's env_vars.

    Values are stored in MinIO (skills/{entity_id}/{skill_id}/credentials.json)
    and the DB config is updated with credential status flags only (no raw values).
    """
    skill = await _require_skill(db, user, skill_id, Capability.EDIT)

    cfg = dict(skill.config or {})
    env_vars = cfg.get("env_vars") or []

    # Saved values are never sent back to the client, so a blank field means
    # "keep what is stored", not "clear it".
    submitted = {name: value for name, value in body.values.items() if value.strip()}
    legacy = cfg.get(SKILL_CREDENTIAL_VALUES_KEY)
    stored = (
        {name: value for name, value in legacy.items() if isinstance(value, str)}
        if isinstance(legacy, dict) else {}
    )
    if skill.entity_id:
        from packages.core.services.skill_file_storage import load_skill_credentials

        stored.update(load_skill_credentials(
            skill.entity_id, skill_id, skill_dir=cfg.get("minio_dir") or None, config=cfg,
        ))
    values = {**stored, **submitted}

    if env_vars:
        required_names = {v["name"] for v in env_vars if isinstance(v, dict) and v.get("required", True)}
        credentials_configured = all(
            values.get(name, "").strip() for name in required_names
        )
    else:
        credentials_configured = True

    # Drop the legacy copy only after storage confirms the replacement.
    saved = False
    if skill.entity_id:
        try:
            from packages.core.services.skill_file_storage import save_skill_credentials as _minio_save_creds
            saved = _minio_save_creds(
                skill.entity_id, skill_id, values,
                skill_dir=cfg.get("minio_dir") or None,
                config=cfg,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                "MinIO credential save failed skill=%s: %s", skill_id, exc
            )
    if not saved:
        raise HTTPException(503, "Credential storage is unavailable. The saved credentials were kept; try again.")

    # The row records only whether credentials are configured. Raw values live
    # in skill storage; a copy left here by an earlier version is dropped.
    previously_configured = (skill.config or {}).get("credentials_configured")
    cfg["credentials_configured"] = credentials_configured
    cfg.pop(SKILL_CREDENTIAL_VALUES_KEY, None)
    skill.config = cfg
    db.add(skill)
    if submitted or previously_configured != credentials_configured:
        from packages.core.revisions import bump_revision

        # Only that the credentials changed, never their values; not revertible.
        await bump_revision(
            db, skill, patch={"credentials": "updated"}, before={"credentials": None},
            summary="Updated the skill's saved credentials",
        )
    await db.commit()
    await db.refresh(skill)
    return _to_response(skill)


# ── Single skill by ID (must come after all fixed-path routes) ──

@router.get("/{skill_id}", response_model=SkillResponse)
async def get_skill_endpoint(
    skill_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a skill by ID."""
    skill = await _require_skill(db, user, skill_id, Capability.VIEW)
    bindings = await _binding_contexts_for_skills(db, [skill], entity_id=user.entity_id, user=user)
    return _to_response(skill, bindings=bindings.get(skill.id, []))


@router.put("/{skill_id}", response_model=SkillResponse)
async def update_skill_endpoint(
    skill_id: str,
    body: SkillUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update a skill."""
    await _require_skill(db, user, skill_id, Capability.EDIT)
    updates = body.model_dump(exclude_none=True)
    expected_edit_version = updates.pop("expected_edit_version", None)

    # Merge type/scripts/requirements/extra_files into config so they persist.
    # scripts/extra_files use REPLACE semantics — the file editor sends the
    # full bundle, so an omitted file is a deletion.
    extra_config_keys = ("type", "scripts", "requirements", "extra_files")
    extra_config: dict = {}
    for key in extra_config_keys:
        if key in updates:
            extra_config[key] = updates.pop(key)

    removed_paths: list[str] = []
    if extra_config:
        # Load current config and patch only the supplied keys
        existing = await get_skill(db, skill_id)
        if existing and (existing.entity_id is None or existing.entity_id == user.entity_id):
            old_config = dict(existing.config or {})
            merged = dict(old_config)
            merged.update(extra_config)
            if "scripts" in extra_config or "extra_files" in extra_config:
                new_paths = _bundle_paths(merged)
                merged["extra_file_paths"] = new_paths
                removed_paths = sorted(set(_bundle_paths(old_config)) - set(new_paths))
            updates["config"] = merged

    try:
        skill = await update_skill(
            db, skill_id, user.entity_id, expected_edit_version=expected_edit_version, **updates,
        )
    except StaleRevisionError as exc:
        raise CodedError(
            409,
            code="skill.error.edited_elsewhere",
            message=(
                f"This Skill was saved by someone else after edit version {exc.expected} "
                f"(it is now at {exc.actual}). Load it again and reapply your change."
            ),
            vars={"expected": exc.expected, "actual": exc.actual},
        ) from exc
    if not skill:
        raise HTTPException(404, "Skill not found or not owned by your entity")

    # Deleted bundle files must also leave MinIO, or /files resurrects them.
    if removed_paths and skill.entity_id:
        try:
            from packages.core.services.skill_file_storage import delete_skill_paths
            cfg = skill.config or {}
            delete_skill_paths(
                skill.entity_id, skill_id, removed_paths,
                skill_dir=cfg.get("minio_dir") or None,
                config=cfg,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                "MinIO bundle-file delete failed skill=%s: %s", skill_id, exc
            )

    bindings = await _binding_contexts_for_skills(db, [skill], entity_id=user.entity_id, user=user)
    return _to_response(skill, bindings=bindings.get(skill.id, []))


@router.get("/{skill_id}/files")
async def get_skill_files(
    skill_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the full skill bundle (prompt + extra files).

    Entity skills load from MinIO with a fallback to the config JSONB copy
    (dev/CI environments without MinIO). Platform/built-in skills load from
    their packaged on-disk directory. The ``files`` key is the canonical map
    the skill viewer renders (``SKILL.md`` at the root plus every bundled
    file); ``skipped_files`` lists binary/oversized entries that are listed
    but not previewable.
    """
    skill = await _require_skill(db, user, skill_id, Capability.VIEW)
    if skill.entity_id is not None and skill.entity_id != user.entity_id:
        raise HTTPException(404, "Skill not found")

    from packages.core.services.skill_file_storage import (
        load_skill_prompt as _load_prompt,
        load_skill_extra_files as _load_extras,
        load_skill_requirements as _load_reqs,
    )

    entity_id = skill.entity_id or ""
    cfg = skill.config or {}
    _kw = {"skill_dir": cfg.get("minio_dir") or None, "config": cfg}
    prompt = (_load_prompt(entity_id, skill_id, **_kw) if entity_id else None) or skill.system_prompt
    extra_files = _load_extras(entity_id, skill_id, **_kw) if entity_id else {}
    requirements = (_load_reqs(entity_id, skill_id, **_kw) if entity_id else "") or cfg.get("requirements") or ""
    skipped_files: list[dict] = []

    if entity_id:
        if not extra_files:
            # MinIO unavailable or bundle never uploaded — fall back to the
            # copies kept in config JSONB.
            scripts = cfg.get("scripts")
            if isinstance(scripts, dict):
                for name, content in scripts.items():
                    if isinstance(content, str):
                        rel = name if name.startswith("scripts/") else f"scripts/{name}"
                        extra_files[rel] = content
            cfg_extras = cfg.get("extra_files")
            if isinstance(cfg_extras, dict):
                for rel, content in cfg_extras.items():
                    if isinstance(content, str):
                        extra_files.setdefault(rel, content)
    else:
        from pathlib import Path

        from packages.core.services.builtin_skill_loader import (
            read_skill_dir_files,
            resolve_builtin_skill_dir,
        )

        disk_dir = cfg.get("skill_dir")
        disk_files: dict[str, str] = {}
        if isinstance(disk_dir, str) and disk_dir:
            disk_files, skipped_files = read_skill_dir_files(resolve_builtin_skill_dir(disk_dir))
        if disk_files:
            prompt = disk_files.pop("SKILL.md", None) or prompt
            extra_files = disk_files
        else:
            # Guide skills seeded from config-stored bundles (or a missing
            # packaged directory) — use the JSONB copies.
            cfg_extras = cfg.get("extra_files")
            if isinstance(cfg_extras, dict):
                extra_files = {
                    rel: content
                    for rel, content in cfg_extras.items()
                    if isinstance(content, str)
                }
            scripts = cfg.get("scripts")
            if isinstance(scripts, dict):
                for name, content in scripts.items():
                    if isinstance(content, str):
                        rel = name if name.startswith("scripts/") else f"scripts/{name}"
                        extra_files.setdefault(rel, content)

    files = {"SKILL.md": prompt or "", **dict(sorted(extra_files.items()))}
    if requirements and "requirements.txt" not in files:
        files["requirements.txt"] = requirements

    return {
        "skill_id": skill_id,
        "prompt": prompt,
        "extra_files": extra_files,
        "requirements": requirements,
        "files": files,
        "skipped_files": skipped_files,
    }


@router.delete("/{skill_id}", status_code=204)
async def delete_skill_endpoint(
    skill_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a skill."""
    await _require_skill(db, user, skill_id, Capability.DELETE)
    deleted = await delete_skill(db, skill_id, user.entity_id)
    if not deleted:
        raise HTTPException(404, "Skill not found or not owned by your entity")


@router.post("/{skill_id}/invoke", response_model=InvokeResponse)
async def invoke_skill_endpoint(
    skill_id: str,
    body: InvokeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Invoke a skill."""
    # Invoking runs a skill without altering it, so it takes the read path —
    # a viewer may use skills, just not change them.
    skill = await _require_skill(db, user, skill_id, Capability.VIEW)
    from packages.core.services.skill_service import _determine_skill_type

    skill_config = skill.config or {}
    source_skill_id = skill_config.get("source_skill_id")
    if skill_config.get("source") == "marketplace" and isinstance(source_skill_id, str):
        source_skill = await get_skill(db, source_skill_id)
        if (
            source_skill is not None
            and source_skill.entity_id is None
            and source_skill.status == "active"
            and (source_skill.config or {}).get("source") == "builtin"
        ):
            skill = source_skill
    if _determine_skill_type(skill) == "sandbox":
        raise HTTPException(
            422,
            "This Skill requires an agent run to drive and save its sandbox output; use Chat or a Task.",
        )
    if len(body.reference_document_ids) > 30:
        raise HTTPException(422, "Too many Skill reference documents")
    import json as _json
    # Stringify dict inputs into JSON so the skill's LLM gets a clean,
    # parseable user message. Skills with structured input_schema
    # (like ph_launch_studio) explicitly tell the LLM to expect a
    # JSON object.
    input_payload = (
        body.input if isinstance(body.input, str)
        else _json.dumps(body.input, ensure_ascii=False)
    )
    result = await runtime_invoke_skill(
        db, skill_id, user.entity_id, input_payload, user_id=user.id,
        reference_document_ids=body.reference_document_ids,
    )
    if result.get("error"):
        raise HTTPException(
            422 if str(result.get("code") or "").startswith("reference_") else 404,
            runtime_assistant_stream_error_content(str(result["error"])),
        )
    if result.get("stop_reason") == "sandbox_ready":
        from packages.core.ai.runtime.skills import runtime_discard_unhosted_skill_sandbox

        try:
            await runtime_discard_unhosted_skill_sandbox(result)
        except Exception:
            pass
        raise HTTPException(422, "Skill sandbox was allocated but this endpoint cannot complete its run")
    return result


@router.post("/batch-import", response_model=BatchImportResponse)
async def batch_import_skills(
    body: BatchImportRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Batch import skills from local folder parse results."""
    imported = skipped = failed = 0
    for item in body.skills:
        try:
            # Check if a skill with the same name already exists for this entity
            from sqlalchemy import select as sa_select
            from packages.core.models.skill import Skill as SkillModel
            existing = await db.execute(
                sa_select(SkillModel).where(
                    SkillModel.entity_id == user.entity_id,
                    SkillModel.name == item.name,
                    SkillModel.status == "active",
                )
            )
            if existing.scalar_one_or_none():
                skipped += 1
                continue

            await create_skill(
                db,
                entity_id=user.entity_id,
                name=item.name,
                system_prompt=item.prompt,
                description=item.description or None,
                tags=item.tags,
                is_public=item.is_public,
                version=item.version,
            )
            imported += 1
        except Exception:
            failed += 1

    await db.commit()
    return {"imported": imported, "skipped": skipped, "failed": failed}


# ── Agent Skill Binding Endpoints ──

class BindingResponse(BaseModel):
    agent_id: str
    skill_id: str
    status: str


async def _collaborator_invocable(db: AsyncSession, user: User, agent_id: str, skills) -> list[Skill]:
    """For an external collaborator, only Skills invocable in a granted Workspace of the Agent."""
    from apps.api.collaborator_boundary import collaborator_scope
    from packages.core.services.collaborator_scope import agent_workspace_ids, skills_invocable_in_workspace

    skills = list(skills)
    scope = collaborator_scope(user)
    if scope is None:
        return skills
    invocable: set[str] = set()
    for workspace_id in sorted(scope & await agent_workspace_ids(db, agent_id=agent_id, entity_id=user.entity_id)):
        invocable |= await skills_invocable_in_workspace(
            db, [skill.id for skill in skills], entity_id=user.entity_id, workspace_id=workspace_id
        )
    return [skill for skill in skills if skill.id in invocable]


async def _require_readable_agent(db: AsyncSession, user: User, agent_id: str) -> None:
    """404 unless the caller may view the Agent whose Skills they are asking about."""
    agent = (
        await db.execute(select(Agent).where(Agent.id == agent_id).limit(1))
    ).scalar_one_or_none()
    if not agent or not agent.entity_id or not await user_can_access_resource(
        db,
        descriptor=ResourceDescriptor.from_row(agent, ResourceType.AGENT),
        entity_id=user.entity_id,
        user_id=user.id,
        role=getattr(user, "role", None),
        capability=Capability.VIEW,
    ):
        raise HTTPException(404, "Agent not found")


async def _readable_skills(db: AsyncSession, user: User, agent_id: str, skills) -> list[Skill]:
    """Skills visible through resource access or the exact collaborator grant."""
    from apps.api.collaborator_boundary import collaborator_scope

    if collaborator_scope(user) is not None:
        # A granted Agent may borrow a Skill from another Workspace. Its
        # invocability is scoped by that grant, not by generic Skill VIEW.
        return await _collaborator_invocable(db, user, agent_id, skills)
    readable: list[Skill] = []
    for skill in skills:
        if skill.entity_id is None or await user_can_access_resource(
            db,
            descriptor=ResourceDescriptor.from_row(skill, ResourceType.SKILL),
            entity_id=user.entity_id,
            user_id=user.id,
            role=getattr(user, "role", None),
            capability=Capability.VIEW,
        ):
            readable.append(skill)
    return readable


async def _agent_skill_binding_contexts(db: AsyncSession, user: User, skills: list[Skill]) -> dict[str, list[dict]]:
    from apps.api.collaborator_boundary import collaborator_scope

    if collaborator_scope(user) is not None:
        # Provenance names the company's other Agents and Workspaces using each Skill.
        return {}
    return await _binding_contexts_for_skills(db, skills, entity_id=user.entity_id, user=user)


@router.get("/agents/{agent_id}/bindings", response_model=list[SkillResponse])
async def list_agent_bindings(
    agent_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List skills bound to a specific agent."""
    await _require_readable_agent(db, user, agent_id)
    skills = await _readable_skills(
        db, user, agent_id,
        await list_agent_skill_bindings(db, agent_id, user.entity_id),
    )
    bindings = await _agent_skill_binding_contexts(db, user, skills)
    return [_to_response(s, bindings=bindings.get(s.id, [])) for s in skills]


@router.get("/agents/{agent_id}/available", response_model=list[SkillResponse])
async def list_agent_available_skills(
    agent_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List entity skills not yet bound to the agent."""
    await _require_readable_agent(db, user, agent_id)
    skills = await _readable_skills(
        db, user, agent_id,
        await list_available_skills_for_agent(db, agent_id, user.entity_id),
    )
    bindings = await _agent_skill_binding_contexts(db, user, skills)
    return [_to_response(s, bindings=bindings.get(s.id, [])) for s in skills]


@router.post("/agents/{agent_id}/bindings/{skill_id}", status_code=201)
async def bind_skill(
    agent_id: str,
    skill_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Bind a skill to an agent."""
    await _require_writable_agent(db, user, agent_id)
    await _require_skill(db, user, skill_id, Capability.VIEW)
    binding = await bind_skill_to_agent(
        db,
        agent_id,
        skill_id,
        user.entity_id,
        config={
            "binding_type": "agent_skill_binding",
            "source": "manual_agent_binding",
            "agent_id": agent_id,
            "match": {"type": "manual_selection"},
        },
    )
    if not binding:
        raise HTTPException(404, "Skill not found or not accessible")
    await db.commit()
    return {"agent_id": agent_id, "skill_id": skill_id, "status": binding.status}


@router.delete("/agents/{agent_id}/bindings/{skill_id}", status_code=204)
async def unbind_skill(
    agent_id: str,
    skill_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Remove a skill binding from an agent."""
    await _require_writable_agent(db, user, agent_id)
    removed = await unbind_skill_from_agent(db, agent_id, skill_id)
    if not removed:
        raise HTTPException(404, "Binding not found")
    await db.commit()
