"""LLM-driven conversational workspace setup service.

Implements a multi-turn conversation where the LLM collects information to
build a workspace operating model.  State is tracked in a WorkspaceSetupSession
dataclass that is passed in and out of each turn (stateless API).

Ported from manor-multi-agent operation_create.py / operation_create_prompt.py.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.document_groups import WorkspaceDocumentGroupKind
from packages.core.ai.runtime.capability_bindings import (
    normalize_workspace_custom_agent_tool_bindings,
)
from packages.core.ai.runtime import (
    runtime_execute_workspace_setup_agent_mapping_completion,
    runtime_execute_workspace_setup_auto_model_completion,
    runtime_execute_workspace_setup_turn_completion,
    runtime_workspace_setup_system_prompt,
    runtime_workspace_setup_user_message,
)
from packages.core.models.base import generate_ulid
from packages.core.models.workspace import (
    Agent,
    AgentSubscription,
    Workspace,
    WorkspaceActivity,
)
from packages.core.models.goal import Goal
from packages.core.goals.factory import GoalIdentityFactory
from packages.core.goals.numbers import validate_goal_number
from packages.core.services.knowledge_starter import with_starter_document_settings
from packages.core.services.provider_keys import canonical_provider_key
from packages.core.services.reusable_resource_locks import (
    RESOURCE_AGENT,
    lock_reusable_resource_reference,
)
from packages.core.services.workspace_access import (
    ensure_workspace_owner_membership,
    settings_with_default_workspace_access,
)
from packages.core.services.workspace_ledger_matching import (
    settings_with_business_ledgers,
)
# Task import previously used by the seeded starter task; removed
# along with the seed in finalize_setup. Add back if any task creation
# moves into setup again.

from packages.core.services.workspace_language import WORKSPACE_LANGUAGE_SETTING, chosen_language

logger = logging.getLogger(__name__)

_PUBLIC_TEMPLATE_AGENT_SOURCE = "template"


class WorkspaceProvisioningError(ValueError):
    """A ready draft could not be materialized into an executable workspace."""

# ---------------------------------------------------------------------------
# Required fields before a workspace can be finalized
# ---------------------------------------------------------------------------

REQUIRED_FIELDS = {
    "kind",
    "name",
    "operating_context",
    "primary_work",
    "services",
    "agent_mappings",
    "channel_config",
}

# ---------------------------------------------------------------------------
# Session dataclass
# ---------------------------------------------------------------------------

DEFAULT_FIELDS: Dict[str, Any] = {
    "kind": "",
    "name": "",
    "operating_context": "",
    "primary_work": "",
    "services": [],
    "agent_mappings": [],
    "goals": [],
    "stats": [],
    "rules": [],
    "automations": [],
    "evaluation": {
        "enabled": True,
        "cadence": "",
        "scorecard": [],
        "target_score": None,
        "warning_score": None,
        "notes": "",
    },
    "budget_policy": {
        "monthly_budget_credits": None,
        "auto_pause_on_budget": True,
        "notes": "",
    },
    "channel_config": {
        "channels": [],
        "notes": "",
    },
    # Global autonomous runtime is independent from service-level autonomy
    # and from whether the workspace tracks any Goals.
    "heartbeat_enabled": True,
    "notes": "",
}


@dataclass
class WorkspaceSetupSession:
    """Holds conversation state for workspace creation.

    Designed to be serializable (e.g. to JSON via dataclasses.asdict)
    so it can be stored in a cache or passed through an API boundary.
    """

    entity_id: str
    fields: Dict[str, Any]
    messages: List[Dict[str, str]]  # conversation history
    ready: bool = False
    missing: List[str] = field(default_factory=list)
    user_id: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "fields": self.fields,
            "messages": self.messages,
            "ready": self.ready,
            "missing": list(self.missing),
            "user_id": self.user_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "WorkspaceSetupSession":
        return cls(
            entity_id=data["entity_id"],
            fields=data.get("fields", copy.deepcopy(DEFAULT_FIELDS)),
            messages=data.get("messages", []),
            ready=data.get("ready", False),
            missing=data.get("missing", list(REQUIRED_FIELDS)),
            user_id=data.get("user_id"),
        )


# ---------------------------------------------------------------------------
# System prompt for setup wizard
# ---------------------------------------------------------------------------

SETUP_SYSTEM_PROMPT = runtime_workspace_setup_system_prompt(
    default_fields=DEFAULT_FIELDS,
    required_fields=REQUIRED_FIELDS,
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def start_setup(entity_id: str) -> WorkspaceSetupSession:
    """Initialize a new workspace setup session."""
    from packages.core.constants.workspace_drafts import (
        CURRENT_WORKSPACE_DRAFT_SCHEMA_VERSION,
        WORKSPACE_DRAFT_SCHEMA_VERSION_FIELD,
    )

    return WorkspaceSetupSession(
        entity_id=entity_id,
        fields={
            **copy.deepcopy(DEFAULT_FIELDS),
            WORKSPACE_DRAFT_SCHEMA_VERSION_FIELD: CURRENT_WORKSPACE_DRAFT_SCHEMA_VERSION,
        },
        messages=[],
        ready=False,
        missing=sorted(REQUIRED_FIELDS),
    )


async def process_setup_turn(
    session: WorkspaceSetupSession,
    user_message: str,
    db: AsyncSession,
    *,
    metadata: Optional[Dict[str, Any]] = None,
    stream_handler: Optional[Any] = None,
) -> Tuple[str, WorkspaceSetupSession]:
    """Process one turn of the setup conversation.

    Uses the Runtime completion boundary with a system prompt that guides the LLM to:
    1. Ask about workspace kind/name first
    2. Then operating context and primary work
    3. Then auto-suggest services based on the above
    4. Then resolve agent mappings (match services to available agents)
    5. Then channel configuration

    Returns (assistant_response, updated_session). Pass ``stream_handler``
    to receive per-token events (signature: ``(event_name, payload)``);
    when set, the visible reply still comes back as the return value but
    tokens stream out incrementally in parallel.
    """
    # Build context block with available agents for the entity
    context = await _build_setup_context(
        session.entity_id,
        db,
        user_id=session.user_id,
    )
    enriched_message = runtime_workspace_setup_user_message(
        user_message=user_message,
        context=context,
    )

    # Append user message to conversation history
    session.messages.append({"role": "user", "content": enriched_message})

    # Call LLM (optionally streaming)
    completion = await runtime_execute_workspace_setup_turn_completion(
        entity_id=session.entity_id,
        system_prompt=SETUP_SYSTEM_PROMPT,
        session_messages=session.messages,
        metadata=metadata,
        stream_handler=stream_handler,
        user_id=session.user_id,
    )
    response_text = completion.content

    # Parse status block from response
    status = _extract_status_block(response_text)
    if status:
        from packages.core.constants.workspace_drafts import (
            WORKSPACE_DRAFT_SCHEMA_VERSION_FIELD,
            uses_ui_runtime_mode,
        )
        from packages.core.services.workspace_goal_measurements import resolve_draft_goal_measurements

        schema_version = session.fields.get(WORKSPACE_DRAFT_SCHEMA_VERSION_FIELD)
        runtime_mode = session.fields.get("heartbeat_enabled")
        preserve_runtime_mode = uses_ui_runtime_mode(session.fields)
        generated_fields = dict(status.get("fields", session.fields))
        # A model-authored status block cannot mint a manual prohibition.
        generated_fields.pop(EXPLICIT_HARD_BLOCK_RULES_FIELD, None)
        if EXPLICIT_HARD_BLOCK_RULES_FIELD in session.fields:
            generated_fields[EXPLICIT_HARD_BLOCK_RULES_FIELD] = copy.deepcopy(
                session.fields[EXPLICIT_HARD_BLOCK_RULES_FIELD]
            )
        session.fields = normalize_workspace_draft_governance(generated_fields)
        if preserve_runtime_mode:
            session.fields["heartbeat_enabled"] = runtime_mode
        if schema_version is not None:
            session.fields[WORKSPACE_DRAFT_SCHEMA_VERSION_FIELD] = schema_version
        session.ready = status.get("ready", False)
        session.missing = status.get("missing", [])
        try:
            resolve_draft_goal_measurements(session.fields)
        except ValueError:
            session.ready = False
            session.missing = sorted(set(session.missing) | {"goals"})

    # Strip the status block from the visible response
    visible_response = _strip_status_block(response_text).strip()

    # Append assistant message (with full text for context continuity)
    session.messages.append({"role": "assistant", "content": response_text})

    return visible_response, session


async def auto_generate_model(
    session: WorkspaceSetupSession,
    db: AsyncSession,
    *,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """After basic fields collected, auto-generate full operating model.

    Uses LLM to suggest: services, goals, rules, automations, evaluation
    scorecard.  Based on: kind, name, operating_context, primary_work.

    Returns the generated operating model dict.
    """
    completion = await runtime_execute_workspace_setup_auto_model_completion(
        entity_id=session.entity_id,
        fields=session.fields,
        metadata=metadata,
        user_id=session.user_id,
    )
    response_text = completion.content

    try:
        model = json.loads(response_text.strip())
    except json.JSONDecodeError:
        # Try to extract JSON from the response
        json_match = re.search(r"\{[\s\S]+\}", response_text)
        if json_match:
            try:
                model = json.loads(json_match.group())
            except json.JSONDecodeError:
                logger.warning("Failed to parse auto-generated model JSON")
                model = {}
        else:
            model = {}

    if isinstance(model, dict):
        model.pop(EXPLICIT_HARD_BLOCK_RULES_FIELD, None)
        if EXPLICIT_HARD_BLOCK_RULES_FIELD in session.fields:
            model[EXPLICIT_HARD_BLOCK_RULES_FIELD] = copy.deepcopy(
                session.fields[EXPLICIT_HARD_BLOCK_RULES_FIELD]
            )
        model = normalize_workspace_draft_governance(model)
    return model


async def resolve_agent_mappings(
    session: WorkspaceSetupSession,
    db: AsyncSession,
    *,
    metadata: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Match workspace services to available agents.

    Strategy order:
    1. Exact name/category match in entity's agents
    2. Semantic match via LLM
    3. Suggest marketplace agents
    4. Suggest creating custom agent

    Returns list of {service_key, agent_id, strategy, reason} dicts.
    """
    services = session.fields.get("services", [])
    if not services:
        return []

    # Fetch entity agents
    entity_agents = await _fetch_entity_agents(session.entity_id, db)
    marketplace_agents = await _fetch_marketplace_agents(db)

    all_agents = entity_agents + marketplace_agents

    if not all_agents:
        # No agents available -- suggest creating custom agents for everything
        return [
            {
                "service_key": svc.get("service_key", ""),
                "agent_id": None,
                "strategy": "create_custom",
                "reason": "No agents available; suggest creating a custom agent.",
                "create_agent_draft": {
                    "agent_name": f"{svc.get('service_key', 'service').replace('_', ' ').title()} Agent",
                    "category": session.fields.get("kind", "general"),
                },
            }
            for svc in services
        ]

    # Use LLM for semantic matching
    agent_descriptions = [
        {
            "id": a["id"],
            "name": a["name"],
            "description": a.get("description", ""),
            "category": a.get("category", ""),
            "tools": a.get("tools", []),
            "skills": a.get("skills", []),
            "integrations": a.get("integrations", []),
            "source": a.get("source", "entity"),
        }
        for a in all_agents
    ]

    service_descriptions = [
        {
            "service_key": svc.get("service_key", ""),
            "description": svc.get("description", ""),
        }
        for svc in services
    ]

    completion = await runtime_execute_workspace_setup_agent_mapping_completion(
        entity_id=session.entity_id,
        service_descriptions=service_descriptions,
        agent_descriptions=agent_descriptions,
        metadata=metadata,
        user_id=session.user_id,
    )
    response_text = completion.content

    try:
        mappings = json.loads(response_text.strip())
    except json.JSONDecodeError:
        json_match = re.search(r"\[[\s\S]+\]", response_text)
        if json_match:
            try:
                mappings = json.loads(json_match.group())
            except json.JSONDecodeError:
                mappings = []
        else:
            mappings = []

    if not isinstance(mappings, list):
        mappings = []

    # Ensure every service has a mapping
    mapped_keys = {m.get("service_key") for m in mappings}
    for svc in services:
        key = svc.get("service_key", "")
        if key and key not in mapped_keys:
            mappings.append({
                "service_key": key,
                "agent_id": None,
                "strategy": "create_custom",
                "reason": "No suitable agent found.",
                "create_agent_draft": {
                    "agent_name": f"{key.replace('_', ' ').title()} Agent",
                    "category": session.fields.get("kind", "general"),
                },
            })

    return mappings


def _coerce_goal_number(value: Any) -> Decimal:
    """Convert loose goal targets like "10,000" or "5%" into a DB number."""
    if value is None:
        number: object = Decimal("0")
    elif isinstance(value, (Decimal, int, float, bool)):
        number = value
    else:
        text = str(value).strip()
        match = re.search(r"-?\d+(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?", text)
        number = Decimal(match.group(0).replace(",", "")) if match else Decimal("0")
    return validate_goal_number(number)


def _custom_agent_design_cache_key(mapping: Dict[str, Any]) -> str:
    """Reuse a custom Agent only when its full reusable design is identical."""
    draft = dict(mapping.get("create_agent_draft") or {})
    design = {
        "agent_name": str(draft.get("agent_name") or "").strip(),
        "agent_slug": str(draft.get("agent_slug") or "").strip(),
        "agent_description": str(draft.get("agent_description") or "").strip(),
        "system_prompt": str(
            draft.get("system_prompt") or draft.get("system_prompt_seed") or ""
        ).strip(),
        "tool_bindings": sorted(_unique_strings(draft.get("tool_bindings"))),
        "business_capabilities": sorted(_unique_strings(draft.get("business_capabilities"))),
        "skill_bindings": sorted(_unique_strings(draft.get("skill_bindings"))),
        "skill_binding_refs": sorted(
            (
                {
                    "marketplace_source": str(
                        ref.get("marketplace_source") or "platform"
                    ).strip(),
                    "marketplace_id": str(
                        ref.get("marketplace_id") or ""
                    ).strip(),
                }
                for ref in draft.get("skill_binding_refs") or []
                if isinstance(ref, dict)
            ),
            key=lambda ref: (
                ref["marketplace_source"],
                ref["marketplace_id"],
            ),
        ),
        "mcp_bindings": sorted(_unique_strings(draft.get("mcp_bindings"))),
        "missing_skill_specs": draft.get("missing_skill_specs") or [],
        "source_blueprint_id": str(
            draft.get("source_blueprint_id") or ""
        ).strip(),
        "source_blueprint_component_key": str(
            draft.get("source_blueprint_component_key") or ""
        ).strip(),
    }
    return json.dumps(design, ensure_ascii=False, sort_keys=True, default=str)


def _coerce_positive_int(value: Any) -> int | None:
    """Convert loose numeric input into a positive integer, or None."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, str):
            value = value.replace(",", "").strip()
        parsed = int(float(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return None


async def _resolve_workspace_flagged_integrations(
    db: AsyncSession,
    *,
    entity_id: str,
    user_id: str | None,
    flagged: list[Any],
) -> list[dict[str, Any]]:
    from packages.core.services.integration_resolution import resolve_missing_integration_flags

    return await resolve_missing_integration_flags(
        db,
        entity_id=entity_id,
        user_id=user_id,
        flagged=flagged,
    )


async def _user_timezone(db: AsyncSession, user_id: str | None) -> str:
    """The creator's timezone for cadences that do not name one."""
    if not user_id:
        return "UTC"
    from packages.core.models.user import User

    return str(await db.scalar(select(User.timezone).where(User.id == user_id)) or "UTC")


def _automation_slug(value: Any, fallback: str = "automation") -> str:
    text = str(value or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return (slug or fallback)[:60]


def _automation_display_name(automation: dict[str, Any], index: int) -> str:
    raw = (
        automation.get("title")
        or automation.get("name")
        or automation.get("automation_type")
        or automation.get("automation_key")
        or automation.get("service_key")
        or f"Workspace automation {index + 1}"
    )
    return str(raw).replace("_", " ").replace("-", " ").strip().title()


async def _install_workspace_draft_automations(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str,
    automations: list[Any],
    sub_by_service: dict[str, dict[str, str]],
    created_subs: list[dict[str, str]],
    user_id: str | None,
    default_timezone: str = "UTC",
) -> int:
    """Turn setup-draft automations into real workspace-scoped scheduled jobs.

    The schedule comes from the automation's structured cron/interval or its
    trigger words, in its own timezone or the creator's. An automation whose
    cadence cannot be read is not scheduled: guessing a daily run would
    silently change what the user asked for. Draft lint reports it first.
    """
    if not automations:
        return 0

    from packages.core.models.scheduler import ScheduledJob
    from packages.core.schedule_cadence import automation_cadence, automation_timezone
    from packages.core.services.scheduler_service import create_scheduled_job

    created = 0
    fallback_agent_id = created_subs[0].get("agent_id") if created_subs else None
    for idx, raw in enumerate(automations):
        if not isinstance(raw, dict):
            continue

        key = _automation_slug(
            raw.get("automation_key")
            or raw.get("automation_type")
            or raw.get("name")
            or raw.get("title")
            or f"automation-{idx + 1}",
        )
        job_id = f"wa:{workspace_id}:{key}"[:100]
        existing = (await db.execute(
            select(ScheduledJob).where(ScheduledJob.job_id == job_id)
        )).scalar_one_or_none()
        if existing:
            continue

        service_key = str(raw.get("service_key") or "").strip()
        matched_sub = sub_by_service.get(service_key) if service_key else None
        agent_id = (matched_sub or {}).get("agent_id") or fallback_agent_id

        if raw.get("source") == "blueprint":
            execution_target = dict(raw.get("execution_target") or {})
            for nonportable_key in ("agent_id", "subscription_id", "workspace_id"):
                execution_target.pop(nonportable_key, None)
            if service_key:
                execution_target["service_key"] = service_key
            await create_scheduled_job(
                db,
                entity_id,
                job_id,
                str(raw.get("name") or _automation_display_name(raw, idx)),
                job_type=str(raw.get("job_type") or "cron"),
                schedule_kind=raw.get("schedule_kind"),
                cron_expr=raw.get("cron_expr"),
                every_seconds=raw.get("every_seconds"),
                run_at=raw.get("run_at"),
                timezone_str=str(raw.get("timezone") or "UTC"),
                payload_message=raw.get("payload_message"),
                agent_id=agent_id,
                execution_type=raw.get("execution_type") or "agent",
                execution_target=execution_target,
                execution_script=raw.get("execution_script"),
                default_delivery_mode=raw.get("default_delivery_mode"),
                workspace_id=workspace_id,
                user_id=user_id,
            )
            created += 1
            continue

        try:
            cadence = automation_cadence(raw)
            timezone_name = automation_timezone(raw, default=default_timezone)
        except (TypeError, ValueError):
            cadence = None
        if cadence is None:
            logger.warning(
                "Workspace %s automation %r has no readable schedule; not scheduled",
                workspace_id, key,
            )
            continue
        name = _automation_display_name(raw, idx)
        trigger = str(raw.get("trigger") or raw.get("schedule") or "").strip()
        description = str(raw.get("description") or "").strip()
        prompt_parts = [
            f"Run the workspace automation: {name}.",
            f"Workspace ID: {workspace_id}.",
        ]
        if service_key:
            prompt_parts.append(f"Responsible service: {service_key}.")
        if trigger:
            prompt_parts.append(f"Original trigger/cadence: {trigger}.")
        if description:
            prompt_parts.append(f"Automation description: {description}.")
        prompt_parts.append(
            "Complete the work using workspace context, then report the concrete outcome, "
            "files created, messages sent, or blockers."
        )

        await create_scheduled_job(
            db,
            entity_id,
            job_id,
            name,
            job_type=cadence.job_type,
            schedule_kind=cadence.schedule_kind,
            cron_expr=cadence.cron_expr,
            every_seconds=cadence.every_seconds,
            timezone_str=timezone_name,
            payload_message="\n".join(prompt_parts),
            agent_id=agent_id,
            execution_type="agent",
            workspace_id=workspace_id,
            user_id=user_id,
        )
        created += 1

    return created


def _draft_source_excerpt(fields: dict[str, Any], source_ids: list[str]) -> str:
    """Bounded excerpt of the draft sources that ground a starter document."""
    from packages.core.services.workspace_draft_sources import source_excerpt

    return source_excerpt(fields, source_ids)


def _link_document_name(url: str) -> str:
    """Stable, filesystem-safe markdown name for a link source."""
    import re
    from urllib.parse import urlparse

    parsed = urlparse(url)
    slug = re.sub(r"[^a-zA-Z0-9一-鿿]+", "-", (parsed.path or "").strip("/")).strip("-")[:60]
    host = (parsed.netloc or "link").replace(":", "-")
    return f"{host}-{slug}.md" if slug else f"{host}.md"


async def _attach_draft_sources_to_group(
    db: AsyncSession,
    *,
    session: "WorkspaceSetupSession",
    workspace_id: str,
    group_id: str,
    source_ids: list[str],
) -> None:
    """Add draft sources to a knowledge net: documents as members, links as markdown docs."""
    from packages.core.models.document import Document, DocumentGroup, DocumentGroupMember
    from packages.core.services.document_metadata import merge_document_metadata
    from packages.core.services import knowledge_starter
    from packages.core.services.entity_fs import EntityFilesystemError
    from packages.core.services.workspace_draft_sources import find_source

    wanted = list(dict.fromkeys(str(s).strip() for s in source_ids if str(s or "").strip()))
    if not wanted:
        return
    existing_members = set((await db.execute(
        select(DocumentGroupMember.document_id).where(DocumentGroupMember.group_id == group_id)
    )).scalars().all())
    unstored_source_ids: list[str] = []
    for source_id in wanted:
        source = find_source(session.fields, source_id)
        if not source or source.get("status") != "ready":
            continue
        if source.get("kind") == "document" and source.get("document_id"):
            document = (await db.execute(
                select(Document).where(
                    Document.id == str(source["document_id"]),
                    Document.entity_id == session.entity_id,
                    Document.is_trashed == False,  # noqa: E712
                )
            )).scalar_one_or_none()
            if document is None or document.id in existing_members:
                continue
            db.add(DocumentGroupMember(document_id=document.id, group_id=group_id))
            existing_members.add(document.id)
            continue
        if source.get("kind") == "link" and source.get("url"):
            url = str(source["url"])
            body = (
                f"# {source.get('name') or url}\n\nSource: {url}\n\n"
                f"{str(source.get('text') or '').strip()}"
            )
            try:
                doc = await knowledge_starter.write_markdown_document(
                    db,
                    entity_id=session.entity_id,
                    name=_link_document_name(url),
                    content=body,
                    source="workspace_draft_link",
                    metadata=merge_document_metadata(
                        origin={"workspace_id": workspace_id, "url": url, "tool_name": "workspace_draft_source"},
                        extra={"draft_source_id": source_id},
                    ),
                )
            except (EntityFilesystemError, OSError):
                # Storage is the platform's fault: the Workspace is still created,
                # and post-commit dispatch reports what was left out to ops.
                logger.warning("Could not store draft link source %s", source_id, exc_info=True)
                unstored_source_ids.append(source_id)
                continue
            db.add(DocumentGroupMember(document_id=doc.id, group_id=group_id))
            existing_members.add(doc.id)
    if unstored_source_ids:
        group = (await db.execute(
            select(DocumentGroup).where(DocumentGroup.id == group_id)
        )).scalar_one()
        group.settings = {**(group.settings or {}), "unstored_source_ids": unstored_source_ids}


def _should_generate_starter_doc(attachment: dict[str, Any], mode: str) -> bool:
    explicit = _optional_bool(attachment.get("generate_starter_doc"))
    if explicit is not None:
        return explicit
    # New proposed groups keep the existing behavior. Template/existing
    # bindings can still opt in explicitly when a starter doc is useful.
    return mode == "create_new"


_GOVERNANCE_POLICY_KEYS = {"approval", "max_risk_level", "budget_caps_per_kind"}


def _unique_strings(values: Any) -> list[str]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _explicit_rule_patterns(rule: dict[str, Any]) -> list[str]:
    for key in ("action_patterns", "actions", "patterns"):
        patterns = _unique_strings(rule.get(key))
        if patterns:
            return patterns
    return []


def _explicit_rule_capability_patterns(rule: dict[str, Any]) -> list[str]:
    for key in ("capability_patterns", "capabilities", "capability_ids"):
        patterns = _unique_strings(rule.get(key))
        if patterns:
            return patterns
    return []


def _rule_selector_dicts(rule: dict[str, Any]) -> list[dict[str, Any]]:
    selectors = rule.get("approval_selectors")
    return [s for s in selectors if isinstance(s, dict)] if isinstance(selectors, list) else []


def _rule_action_keys(rule: dict[str, Any]) -> list[str]:
    keys = list(_explicit_rule_patterns(rule)) + [
        str(selector.get("action_key") or "")
        for selector in _rule_selector_dicts(rule)
        if selector.get("kind") in {"action", "resource"}
    ]
    return list(dict.fromkeys(keys))


def ungateable_rule_action_keys(rule: dict[str, Any]) -> list[str]:
    """Action keys in ``rule`` that no runtime call carries, so they gate nothing."""
    from packages.core.ai.runtime.approval_classifier import runtime_action_key_is_gateable

    return [key for key in _rule_action_keys(rule) if not runtime_action_key_is_gateable(key)]


def _rule_can_gate(rule: dict[str, Any]) -> bool:
    if _explicit_rule_capability_patterns(rule) or any(
        selector.get("kind") == "category" for selector in _rule_selector_dicts(rule)
    ):
        return True
    return len(ungateable_rule_action_keys(rule)) < len(_rule_action_keys(rule))


def _infer_rule_enforcement(rule: dict[str, Any]) -> dict[str, Any] | None:
    explicit_capability_patterns = _explicit_rule_capability_patterns(rule)
    explicit_patterns = _explicit_rule_patterns(rule)
    if not explicit_patterns and not explicit_capability_patterns and not rule.get("approval_selectors"):
        return None
    if not _rule_can_gate(rule):
        # Every selector names an action no call carries: the rule is guidance,
        # whatever its type says, and must not be reported as enforced.
        return None

    patterns = explicit_patterns
    capability_patterns = explicit_capability_patterns
    rule_type = str(rule.get("rule_type") or "").strip().lower()

    def _result(field: str, rule_type_value: str) -> dict[str, Any]:
        return {
            "effect": {"auto_approve_actions": "allow", "hitl_required_actions": "ask", "never_allow_actions": "deny"}[field],
            "rule_type": rule_type_value,
            "patterns": patterns,
            "capability_patterns": capability_patterns,
        }

    if rule_type in {"auto_approve", "allow", "exception"}:
        return _result("auto_approve_actions", "auto_approve")
    if rule_type in {"approval_required", "hitl_required", "require_approval", "review_required"}:
        return _result("hitl_required_actions", "approval_required")
    if rule_type in {"deny", "never_allow", "block", "draft_only"}:
        return _result("never_allow_actions", rule_type)
    return None


_HARD_BLOCK_RULE_TYPES = frozenset({"deny", "never_allow", "block", "draft_only"})
EXPLICIT_HARD_BLOCK_RULES_FIELD = "_explicit_hard_block_rules"


def workspace_rule_fingerprint(rule: dict[str, Any]) -> str:
    """Bind a verified human prohibition to its exact draft rule, not its key."""

    payload = json.dumps(rule, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_workspace_draft_governance(fields: dict[str, Any]) -> dict[str, Any]:
    """Project system-authored draft defaults without weakening confirmed bans.

    Confirmation fingerprints are server-owned draft state. Only the typed
    architect tool writes them after checking the user's actual quote; public
    field updates and legacy model output cannot create that authority.
    Existing Workspace rules and the ordinary governance API do not use this
    new-Workspace configuration projection.
    """
    from packages.core.governance import WorkspacePolicy, policy_to_dict
    from packages.core.governance.defaults import normalize_default_workspace_governance

    projected = copy.deepcopy(fields)
    rules = [rule for rule in projected.get("rules") or [] if isinstance(rule, dict)]
    confirmations = projected.get(EXPLICIT_HARD_BLOCK_RULES_FIELD)
    confirmations = confirmations if isinstance(confirmations, dict) else {}
    manual_indexes = {
        idx for idx, rule in enumerate(rules)
        if str(rule.get("rule_type") or "").strip().lower() in _HARD_BLOCK_RULE_TYPES
        and str(rule.get("rule_key") or "")
        and confirmations.get(str(rule.get("rule_key") or "")) == workspace_rule_fingerprint(rule)
    }
    manual_rules = [rule for idx, rule in enumerate(rules) if idx in manual_indexes]
    defaults = [rule for idx, rule in enumerate(rules) if idx not in manual_indexes]
    raw_policy = projected.get("governance_policy") or projected.get("governance")
    policy = _build_governance_policy_from_rules([], raw_policy) or WorkspacePolicy()
    # Reconciliation is repeatable: previously compiled, confirmed bans are
    # put back by the same rules, not converted into duplicate approval gates.
    normalized_rules, normalized_policy, _ = normalize_default_workspace_governance(defaults, policy)
    remaining = iter(normalized_rules)
    if "rules" in projected:
        projected["rules"] = [rule if idx in manual_indexes else next(remaining) for idx, rule in enumerate(rules)]
    effective_policy = _build_governance_policy_from_rules(manual_rules + normalized_rules, policy_to_dict(normalized_policy))
    # A wholly unconfigured Workspace must retain DEFAULT_POLICY's normal
    # routine grants, rather than persisting an empty "no opinion" row.
    if raw_policy or _build_governance_policy_from_rules(rules, {}) is not None:
        projected["governance_policy"] = policy_to_dict(effective_policy)
        if "governance" in projected:
            projected["governance"] = copy.deepcopy(projected["governance_policy"])
    valid_confirmations = {
        str(rule["rule_key"]): workspace_rule_fingerprint(rule)
        for rule in manual_rules
    }
    if valid_confirmations:
        projected[EXPLICIT_HARD_BLOCK_RULES_FIELD] = valid_confirmations
    else:
        projected.pop(EXPLICIT_HARD_BLOCK_RULES_FIELD, None)
    return projected

# Words a person uses when they ask for a prohibition. A hard block may only
# be installed on the strength of the user's own words containing one of
# these; "draft first" / "show me before posting" / "只出草稿" are review
# wishes and become approval gates instead.
USER_PROHIBITION_MARKERS: tuple[str, ...] = (
    "禁止", "不允许", "不要", "不得", "不准", "不能", "绝不", "严禁",
    "只能添加", "只允许添加",
    "never", "do not", "don't", "must not", "mustn't", "forbid", "prohibit",
    "not allowed", "no publishing", "add-only", "add only", "create-only", "create only",
)


def user_requested_hard_block(text: str) -> bool:
    """Whether ``text`` (the user's own words) asks for a prohibition."""

    lowered = " ".join(str(text or "").split()).casefold()
    return bool(lowered) and any(marker in lowered for marker in USER_PROHIBITION_MARKERS)
_APPROVAL_RULE_TYPES = frozenset({
    "approval_required", "hitl_required", "require_approval", "review_required",
})
# Rule types that compile into an approval rule (approval_projection effects).
ENFORCING_RULE_TYPES = _HARD_BLOCK_RULE_TYPES | _APPROVAL_RULE_TYPES | {"auto_approve", "allow", "exception"}


def rule_enforcement_conflicts(rules: Any) -> list[dict[str, Any]]:
    """Patterns claimed by both a hard-block rule and an approval rule.

    Deny gates win at evaluation time, so an approval rule on the same
    action never fires. That is almost always a drafting mistake (a
    ``draft_only`` rule next to an "ask before posting" rule) and must be
    surfaced wherever rules are authored: draft lint, ``ws_propose_rule``
    and operation-draft validation.
    """

    blocking: dict[tuple[str, str], list[dict[str, Any]]] = {}
    approval: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for raw_rule in rules if isinstance(rules, list) else []:
        if not isinstance(raw_rule, dict):
            continue
        enforcement = _infer_rule_enforcement(raw_rule)
        if not enforcement:
            continue
        rule_type = str(raw_rule.get("rule_type") or enforcement["rule_type"]).strip().lower()
        if rule_type in _HARD_BLOCK_RULE_TYPES:
            bucket = blocking
        elif rule_type in _APPROVAL_RULE_TYPES:
            bucket = approval
        else:
            continue
        for kind, patterns in (
            ("action", enforcement["patterns"]),
            ("capability", enforcement["capability_patterns"]),
        ):
            for pattern in patterns:
                bucket.setdefault((kind, pattern), []).append(raw_rule)

    conflicts: list[dict[str, Any]] = []
    for key in blocking:
        if key not in approval:
            continue
        kind, pattern = key
        conflicts.append({
            "kind": kind,
            "pattern": pattern,
            "blocking_rule_keys": [
                str(r.get("rule_key") or r.get("description") or "?") for r in blocking[key]
            ],
            "blocking_rule_types": [
                str(r.get("rule_type") or "").strip().lower() for r in blocking[key]
            ],
            "approval_rule_keys": [
                str(r.get("rule_key") or r.get("description") or "?") for r in approval[key]
            ],
        })
    return conflicts


def describe_rule_enforcement_conflict(conflict: dict[str, Any]) -> str:
    blockers = ", ".join(
        f"{key} (rule_type={rule_type})"
        for key, rule_type in zip(
            conflict["blocking_rule_keys"], conflict["blocking_rule_types"], strict=False
        )
    )
    approvers = ", ".join(conflict["approval_rule_keys"])
    return (
        f"{conflict['pattern']!r} is hard-blocked by {blockers} and approval-required "
        f"by {approvers}; the hard block wins and the approval never happens. Keep one: "
        f"retype the blocking rule to approval_required if the agent may act after "
        f"approval, or drop the approval rule if the agent must never do this."
    )


def _enrich_operating_rules(rules: Any) -> list[dict[str, Any]]:
    if not isinstance(rules, list):
        return []
    enriched: list[dict[str, Any]] = []
    for idx, raw_rule in enumerate(rules):
        if not isinstance(raw_rule, dict):
            continue
        rule = dict(raw_rule)
        rule.setdefault("rule_key", f"rule_{idx + 1}")
        enforcement = _infer_rule_enforcement(rule)
        if enforcement:
            rule.setdefault("rule_type", enforcement["rule_type"])
            if enforcement["patterns"]:
                rule.setdefault("action_patterns", enforcement["patterns"])
            if enforcement["capability_patterns"]:
                rule.setdefault("capability_patterns", enforcement["capability_patterns"])
            rule["runtime_enforced"] = True
        enriched.append(rule)
    return enriched


def _build_governance_policy_from_rules(
    rules: list[dict[str, Any]],
    raw_policy: Any,
):
    from packages.core.governance import policy_from_dict
    from packages.core.governance.approval_projection import replace_workspace_rules

    raw = raw_policy if isinstance(raw_policy, dict) else {}
    policy = policy_from_dict(raw)
    projected = replace_workspace_rules(policy, rules)
    if not any(key in raw for key in _GOVERNANCE_POLICY_KEYS) and not (projected.approval.policy if hasattr(projected.approval, "policy") else projected.approval).rules:
        return None
    return projected


def _build_knowledge_policy(
    fields: dict[str, Any],
    materialized_groups: list[dict[str, Any]],
) -> dict[str, Any]:
    raw = fields.get("knowledge_policy") or fields.get("knowledge") or {}
    if not isinstance(raw, dict):
        raw = {}

    materialized_ids = [g["group_id"] for g in materialized_groups if g.get("group_id")]
    default_ids = _unique_strings(raw.get("default_group_ids") or materialized_ids)
    if not default_ids:
        default_ids = _unique_strings(materialized_ids)

    group_purposes: dict[str, str] = {
        str(group["group_id"]): str(group.get("purpose") or "").strip()
        for group in materialized_groups
        if group.get("group_id") and str(group.get("purpose") or "").strip()
    }
    raw_purposes = raw.get("group_purposes")
    if isinstance(raw_purposes, dict):
        for group_id, purpose in raw_purposes.items():
            if str(group_id).strip() and str(purpose or "").strip():
                group_purposes[str(group_id)] = str(purpose).strip()

    retrieval_mode = str(raw.get("retrieval_mode") or "auto").strip().lower()
    if retrieval_mode not in {"auto", "manual", "strict"}:
        retrieval_mode = "auto"

    return {
        "auto_search": bool(raw.get("auto_search", True)),
        "retrieval_mode": retrieval_mode,
        "citation_required": bool(raw.get("citation_required", True)),
        "strict_mode": bool(raw.get("strict_mode", False)),
        "default_group_ids": default_ids,
        "group_purposes": group_purposes,
    }


async def finalize_setup(
    session: WorkspaceSetupSession,
    db: AsyncSession,
    *,
    progress: Optional[Any] = None,
) -> str:
    """Create the workspace from the completed session.

    - Creates Workspace record with full operating_model
    - Creates AgentSubscription records for each mapping
    - Seeds default automation skills
    - Records creation activity

    ``progress`` is an optional callback invoked at each major
    checkpoint with ``(step_key: str, payload: dict)`` so a streaming
    consumer can render real-time finalize progress. Errors raised by
    the callback are swallowed -- progress reporting must never block
    the actual provisioning.

    Returns workspace_id.
    """
    from packages.core.services.default_workspace_skills import seed_workspace_skills

    def _report(step: str, **payload: Any) -> None:
        if progress is None:
            return
        try:
            progress(step, payload)
        except Exception:
            pass

    fields = normalize_workspace_draft_governance(session.fields)

    from packages.core.constants.workspace_drafts import uses_ui_runtime_mode

    if uses_ui_runtime_mode(fields) and not isinstance(fields.get("heartbeat_enabled"), bool):
        raise WorkspaceProvisioningError("Choose Automatic or Manual mode before creating the Workspace")

    operating_rules = _enrich_operating_rules(fields.get("rules", []))
    raw_budget_policy = fields.get("budget_policy") if isinstance(fields.get("budget_policy"), dict) else {}
    monthly_budget_credits = _coerce_positive_int(raw_budget_policy.get("monthly_budget_credits"))
    auto_pause_setting = _optional_bool(raw_budget_policy.get("auto_pause_on_budget"))
    auto_pause_on_budget = True if auto_pause_setting is None else auto_pause_setting
    monthly_budget_usd: Decimal | None = None
    if monthly_budget_credits:
        from packages.core.services.credit_service import credits_to_usd
        monthly_budget_usd = Decimal(str(credits_to_usd(monthly_budget_credits)))
    budget_policy = {
        "monthly_budget_credits": monthly_budget_credits,
        "auto_pause_on_budget": auto_pause_on_budget,
        "notes": raw_budget_policy.get("notes", "") or "",
    }

    # Blueprint application may carry operating semantics that are not yet
    # editable as first-class Draft fields (for example strategist priors).
    # Normalized Draft fields below remain authoritative.
    blueprint_operating_model = fields.get("_blueprint_operating_model")
    if not isinstance(blueprint_operating_model, dict):
        blueprint_operating_model = {}

    from packages.core.services.workspace_goal_measurements import (
        materialize_draft_stats,
        resolve_draft_goal_measurements,
    )

    try:
        measured_goals, stat_definitions = resolve_draft_goal_measurements(fields)
    except ValueError as exc:
        raise WorkspaceProvisioningError(str(exc)) from exc
    normalized_goals = GoalIdentityFactory.normalize_records(measured_goals)

    # Build operating model
    operating_model: Dict[str, Any] = {
        **copy.deepcopy(blueprint_operating_model),
        "services": fields.get("services", []),
        "goals": normalized_goals,
        "rules": operating_rules,
        "automations": fields.get("automations", []),
        "evaluation": fields.get("evaluation", {}),
        "budget_policy": budget_policy,
        "channel_config": fields.get("channel_config", {}),
        "agent_mappings": fields.get("agent_mappings", []),
    }
    if "app_view" in fields:
        from packages.core.services.workspace_app_view import normalize_app_view_config
        operating_model["app_view"] = normalize_app_view_config(fields["app_view"])
    from packages.core.strategist.planning_policy import normalize_planning_policy

    planning_policy = normalize_planning_policy(fields.get("strategist"))
    if planning_policy:
        # The Draft's planning policy wins over a Blueprint's; keys only a
        # Blueprint sets (cadence, contracts) stay.
        operating_model["strategist"] = {
            **dict(operating_model.get("strategist") or {}),
            **planning_policy,
        }

    # Create Workspace record
    from packages.core.services.plan_gate import enforce_workspace_capacity

    await enforce_workspace_capacity(db, session.entity_id)
    workspace_id = generate_ulid()
    workspace = Workspace(
        id=workspace_id,
        entity_id=session.entity_id,
        name=fields.get("name", "Unnamed Workspace"),
        kind=fields.get("kind"),
        operating_context=fields.get("operating_context"),
        primary_work=fields.get("primary_work"),
        operating_model=operating_model,
        status="provisioning",
        monthly_budget_usd=monthly_budget_usd,
        auto_pause_on_budget=auto_pause_on_budget,
        budget_alert_state="normal",
        settings=settings_with_default_workspace_access(settings_with_business_ledgers(
            {
                **copy.deepcopy(fields.get("_blueprint_settings") or {}),
                **({"created_by_user_id": session.user_id} if session.user_id else {}),
                # Only a language the person chose: without one the Workspace follows each person's setting.
                **({WORKSPACE_LANGUAGE_SETTING: chosen_language(fields)} if chosen_language(fields) else {}),
            },
            infer_if_absent=not bool(
                fields.get("_blueprint_disable_business_ledger_matching")
            ),
            name=fields.get("name", ""),
            kind=fields.get("kind", ""),
            operating_context=fields.get("operating_context", ""),
            primary_work=fields.get("primary_work", ""),
            operating_model=operating_model,
        )),
    )
    db.add(workspace)
    await db.flush()
    from packages.core.governance.approval_policy_service import initialize_workspace_approval
    await initialize_workspace_approval(db, workspace)
    from packages.core.services.workspace_artifacts import ensure_workspace_artifact_folder
    await ensure_workspace_artifact_folder(db, workspace)
    await ensure_workspace_owner_membership(
        db,
        entity_id=session.entity_id,
        workspace_id=workspace_id,
        user_id=session.user_id,
        added_by=session.user_id,
    )
    _report("workspace_created", workspace_id=workspace_id, name=workspace.name)

    # Create AgentSubscription records for each resolved mapping.
    #
    # Three branches:
    #  1. mapping.agent_id is set                     → just subscribe.
    #  2. mapping.recommended_agent_id is set         → subscribe to it.
    #  3. mapping.strategy == "create_custom"         → provision the
    #     full custom agent (Agent row + tool / skill / mcp bindings +
    #     auto-create missing skills) and subscribe.
    #
    # Path 3 is what makes "auto agent creation" actually useful — the
    # custom agent ships with everything it needs to do real work the
    # moment the user clicks Create Workspace.
    agent_mappings = fields.get("agent_mappings", [])
    created_subs: list[dict] = []  # materialized service/subscription summary
    # Reuse only identical reusable Agent designs. Name-only dedupe can merge
    # two services that happen to choose the same display name but need
    # different tools, skills, MCP servers, or instructions.
    custom_agent_cache: dict[str, tuple[str, str]] = {}
    created_agent_ids: set[str] = set()
    total_agents = len(agent_mappings)
    custom_count = sum(1 for m in agent_mappings if m.get("strategy") == "create_custom")
    _report("provisioning_agents_started", total=total_agents, custom=custom_count)
    for idx, mapping in enumerate(agent_mappings):
        marketplace_agent_id = str(
            mapping.get("marketplace_agent_id") or ""
        ).strip()
        agent_id = (
            mapping.get("agent_id")
            or mapping.get("recommended_agent_id")
        )
        agent_name = mapping.get("agent_name") or mapping.get("recommended_agent_name") or "Agent"

        if marketplace_agent_id:
            from packages.core.services.marketplace_agent_service import (
                ensure_marketplace_agent_installed,
            )

            installed_agent = await ensure_marketplace_agent_installed(
                db,
                entity_id=session.entity_id,
                agent_id=marketplace_agent_id,
                owner_user_id=session.user_id or None,
            )
            agent_id = installed_agent.id
            agent_name = installed_agent.name

        design_cache_key = ""
        if not agent_id and mapping.get("strategy") == "create_custom":
            design_cache_key = _custom_agent_design_cache_key(mapping)
            if design_cache_key in custom_agent_cache:
                agent_id, agent_name = custom_agent_cache[design_cache_key]

        if not agent_id and mapping.get("strategy") == "create_custom":
            try:
                agent_id, agent_name = await _provision_custom_agent_for_mapping(
                    db,
                    entity_id=session.entity_id,
                    workspace_id=workspace_id,
                    workspace_name=fields.get("name", "Workspace"),
                    operating_context=fields.get("operating_context") or "",
                    primary_work=fields.get("primary_work") or "",
                    mapping=mapping,
                )
                custom_agent_cache[design_cache_key] = (agent_id, agent_name)
                created_agent_ids.add(agent_id)
            except Exception as exc:
                logger.exception(
                    "Failed to provision custom agent for service %s",
                    mapping.get("service_key"),
                )
                raise WorkspaceProvisioningError(
                    f"Could not provision agent for service {mapping.get('service_key')!r}: {exc}"
                ) from exc

        if not agent_id:
            raise WorkspaceProvisioningError(
                f"Service {mapping.get('service_key')!r} has no materializable agent"
            )

        # The draft can sit ready while an Agent is deleted or moved out of
        # scope. Re-check at materialization time instead of creating a dangling
        # subscription that readiness would mistakenly count as executable.
        resolved_agent = (await db.execute(
            select(Agent).where(
                Agent.id == agent_id,
                Agent.deleted_at.is_(None),
                Agent.status == "active",
            )
        )).scalar_one_or_none()
        if resolved_agent is None or (
            resolved_agent.entity_id not in (None, session.entity_id)
        ):
            raise WorkspaceProvisioningError(
                f"Agent {agent_id!r} for service {mapping.get('service_key')!r} is unavailable"
            )
        if resolved_agent.entity_id is None:
            from packages.core.services.marketplace_agent_service import (
                ensure_marketplace_agent_installed,
            )

            resolved_agent = await ensure_marketplace_agent_installed(
                db,
                entity_id=session.entity_id,
                agent_id=resolved_agent.id,
                owner_user_id=session.user_id,
            )
            agent_id = resolved_agent.id
        agent_name = resolved_agent.name
        if "agent_model" in mapping:
            from packages.core.services.agent_service import AgentModelChangeError, set_mapped_agent_model

            try:
                await set_mapped_agent_model(
                    db,
                    session.entity_id,
                    agent_id,
                    mapping["agent_model"],
                    requester_user_id=session.user_id or None,
                    created_here=agent_id in created_agent_ids,
                )
            except AgentModelChangeError as exc:
                raise WorkspaceProvisioningError(
                    f"Could not set the model for service {mapping.get('service_key')!r}: {exc}"
                ) from exc

        # AgentSubscription carries the workspace-specific framing so
        # the Agent itself stays a general worker. The custom_prompt
        # layer gives this subscription's runtime knowledge of the
        # current workspace + service without polluting the Agent's
        # base prompt (which other workspaces also use).
        service_key = mapping.get("service_key") or ""
        ws_framing_parts = [
            f"You are subscribed to the \"{fields.get('name', 'this')}\" workspace as the '{service_key}' service handler."
            if service_key else f"You are subscribed to the \"{fields.get('name', 'this')}\" workspace.",
        ]
        if fields.get("primary_work"):
            ws_framing_parts.append(f"Workspace primary work: {fields['primary_work']}")
        if fields.get("operating_context"):
            ws_framing_parts.append(f"Operating context: {fields['operating_context']}")
        rationale = (mapping.get("rationale") or "").strip()
        if rationale:
            ws_framing_parts.append(f"Why you were assigned: {rationale}")

        await lock_reusable_resource_reference(
            db,
            entity_id=session.entity_id,
            resource_type=RESOURCE_AGENT,
            resource_id=agent_id,
        )
        sub_id = generate_ulid()
        sub = AgentSubscription(
            id=sub_id,
            entity_id=session.entity_id,
            agent_id=agent_id,
            workspace_id=workspace_id,
            service_key=service_key or None,
            custom_prompt="\n\n".join(p for p in ws_framing_parts if p) or None,
            status="active",
        )
        db.add(sub)
        created_subs.append({
            "subscription_id": sub_id,
            "agent_id": agent_id,
            "agent_name": agent_name,
            "service_key": mapping.get("service_key", "general"),
            "system_prompt": mapping.get("system_prompt", ""),
        })
        _report(
            "agent_provisioned",
            index=idx + 1,
            total=total_agents,
            agent_name=agent_name,
            service_key=mapping.get("service_key"),
            strategy=mapping.get("strategy") or "match",
        )

    await db.flush()

    declared_service_keys = {
        str(service.get("service_key") or "").strip()
        for service in (fields.get("services") or [])
        if isinstance(service, dict) and str(service.get("service_key") or "").strip()
    }
    materialized_service_keys = {
        str(sub.get("service_key") or "").strip()
        for sub in created_subs
        if str(sub.get("service_key") or "").strip()
    }
    missing_service_keys = sorted(declared_service_keys - materialized_service_keys)
    if missing_service_keys:
        raise WorkspaceProvisioningError(
            "Workspace services could not be materialized: " + ", ".join(missing_service_keys)
        )

    _report("agents_done", count=len(created_subs))

    # The operating model records the deployment, not the draft's design: a
    # create_custom row left here is read back by whole-model saves (the Rules
    # page) as a request for another Agent. Fresh dict, as for knowledge below.
    from packages.core.services.workspace_service import get_workspace_agent_mappings

    operating_model = {
        **operating_model,
        "agent_mappings": await get_workspace_agent_mappings(db, workspace_id, session.entity_id),
    }
    workspace.operating_model = operating_model

    _report("provisioning_team_and_knowledge")

    # ── Staff assignments ──
    # The architect's `ws_assign_staff` calls dropped rows into
    # draft.fields.staff_assignments; turn each into a real
    # WorkspaceStaff binding so the operator's team is wired in from
    # day one.
    from packages.core.models.workspace import WorkspaceStaff
    from packages.core.models.staff import Staff
    valid_staff_ids = set((await db.execute(
        select(Staff.id).where(
            Staff.entity_id == session.entity_id,
            Staff.deleted_at.is_(None),
        )
    )).scalars().all())
    for assignment in (fields.get("staff_assignments") or []):
        sid = (assignment or {}).get("staff_id")
        if not sid or sid not in valid_staff_ids:
            continue
        db.add(WorkspaceStaff(
            id=generate_ulid(),
            workspace_id=workspace_id,
            staff_id=sid,
            role=(assignment.get("role") or "member"),
        ))

    # ── Knowledge groups ──
    # Create groups unless the user explicitly opted out (approved=false).
    # This matches the draft UI, where newly suggested knowledge starts selected.
    from packages.core.models.document import Document, DocumentGroup, DocumentGroupMember
    starter_doc_requests: list[dict] = []
    materialized_knowledge: list[dict] = []
    for ka in (fields.get("knowledge_attachments") or []):
        if not isinstance(ka, dict):
            continue

        # Skip only when the user explicitly opted out.
        if ka.get("approved", True) is False:
            continue  # User didn't approve -- skip, keep as suggestion

        mode = ka.get("mode", "create_new")
        generate_starter_doc = _should_generate_starter_doc(ka, mode)
        if mode == "link_existing" and ka.get("existing_group_id"):
            existing = (await db.execute(
                select(DocumentGroup).where(
                    DocumentGroup.id == ka["existing_group_id"],
                    DocumentGroup.entity_id == session.entity_id,
                )
            )).scalar_one_or_none()
            if not existing or (existing.settings or {}).get("workspace_file_bucket"):
                continue
            if existing.workspace_id == workspace_id:
                purpose = ka.get("purpose") or (existing.settings or {}).get("purpose", "")
                if generate_starter_doc:
                    updated_settings = with_starter_document_settings(
                        existing.settings,
                        group_name=existing.name,
                        status="scheduled",
                        outline=ka.get("starter_outline"),
                    )
                    excerpt = _draft_source_excerpt(fields, ka.get("source_ids") or [])
                    if excerpt:
                        updated_settings["starter_document"]["source_excerpt"] = excerpt
                    existing.settings = updated_settings
                await _attach_draft_sources_to_group(
                    db,
                    session=session,
                    workspace_id=workspace_id,
                    group_id=existing.id,
                    source_ids=list(ka.get("source_ids") or []),
                )
                materialized_knowledge.append({
                    "group_id": existing.id,
                    "name": existing.name,
                    "purpose": purpose,
                })
                if generate_starter_doc:
                    starter_doc_requests.append({
                        "group_id": existing.id,
                        "name": existing.name,
                        "purpose": purpose,
                        "task_key": (existing.settings or {}).get("starter_document", {}).get("task_key"),
                    })
            else:
                # Do not reassign global/entity knowledge groups into this workspace.
                # A workspace binding is a separate collection that references the
                # same documents, so the source group remains usable elsewhere.
                group_id = generate_ulid()
                settings = dict(existing.settings or {})
                settings.pop("workspace_file_bucket", None)
                settings.pop("default_collection", None)
                settings["kind"] = WorkspaceDocumentGroupKind.KNOWLEDGE_NET.value
                settings["purpose"] = ka.get("purpose") or settings.get("purpose", "")
                settings["linked_service_keys"] = list(ka.get("linked_service_keys") or settings.get("linked_service_keys") or [])
                settings["auto_created"] = True
                settings["user_manageable"] = True
                settings["generate_starter_doc"] = generate_starter_doc
                settings["source_existing_group_id"] = existing.id
                name = (ka.get("name") or existing.name or "Workspace Knowledge").strip()
                if generate_starter_doc:
                    settings = with_starter_document_settings(
                        settings,
                        group_name=name,
                        status="scheduled",
                        outline=ka.get("starter_outline"),
                    )
                    excerpt = _draft_source_excerpt(fields, ka.get("source_ids") or [])
                    if excerpt:
                        settings["starter_document"]["source_excerpt"] = excerpt
                db.add(DocumentGroup(
                    id=group_id,
                    entity_id=session.entity_id,
                    workspace_id=workspace_id,
                    name=name,
                    settings=settings,
                ))
                member_rows = (await db.execute(
                    select(DocumentGroupMember.document_id)
                    .join(Document, Document.id == DocumentGroupMember.document_id)
                    .where(
                        DocumentGroupMember.group_id == existing.id,
                        Document.entity_id == session.entity_id,
                        Document.is_trashed == False,  # noqa: E712
                    )
                )).scalars().all()
                for document_id in member_rows:
                    db.add(DocumentGroupMember(document_id=document_id, group_id=group_id))
                await _attach_draft_sources_to_group(
                    db,
                    session=session,
                    workspace_id=workspace_id,
                    group_id=group_id,
                    source_ids=list(ka.get("source_ids") or []),
                )
                materialized_knowledge.append({
                    "group_id": group_id,
                    "name": name,
                    "purpose": settings.get("purpose", ""),
                })
                if generate_starter_doc:
                    starter_doc_requests.append({
                        "group_id": group_id,
                        "name": name,
                        "purpose": settings.get("purpose", ""),
                        "task_key": settings.get("starter_document", {}).get("task_key"),
                    })
            continue

        kname = (ka.get("name") or "").strip()
        if not kname:
            continue
        group_id = generate_ulid()

        template_group_id: str | None = None
        template_settings: dict[str, Any] = {}
        if mode == "clone_template" and ka.get("template_group_id"):
            template = (await db.execute(
                select(DocumentGroup).where(
                    DocumentGroup.id == ka["template_group_id"],
                    DocumentGroup.entity_id == session.entity_id,
                )
            )).scalar_one_or_none()
            if template and not (template.settings or {}).get("workspace_file_bucket"):
                template_group_id = template.id
                template_settings = dict(template.settings or {})
                template_settings.pop("workspace_file_bucket", None)
                template_settings.pop("default_collection", None)

        group_settings = {
            **template_settings,
            "kind": WorkspaceDocumentGroupKind.KNOWLEDGE_NET.value,
            "purpose": ka.get("purpose", ""),
            "linked_service_keys": list(ka.get("linked_service_keys") or []),
            "auto_created": True,
            "user_manageable": True,
            "generate_starter_doc": generate_starter_doc,
            "source_template_group_id": template_group_id,
        }
        if generate_starter_doc:
            group_settings = with_starter_document_settings(
                group_settings,
                group_name=kname,
                status="scheduled",
                outline=ka.get("starter_outline"),
            )
            excerpt = _draft_source_excerpt(fields, ka.get("source_ids") or [])
            if excerpt:
                group_settings["starter_document"]["source_excerpt"] = excerpt

        db.add(DocumentGroup(
            id=group_id,
            entity_id=session.entity_id,
            workspace_id=workspace_id,
            name=kname,
            settings=group_settings,
        ))

        if template_group_id:
            member_rows = (await db.execute(
                select(DocumentGroupMember.document_id)
                .join(Document, Document.id == DocumentGroupMember.document_id)
                .where(
                    DocumentGroupMember.group_id == template_group_id,
                    Document.entity_id == session.entity_id,
                )
            )).scalars().all()
            for document_id in member_rows:
                db.add(DocumentGroupMember(document_id=document_id, group_id=group_id))

        await _attach_draft_sources_to_group(
            db,
            session=session,
            workspace_id=workspace_id,
            group_id=group_id,
            source_ids=list(ka.get("source_ids") or []),
        )

        if generate_starter_doc:
            starter_doc_requests.append({
                "group_id": group_id,
                "name": kname,
                "purpose": ka.get("purpose", ""),
                "task_key": group_settings.get("starter_document", {}).get("task_key"),
            })
        materialized_knowledge.append({
            "group_id": group_id,
            "name": kname,
            "purpose": ka.get("purpose", ""),
        })

    # ``operating_model`` is the very dict object that was handed to the
    # ``Workspace`` constructor above, and the row has already been flushed.
    # Mutating that shared dict in place and then re-assigning an equal copy
    # leaves SQLAlchemy comparing two identical values, so it emits no UPDATE
    # and the knowledge policy is silently dropped. Build a fresh dict instead.
    operating_model = {
        **operating_model,
        "knowledge": _build_knowledge_policy(fields, materialized_knowledge),
    }
    workspace.operating_model = operating_model

    governance_policy = _build_governance_policy_from_rules(
        operating_rules,
        fields.get("governance_policy") or fields.get("governance"),
    )
    if governance_policy is not None:
        try:
            from packages.core.governance import update_policy

            await update_policy(
                db,
                entity_id=session.entity_id,
                workspace_id=workspace_id,
                policy=governance_policy,
                changed_by=session.user_id,
                change_summary="Workspace draft guardrails",
            )
            _report(
                "governance_policy_created",
                hitl=sum(rule.effect == "ask" for rule in (governance_policy.approval.policy if hasattr(governance_policy.approval, "policy") else governance_policy.approval).rules),
                blocked=sum(rule.effect == "deny" for rule in (governance_policy.approval.policy if hasattr(governance_policy.approval, "policy") else governance_policy.approval).rules),
            )
        except Exception:
            logger.exception("Failed to create governance policy for workspace %s", workspace_id)
            raise

    # ── Channels ──
    # Only create channels that have configured integrations.
    # Channels without credentials are flagged as suggestions.
    from packages.core.models.channel import ChannelConfig
    from packages.core.services.integration_resolution import (
        connected_integration_provider_keys,
        resolve_missing_integration_provider_key,
        supported_integration_provider_keys,
    )

    supported_providers = await supported_integration_provider_keys(db)
    configured_providers = await connected_integration_provider_keys(
        db,
        entity_id=session.entity_id,
        user_id=session.user_id,
    )

    flagged = [
        dict(item)
        for item in (fields.get("flagged_integrations") or [])
        if isinstance(item, dict)
    ]
    flagged_providers = {item.get("provider") for item in flagged}
    cc = fields.get("channel_config") or {}
    if not isinstance(cc, dict):
        cc = {}

    # Index subscriptions by service_key so we can bind channels → agents
    sub_by_service: Dict[str, Dict[str, str]] = {}
    for sd in created_subs:
        sk = sd.get("service_key")
        if sk:
            sub_by_service[sk] = sd

    # Only allow channel types that have a registered adapter in the platform.
    # The LLM architect may suggest arbitrary types — silently skip those.
    from packages.core.services.channels.base import registered_channel_types
    SUPPORTED_CHANNEL_TYPES = set(registered_channel_types())
    # Built-in channel types that don't need external integrations
    from packages.core.services.workspace_readiness import BUILT_IN_CHANNEL_TYPES

    from packages.core.services.workspace_channel_routes import (
        new_workspace_channel_binding,
        new_workspace_channel_config,
    )

    created_channel_configs: list[ChannelConfig] = []

    def _mk_channel(role: str, block: Dict[str, Any]) -> None:
        ch_type = str((block or {}).get("channel_type") or "").strip()
        if not ch_type:
            return

        if isinstance(fields.get("_blueprint_account_contract"), dict) and ch_type not in BUILT_IN_CHANNEL_TYPES:
            # Blueprint Drafts bind the user's preflight-selected account in
            # finalize_draft. Do not create a duplicate credentialless config.
            return

        # Reject channel types that have no adapter implementation
        if ch_type not in SUPPORTED_CHANNEL_TYPES:
            logger.info(
                "Skipping unsupported channel type %r suggested by architect (supported: %s)",
                ch_type, ", ".join(sorted(SUPPORTED_CHANNEL_TYPES)),
            )
            return

        provider = (block or {}).get("provider") or ch_type

        # Skip channels without configured integrations (except built-ins)
        if canonical_provider_key(provider) not in configured_providers and provider not in BUILT_IN_CHANNEL_TYPES:
            resolved_provider = resolve_missing_integration_provider_key(
                provider,
                supported_provider_keys=supported_providers,
                connected_provider_keys=configured_providers,
            )
            if resolved_provider is None:
                return
            if resolved_provider.provider not in flagged_providers:
                flag = {
                    "provider": resolved_provider.provider,
                    "purpose": block.get("purpose", "") or f"{role} channel",
                    "required": True,
                    "source": "channel_setup",
                }
                if resolved_provider.covered_provider:
                    flag["covered_provider"] = resolved_provider.covered_provider
                flagged.append(flag)
                flagged_providers.add(resolved_provider.provider)
            return  # Don't create — just flag

        channel_config = new_workspace_channel_config(
            entity_id=session.entity_id,
            user_id=session.user_id,
            workspace_id=workspace_id,
            role=role,
            block=block,
        )
        db.add(channel_config)
        created_channel_configs.append(channel_config)
        linked_service_key = block.get("linked_service_key") or ""

        # If the architect didn't already flag this provider AND it's
        # not the always-internal chat, surface it as needs-setup so
        # the operator knows credentials are missing.
        if (
            ch_type not in {"internal_chat"}
            and provider not in flagged_providers
            and bool(block.get("login_required", False))
        ):
            flagged.append({
                "provider": provider,
                "purpose": block.get("purpose", "") or f"{role} channel",
                "required": True,
                "linked_service_keys": [linked_service_key] if linked_service_key else [],
                "source": "channel_setup",
            })
            flagged_providers.add(provider)

    def _channel_block(raw: Any) -> Dict[str, Any]:
        if isinstance(raw, dict):
            block = dict(raw)
        elif isinstance(raw, str):
            block = {"channel_type": raw, "provider": raw}
        else:
            return {}
        channel_type = str(block.get("channel_type") or block.get("type") or "").strip().lower()
        if channel_type in {"chat", "internal", "internal chat"}:
            channel_type = "internal_chat"
        if channel_type:
            block["channel_type"] = channel_type
        return block

    def _materialize_channel(role: str, raw: Any) -> None:
        block = _channel_block(raw)
        if not block or block.get("channel_type") == "internal_chat":
            return
        _mk_channel(role, block)

    # New format: channels is a flat list
    for ch in (cc.get("channels") or []):
        block = _channel_block(ch)
        _materialize_channel(str(block.get("role") or "channel"), block)
    # Legacy format support
    if cc.get("primary_external_channel"):
        _materialize_channel("primary_external", cc["primary_external_channel"])
    if cc.get("internal_channel"):
        _materialize_channel("internal", cc["internal_channel"])
    for sec in (cc.get("secondary_external_channels") or []):
        _materialize_channel("secondary_external", sec)
    if flagged:
        # Sync any newly-discovered missing creds back to fields so the
        # workspace.settings persistence step below picks them up.
        fields["flagged_integrations"] = flagged

    await db.flush()

    # ── Create Channel binding rows ──
    # Channel rows are the gateway's dispatch target: they bind a
    # ChannelConfig to an AgentSubscription so inbound messages route
    # to the right agent. Without these, the channel_gateway has no
    # binding and drops inbound messages.
    for channel_config in created_channel_configs:
        # Find the subscription that handles this channel's linked service
        linked_sk = (channel_config.config or {}).get("linked_service_key")
        matched_sub = sub_by_service.get(linked_sk) if linked_sk else None
        # Fallback: use the first subscription (primary agent)
        if not matched_sub and created_subs:
            matched_sub = created_subs[0]

        db.add(new_workspace_channel_binding(
            channel_config,
            user_id=session.user_id,
            agent_id=matched_sub["agent_id"] if matched_sub else None,
            agent_subscription_id=matched_sub["subscription_id"] if matched_sub else None,
        ))

    await db.flush()

    automations_created = 0
    try:
        automations_created = await _install_workspace_draft_automations(
            db,
            entity_id=session.entity_id,
            workspace_id=workspace_id,
            automations=list(fields.get("automations") or []),
            sub_by_service=sub_by_service,
            created_subs=created_subs,
            user_id=session.user_id,
            default_timezone=await _user_timezone(db, session.user_id),
        )
    except Exception as exc:
        logger.exception("Failed to install workspace draft automations for %s", workspace_id)
        raise WorkspaceProvisioningError(
            "Could not install the workspace's declared automations"
        ) from exc
    if automations_created:
        _report("automations_scheduled", count=automations_created)

    _report(
        "team_and_knowledge_done",
        staff=len(fields.get("staff_assignments") or []),
        knowledge=len(fields.get("knowledge_attachments") or []),
        channels=(
            (1 if (fields.get("channel_config") or {}).get("primary_external_channel") else 0)
            + (1 if (fields.get("channel_config") or {}).get("internal_channel") else 0)
            + len((fields.get("channel_config") or {}).get("secondary_external_channels") or [])
        ),
    )

    # Seed default automation skills
    try:
        await seed_workspace_skills(db, session.entity_id, workspace_id)
    except Exception:
        logger.exception("Failed to seed default workspace skills for %s", workspace_id)
    _report("default_skills_seeded")

    # Seed the workspace memory directory layout + initial guidance
    # entries so Strategist and Planner have context from day 1.
    try:
        from packages.core.memory.repo import ensure_workspace_memory_dirs
        from packages.core.memory.seed import seed_workspace_memory
        from packages.core.memory.canonical import ensure_workspace_memory_docs
        from packages.core.services.entity_fs import provision_entity_filesystem

        # Run memory seeding inside a savepoint so a failure doesn't
        # poison the main transaction (which already holds the workspace
        # + agent subscription rows).
        async with db.begin_nested():
            provision_entity_filesystem(session.entity_id)
            ensure_workspace_memory_dirs(session.entity_id, workspace_id)
            ensure_workspace_memory_docs(
                session.entity_id,
                workspace_id,
                workspace_name=fields.get("name", "Unnamed Workspace"),
                workspace_kind=fields.get("kind"),
            )
            await seed_workspace_memory(
                db,
                entity_id=session.entity_id,
                workspace_id=workspace_id,
                workspace_name=fields.get("name", "Unnamed Workspace"),
                workspace_kind=fields.get("kind"),
                services=fields.get("services", []),
            )
    except Exception:
        logger.exception(
            "Failed to seed workspace memory layout for %s", workspace_id,
        )

    _report("memory_seeded")

    # ── Materialize Goal DB rows from operating_model.goals[] ──────────
    # Without real Goal rows, the Strategist has nothing to reason about.
    stats_by_key = await materialize_draft_stats(
        db, entity_id=session.entity_id, workspace_id=workspace_id,
        definitions=stat_definitions,
        goal_stat_keys={goal["stat_key"] for goal in normalized_goals if goal.get("stat_key")},
    )
    goals_data = operating_model.get("goals", [])
    goals_created = 0
    for g in goals_data:
        if not isinstance(g, dict):
            raise WorkspaceProvisioningError("Workspace goal must be a structured object")
        raw_target = g.get("target_value") if g.get("target_value") is not None else g.get("target")
        measurement_cadence = str(
            g.get("measurement_cadence") or g.get("cadence") or ""
        ).strip()
        if raw_target in (None, "") or not measurement_cadence:
            raise WorkspaceProvisioningError(
                "Workspace goals require a user-confirmed target and cadence"
            )
        from packages.core.goals.scheduling import validate_measurement_cadence

        try:
            measurement_cadence = validate_measurement_cadence(measurement_cadence)
        except ValueError as exc:
            raise WorkspaceProvisioningError(str(exc)) from exc
        title = g.get("title") or g.get("goal_key", "Untitled Goal")
        metric_key = (
            g.get("metric_key")
            or g.get("goal_key", title).lower().replace(" ", "_").replace("-", "_")
        )
        goal_key = str(g.get("goal_key") or "").strip()
        target_val = _coerce_goal_number(raw_target)
        baseline_val = None
        if g.get("baseline_value") is not None:
            baseline_val = _coerce_goal_number(g["baseline_value"])
        from packages.core.goals.scheduling import (
            default_workspace_measurement_source,
            is_workspace_internal_measurement_source,
        )

        linked_stat = stats_by_key.get(g.get("stat_key"))
        from packages.core.goals.period import (
            normalize_goal_period,
            validate_period_for_stat_window,
        )

        try:
            period = normalize_goal_period(g.get("period"))
            if linked_stat is not None:
                validate_period_for_stat_window(period, linked_stat.window)
        except ValueError as exc:
            raise WorkspaceProvisioningError(str(exc)) from exc
        measurement_source = None if linked_stat else default_workspace_measurement_source(
            g.get("measurement_source"),
            workspace_id=workspace_id,
        )
        if measurement_source and is_workspace_internal_measurement_source(measurement_source):
            baseline_val = baseline_val if baseline_val is not None else Decimal("0")

        goal = Goal(
            id=generate_ulid(),
            entity_id=session.entity_id,
            workspace_id=workspace_id,
            stat_id=linked_stat.id if linked_stat else None,
            title=title,
            description=g.get("description"),
            goal_key=goal_key,
            metric_key=metric_key,
            target_value=target_val,
            baseline_value=baseline_val,
            period=period,
            measurement_source=measurement_source,
            measurement_cadence=None if linked_stat else measurement_cadence,
            priority=int(g.get("priority", 3)),
            status="active",
            pace_status="unknown",
        )
        db.add(goal)
        await db.flush()
        from packages.core.revisions import record_created

        await record_created(db, goal, summary=f"Added the goal “{goal.title}”")
        goals_created += 1

        # Schedule periodic measurement only for automatic sources. Manual
        # goals are updated by explicit user/tool measurements.
        try:
            from packages.core.goals.scheduling import (
                install_measurement_schedule,
                should_install_measurement_schedule,
            )
            # Goal measurement is governed by the same Workspace runtime
            # switch as Strategist/evolution schedules.  Provisioning may
            # still be in ``needs_setup`` here; the final runtime install
            # below will create the job only once the Workspace is active.
            if (
                workspace.status == "active"
                and bool(workspace.heartbeat_enabled)
                and should_install_measurement_schedule(goal)
            ):
                await install_measurement_schedule(db, goal)
        except Exception:
            logger.exception(
                "Failed to install measurement schedule for goal %s",
                goal.id,
            )

    # ── Persist any flagged integrations on the workspace ──
    # The architect surfaces missing integrations (e.g. user hasn't
    # connected Twitter yet) so the UI can render a "needs setup" panel.
    flagged = await _resolve_workspace_flagged_integrations(
        db,
        entity_id=session.entity_id,
        user_id=session.user_id,
        flagged=list(fields.get("flagged_integrations") or []),
    )
    if flagged:
        ws_settings = dict(workspace.settings or {})
        ws_settings["flagged_integrations"] = flagged
        workspace.settings = ws_settings
    # A requested integration that is not connected stays a pending
    # requirement; ask the owner to connect it right where they land.
    await db.flush()
    try:
        from packages.core.services.workspace_connection_status import ask_to_connect_pending_integrations

        async with db.begin_nested():
            asked = await ask_to_connect_pending_integrations(
                db, workspace=workspace, user_id=session.user_id, publish_event=False,
            )
        if asked:
            _report("connection_questions_posted", providers=asked)
    except Exception:
        logger.exception("Failed to ask to connect pending integrations for %s", workspace_id)

    # Seed generated workspace state/file caches after goals, agents, knowledge,
    # and integration hints exist so the first Strategist run has a useful map.
    try:
        from packages.core.services.workspace_state_files import refresh_workspace_state_files

        await refresh_workspace_state_files(db, workspace)
        _report("state_files_seeded")
    except Exception:
        logger.exception("Failed to seed workspace state/file caches for %s", workspace_id)

    # ── Apply the explicit autonomous-runtime choice ──────────────────
    # Goals remain optional direction/measurement metadata. For new UI-mode
    # Workspaces, ``active`` means the Strategist is enabled; Workflow/manual
    # mode stays ``paused`` while its own enabled deployments remain runnable.
    heartbeat_cadence = (
        fields.get("heartbeat_cadence")
        or operating_model.get("heartbeat_cadence")
        or "0 9 * * *"  # daily at 9am
    )
    runtime_ready = bool(declared_service_keys and created_subs)
    autonomous_enabled = bool(
        fields.get(
            "heartbeat_enabled",
            operating_model.get("heartbeat_enabled", False),
        )
    )
    # A creation UI draft explicitly records whether the Strategist owns the
    # Workspace runtime. Workflow/manual mode remains available for its own
    # enabled deployments, but its Strategist starts paused. Keep legacy
    # drafts without that explicit mode on their historical lifecycle.
    explicit_runtime_mode = uses_ui_runtime_mode(fields)
    if not runtime_ready:
        workspace.status = "needs_setup"
    elif explicit_runtime_mode and not autonomous_enabled:
        workspace.status = "paused"
    else:
        workspace.status = "active"
    workspace.heartbeat_enabled = runtime_ready and autonomous_enabled
    workspace.heartbeat_cadence = heartbeat_cadence
    workspace_settings = dict(workspace.settings or {})
    # Scheduling is not approval. Automatic reviews may prepare proposals,
    # but only the Workspace governance policy can authorize their execution.
    workspace_settings["provisioning"] = {
        "status": "ready" if runtime_ready else "needs_setup",
        "declared_service_count": len(declared_service_keys),
        "materialized_service_count": len(materialized_service_keys),
        "worker_bound_subscription_count": len(created_subs),
        "goal_count": goals_created,
        "stat_count": len(stats_by_key),
        "starter_document_count": len(starter_doc_requests),
        "post_commit_dispatch": "pending" if runtime_ready else "not_required",
    }
    workspace.settings = workspace_settings

    # Install built-in runtime schedules. Without this the cadence is
    # set on the Workspace row but the recurring review/evolution loops
    # never actually fire.
    if workspace.heartbeat_enabled:
        try:
            from packages.core.services.workspace_runtime import install_workspace_runtime_schedules
            await install_workspace_runtime_schedules(
                db, workspace, cadence=heartbeat_cadence, user_id=session.user_id,
            )
        except Exception as exc:
            logger.exception(
                "Failed to install workspace runtime schedules for %s",
                workspace_id,
            )
            raise WorkspaceProvisioningError(
                "Could not install the workspace runtime schedules"
            ) from exc
        _report("runtime_scheduled", heartbeat_cadence=heartbeat_cadence)
        from packages.core.services.workspace_initial_review import prepare_initial_workspace_review

        await prepare_initial_workspace_review(db, workspace)
    elif not runtime_ready:
        missing_runtime_parts: list[str] = []
        if not declared_service_keys or not created_subs:
            missing_runtime_parts.append("executable_services")
        _report("runtime_needs_setup", missing=missing_runtime_parts)

    # Automations were created while the Workspace was still provisioning, so
    # the scheduler held them. The shared lifecycle contract releases them
    # now that the Workspace has its final state (a paused Workspace keeps
    # its autonomy Jobs held until it is started).
    from packages.core.services.scheduler_service import release_workspace_held_jobs

    await release_workspace_held_jobs(db, workspace)

    # NOTE: previously this seeded a "Review and configure {workspace}"
    # starter task to nudge the user. Removed — the wizard already walks
    # goals / agent mappings / channels, so nothing's left to review.
    # An empty Kanban on a fresh workspace is the correct signal.

    await db.flush()

    # Record creation activity
    activity = WorkspaceActivity(
        id=generate_ulid(),
        workspace_id=workspace_id,
        entity_id=session.entity_id,
        event_type="workspace_created",
        summary=f"Workspace '{fields.get('name', '')}' created via setup wizard",
        details={
            "kind": fields.get("kind"),
            "services_count": len(fields.get("services", [])),
            "agent_mappings_count": len(agent_mappings),
            "goals_created": goals_created,
            "heartbeat_cadence": heartbeat_cadence,
            "status": workspace.status,
        },
    )
    db.add(activity)
    await db.flush()

    # Celery work is intentionally dispatched by the API only after this
    # transaction commits. Workers must never observe an uncommitted workspace.
    _report("post_commit_dispatch_pending", workspace_id=workspace_id)
    return workspace_id


async def _workspace_agent_greeting_payload(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
) -> list[dict[str, str]]:
    subscriptions = list((await db.execute(
        select(AgentSubscription).where(
            AgentSubscription.workspace_id == workspace_id,
            AgentSubscription.entity_id == entity_id,
            AgentSubscription.status == "active",
        ).order_by(AgentSubscription.created_at.asc(), AgentSubscription.id.asc())
    )).scalars().all())
    # Chat membership is per Agent, even when that Agent serves several roles.
    subscriptions_by_agent: dict[str, list[AgentSubscription]] = {}
    for subscription in subscriptions:
        subscriptions_by_agent.setdefault(subscription.agent_id, []).append(subscription)
    agent_ids = list(subscriptions_by_agent)
    agents = list((await db.execute(
        select(Agent).where(Agent.id.in_(agent_ids))
    )).scalars().all()) if agent_ids else []
    agents_by_id = {agent.id: agent for agent in agents}
    return [
        {
            "subscription_id": agent_subscriptions[0].id,
            "agent_id": agent_id,
            "agent_name": getattr(agents_by_id.get(agent_id), "name", None) or "Agent",
            "service_key": ", ".join(dict.fromkeys(
                subscription.service_key or "general"
                for subscription in agent_subscriptions
            )),
            "system_prompt": getattr(agents_by_id.get(agent_id), "system_prompt", None) or "",
        }
        for agent_id, agent_subscriptions in subscriptions_by_agent.items()
    ]


async def dispatch_workspace_agent_greetings_once(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
    progress: Optional[Any] = None,
) -> dict[str, Any]:
    """Dispatch Blueprint-path greetings without consuming normal startup."""

    def _report(step: str, **payload: Any) -> None:
        if progress is None:
            return
        try:
            progress(step, payload)
        except Exception:
            pass

    workspace = (await db.execute(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.entity_id == entity_id,
            Workspace.deleted_at.is_(None),
        ).with_for_update()
    )).scalar_one_or_none()
    if workspace is None:
        return {
            "workspace_id": workspace_id,
            "agent_greetings_dispatched": False,
            "reason": "not_found",
        }

    settings = dict(workspace.settings or {})
    provisioning = dict(settings.get("provisioning") or {})
    dispatch_status = str(
        provisioning.get("agent_greetings_dispatch") or "pending"
    )
    if (
        dispatch_status in {"dispatching", "dispatched"}
        or provisioning.get("agent_greetings_dispatched") is True
    ):
        return {
            "workspace_id": workspace_id,
            "agent_greetings_dispatched": bool(
                provisioning.get("agent_greetings_dispatched")
            ),
            "reason": f"already_{dispatch_status}",
        }
    if workspace.status != "active":
        provisioning["agent_greetings_dispatch"] = "not_required"
        provisioning["agent_greetings_dispatched"] = False
        settings["provisioning"] = provisioning
        workspace.settings = settings
        await db.flush()
        return {
            "workspace_id": workspace_id,
            "agent_greetings_dispatched": False,
            "reason": f"workspace_{workspace.status}",
        }

    workspace_name = workspace.name
    workspace_kind = workspace.kind or ""
    provisioning["agent_greetings_dispatch"] = "dispatching"
    settings["provisioning"] = provisioning
    workspace.settings = settings
    await db.commit()

    greeting_payload = await _workspace_agent_greeting_payload(
        db,
        workspace_id=workspace_id,
        entity_id=entity_id,
    )
    greeting_dispatched = False
    warning = ""
    if greeting_payload:
        from packages.core.tasks.ai_tasks import send_agent_greetings

        try:
            send_agent_greetings.delay(
                entity_id,
                workspace_id,
                workspace_name,
                workspace_kind,
                greeting_payload,
            )
            greeting_dispatched = True
            _report("agent_greetings_dispatched", count=len(greeting_payload))
        except Exception as exc:
            logger.warning(
                "Failed to dispatch agent greetings for %s",
                workspace_id,
                exc_info=True,
            )
            warning = str(exc)[:500] or type(exc).__name__

    locked_workspace = (await db.execute(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.entity_id == entity_id,
            Workspace.deleted_at.is_(None),
        ).with_for_update()
    )).scalar_one_or_none()
    if locked_workspace is not None:
        final_settings = dict(locked_workspace.settings or {})
        final_provisioning = dict(final_settings.get("provisioning") or {})
        final_provisioning["agent_greetings_dispatch"] = (
            "failed" if warning else "dispatched"
        )
        final_provisioning["agent_greetings_dispatched"] = greeting_dispatched
        if warning:
            final_provisioning["agent_greetings_dispatch_error"] = warning
        else:
            final_provisioning.pop("agent_greetings_dispatch_error", None)
        final_settings["provisioning"] = final_provisioning
        locked_workspace.settings = final_settings
        await db.flush()

    return {
        "workspace_id": workspace_id,
        "agent_greetings_dispatched": greeting_dispatched,
        "reason": (
            "dispatch_failed"
            if warning
            else "dispatched"
            if greeting_payload
            else "no_active_agents"
        ),
        "warnings": [f"agent_greetings: {warning}"] if warning else [],
    }


async def dispatch_workspace_post_commit(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
    progress: Optional[Any] = None,
    strategist_countdown_seconds: int = 5,
) -> dict[str, Any]:
    """Dispatch workspace startup jobs after the materialization commit.

    This function is deliberately best-effort: the durable workspace already
    exists. Dispatch failures are recorded in provisioning metadata so repair
    jobs and the UI can surface them without rolling back committed state.
    The function commits its idempotency claim before enqueueing. The caller
    commits the final dispatch metadata update.
    """

    def _report(step: str, **payload: Any) -> None:
        if progress is None:
            return
        try:
            progress(step, payload)
        except Exception:
            pass

    workspace = (await db.execute(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.entity_id == entity_id,
            Workspace.deleted_at.is_(None),
        ).with_for_update()
    )).scalar_one_or_none()
    if workspace is None:
        return {"workspace_id": workspace_id, "dispatched": False, "reason": "not_found"}

    settings = dict(workspace.settings or {})
    provisioning = dict(settings.get("provisioning") or {})
    dispatch_status = str(provisioning.get("post_commit_dispatch") or "pending")
    if dispatch_status in {"dispatching", "dispatched", "partial"}:
        return {
            "workspace_id": workspace_id,
            "dispatched": dispatch_status == "dispatched",
            "reason": f"already_{dispatch_status}",
        }
    if workspace.status != "active":
        provisioning["post_commit_dispatch"] = "not_required"
        settings["provisioning"] = provisioning
        workspace.settings = settings
        await db.flush()
        return {
            "workspace_id": workspace_id,
            "dispatched": False,
            "reason": f"workspace_{workspace.status}",
        }

    # Commit an idempotency claim before touching Celery. Concurrent finalize
    # requests can now observe `dispatching` and must not enqueue duplicates.
    provisioning["post_commit_dispatch"] = "dispatching"
    settings["provisioning"] = provisioning
    workspace.settings = settings
    await db.commit()

    warnings: list[str] = []
    greeting_dispatched = False
    starter_documents_dispatched = 0
    strategist_dispatched = False
    strategist_eta_s = max(0, int(strategist_countdown_seconds))

    from packages.core.models.document import DocumentGroup
    from packages.core.tasks.ai_tasks import (
        generate_knowledge_content,
        run_strategist_review,
        send_agent_greetings,
    )

    greeting_payload = await _workspace_agent_greeting_payload(
        db,
        workspace_id=workspace.id,
        entity_id=workspace.entity_id,
    )
    if greeting_payload:
        try:
            send_agent_greetings.delay(
                workspace.entity_id,
                workspace.id,
                workspace.name,
                workspace.kind or "",
                greeting_payload,
            )
            greeting_dispatched = True
            _report("agent_greetings_dispatched", count=len(greeting_payload))
        except Exception as exc:
            logger.warning("Failed to dispatch agent greetings for %s", workspace.id, exc_info=True)
            warnings.append(f"agent_greetings: {exc}")

    groups = list((await db.execute(
        select(DocumentGroup).where(
            DocumentGroup.workspace_id == workspace.id,
            DocumentGroup.entity_id == workspace.entity_id,
        )
    )).scalars().all())
    for group in groups:
        unstored_source_ids = (group.settings or {}).get("unstored_source_ids")
        if unstored_source_ids:
            from packages.core.services.platform_faults import report_platform_fault

            await report_platform_fault(
                target=f"workspace:{workspace.id}",
                code="knowledge_draft_source_not_stored",
                summary="Draft link sources could not be stored when this Workspace was created.",
                context={"group_id": group.id, "source_ids": unstored_source_ids},
            )
        starter = dict((group.settings or {}).get("starter_document") or {})
        if str(starter.get("status") or "").lower() != "scheduled":
            continue
        try:
            generate_knowledge_content.delay(
                workspace.entity_id,
                workspace.id,
                group.id,
                group.name,
                str((group.settings or {}).get("purpose") or ""),
                workspace.name,
                workspace.kind or "",
                workspace.primary_work or "",
                starter.get("task_key"),
                starter.get("source_excerpt"),
                starter.get("outline"),
            )
            starter_documents_dispatched += 1
        except Exception as exc:
            logger.warning(
                "Failed to dispatch starter knowledge for workspace %s group %s",
                workspace.id,
                group.id,
                exc_info=True,
            )
            warnings.append(f"starter_document:{group.id}: {exc}")
    if starter_documents_dispatched:
        _report("starter_documents_dispatched", count=starter_documents_dispatched)

    # A Workspace with no picture of its own gets a cover made for its App page.
    from packages.core.services.workspace_cover import wants_cover

    if wants_cover(workspace):
        try:
            from packages.core.tasks.workspace_cover_tasks import generate_workspace_cover_task

            generate_workspace_cover_task.delay(workspace.id)
            _report("cover_dispatched")
        except Exception as exc:  # noqa: BLE001 - the page keeps its colour band
            logger.warning("Failed to dispatch the cover of workspace %s", workspace.id, exc_info=True)
            warnings.append(f"cover: {exc}")

    if workspace.heartbeat_enabled:
        try:
            from packages.core.strategist import ReviewTrigger, ReviewTriggerKind
            if ((workspace.settings or {}).get("provisioning") or {}).get("initial_review_run_id"):
                from packages.core.services.workspace_initial_review import dispatch_initial_workspace_review

                strategist_eta_s = 0
                strategist_dispatched = await dispatch_initial_workspace_review(db, workspace)
                if not strategist_dispatched:
                    warnings.append("strategist_review: durable initial dispatch pending")
            else:
                run_strategist_review.apply_async(
                    args=[workspace.id],
                    kwargs={
                        **ReviewTrigger(
                            kind=ReviewTriggerKind.EVENT, detail="workspace created",
                        ).celery_kwargs(),
                        "user_id": (workspace.settings or {}).get("created_by_user_id"),
                    },
                    countdown=strategist_eta_s,
                )
                strategist_dispatched = True
            if strategist_dispatched:
                _report("strategist_dispatched", eta_seconds=strategist_eta_s)
        except Exception as exc:
            logger.warning("Failed to dispatch first strategist review for %s", workspace.id, exc_info=True)
            warnings.append(f"strategist_review: {exc}")

    # The idempotency claim above commits ``workspace.settings`` midway through
    # this function, and external dispatch leaves a window for another settings
    # writer. Re-lock and reload before merging the terminal status so an access
    # policy change made during dispatch cannot be restored from stale JSON.
    from packages.core.services.workspace_access import (
        lock_workspace_access_boundary,
    )

    locked_workspace = await lock_workspace_access_boundary(
        db,
        workspace_id=workspace_id,
        entity_id=entity_id,
    )
    if locked_workspace is None or locked_workspace.deleted_at is not None:
        return {
            "workspace_id": workspace_id,
            "dispatched": not warnings,
            "warnings": warnings,
            "agent_greetings_dispatched": greeting_dispatched,
            "starter_documents_dispatched": starter_documents_dispatched,
            "strategist_dispatched": strategist_dispatched,
            "strategist_eta_seconds": (
                strategist_eta_s if strategist_dispatched else None
            ),
        }
    workspace = locked_workspace
    final_settings = dict(workspace.settings or {})
    final_provisioning = dict(final_settings.get("provisioning") or {})
    final_provisioning["post_commit_dispatch"] = "partial" if warnings else "dispatched"
    final_provisioning["dispatch_warnings"] = warnings
    final_provisioning["agent_greetings_dispatched"] = greeting_dispatched
    final_provisioning["starter_documents_dispatched"] = starter_documents_dispatched
    final_provisioning["strategist_dispatched"] = strategist_dispatched
    final_settings["provisioning"] = final_provisioning
    workspace.settings = final_settings
    await db.flush()
    return {
        "workspace_id": workspace.id,
        "dispatched": not warnings,
        "warnings": warnings,
        "agent_greetings_dispatched": greeting_dispatched,
        "starter_documents_dispatched": starter_documents_dispatched,
        "strategist_dispatched": strategist_dispatched,
        "strategist_eta_seconds": strategist_eta_s if strategist_dispatched else None,
    }


async def record_workspace_post_commit_dispatch_failure(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
    error: Exception,
) -> None:
    """Record an unexpected dispatcher failure without undoing creation."""
    from packages.core.services.workspace_access import (
        lock_workspace_access_boundary,
    )

    workspace = await lock_workspace_access_boundary(
        db,
        workspace_id=workspace_id,
        entity_id=entity_id,
    )
    if workspace is None or workspace.deleted_at is not None:
        return
    settings = dict(workspace.settings or {})
    provisioning = dict(settings.get("provisioning") or {})
    provisioning["post_commit_dispatch"] = "failed"
    provisioning["dispatch_warnings"] = [f"startup_dispatch: {str(error)[:500]}"]
    settings["provisioning"] = provisioning
    workspace.settings = settings
    await db.flush()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_STATUS_RE = re.compile(
    r"<workspace_setup>\s*(.*?)\s*</workspace_setup>",
    re.DOTALL,
)


def _extract_status_block(text: str) -> Optional[Dict[str, Any]]:
    """Extract the JSON status block from LLM response."""
    match = _STATUS_RE.search(text)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        logger.warning("Failed to parse workspace_setup status block")
        return None


def _strip_status_block(text: str) -> str:
    """Remove the status block from the visible response."""
    return _STATUS_RE.sub("", text)


async def _build_setup_context(
    entity_id: str,
    db: AsyncSession,
    *,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build hidden context with available agents, channels, and integrations."""
    entity_agents = await _fetch_entity_agents(entity_id, db)
    marketplace_agents = await _fetch_marketplace_agents(db)

    # ── Integration inventory (reusable service function) ──
    from packages.core.services.integration_service import get_integration_inventory
    inventory = await get_integration_inventory(db, entity_id, user_id=user_id)
    channel_providers = inventory["channels"]
    configured_integrations = inventory["integrations"]

    # Existing knowledge bases (document groups + doc counts)
    existing_knowledge = []
    try:
        from packages.core.models.document import DocumentGroup, Document, DocumentGroupMember
        from sqlalchemy import func as sqlfunc
        rows = (await db.execute(
            select(
                DocumentGroup.id, DocumentGroup.name,
                DocumentGroup.workspace_id,
                sqlfunc.count(Document.id).label("doc_count"),
            )
            .outerjoin(DocumentGroupMember, DocumentGroupMember.group_id == DocumentGroup.id)
            .outerjoin(
                Document,
                (Document.id == DocumentGroupMember.document_id)
                & (Document.entity_id == DocumentGroup.entity_id),
            )
            .where(DocumentGroup.entity_id == entity_id)
            .group_by(DocumentGroup.id)
        )).all()
        existing_knowledge = [
            {"id": r.id, "name": r.name, "workspace_id": r.workspace_id, "doc_count": r.doc_count}
            for r in rows
        ]
    except Exception:
        pass

    return {
        "entity_agents": entity_agents,
        "marketplace_agents": marketplace_agents,
        "available_channels": channel_providers,
        "configured_integrations": configured_integrations,
        "existing_knowledge": existing_knowledge,
    }


async def _fetch_entity_agents(
    entity_id: str, db: AsyncSession
) -> List[Dict[str, Any]]:
    """Fetch agents owned by the entity, including their tool bindings."""
    result = await db.execute(
        select(Agent).where(
            Agent.entity_id == entity_id,
            Agent.deleted_at.is_(None),
            Agent.status == "active",
        )
    )
    agents = result.scalars().all()
    agent_ids = [a.id for a in agents]

    agent_tools: Dict[str, List[str]] = {agent_id: [] for agent_id in agent_ids}
    agent_skills: Dict[str, List[str]] = {agent_id: [] for agent_id in agent_ids}
    agent_integrations: Dict[str, List[str]] = {agent_id: [] for agent_id in agent_ids}
    if agent_ids:
        try:
            from packages.core.models.workspace import AgentToolBinding, ToolDefinition

            tool_rows = (await db.execute(
                select(AgentToolBinding.agent_id, ToolDefinition.name)
                .join(ToolDefinition, ToolDefinition.id == AgentToolBinding.tool_id)
                .where(
                    AgentToolBinding.agent_id.in_(agent_ids),
                    ToolDefinition.status == "active",
                )
            )).all()
            for agent_id, tool_name in tool_rows:
                if tool_name:
                    agent_tools.setdefault(agent_id, []).append(tool_name)
        except Exception:
            pass

        try:
            from sqlalchemy import and_, or_
            from packages.core.models.skill import AgentSkillBinding, Skill

            skill_rows = (await db.execute(
                select(AgentSkillBinding.agent_id, Skill)
                .join(Skill, Skill.id == AgentSkillBinding.skill_id)
                .where(
                    AgentSkillBinding.agent_id.in_(agent_ids),
                    AgentSkillBinding.status == "active",
                    Skill.status == "active",
                    or_(
                        Skill.entity_id == entity_id,
                        and_(
                            Skill.entity_id.is_(None),
                            Skill.is_public.is_(True),
                        ),
                    ),
                )
            )).all()
            for agent_id, skill in skill_rows:
                ref = skill.slug or skill.name or skill.id
                if ref:
                    agent_skills.setdefault(agent_id, []).append(ref)
        except Exception:
            pass

    try:
        from packages.core.models.mcp import AgentMCPBinding, MCPServer
        if agent_ids:
            rows = (await db.execute(
                select(AgentMCPBinding.agent_id, MCPServer.server_key)
                .join(MCPServer, MCPServer.id == AgentMCPBinding.mcp_server_id)
                .where(
                    AgentMCPBinding.agent_id.in_(agent_ids),
                    AgentMCPBinding.status == "active",
                    MCPServer.status == "active",
                )
            )).all()
            for agent_id, server_key in rows:
                if server_key:
                    agent_integrations.setdefault(agent_id, []).append(server_key)
    except Exception:
        pass

    return [
        {
            "id": a.id,
            "name": a.name,
            "description": a.description or "",
            "category": a.category or "",
            "tags": a.tags or [],
            "tools": sorted(set(agent_tools.get(a.id, []))),
            "skills": sorted(set(agent_skills.get(a.id, []))),
            "integrations": sorted(set(agent_integrations.get(a.id, []))),
            "source": "entity",
        }
        for a in agents
    ]


async def _fetch_marketplace_agents(db: AsyncSession) -> List[Dict[str, Any]]:
    """Fetch public marketplace template agents."""
    result = await db.execute(
        select(Agent).where(
            Agent.is_template == True,  # noqa: E712
            Agent.is_public == True,  # noqa: E712
            Agent.deleted_at.is_(None),
        ).limit(50)
    )
    agents = result.scalars().all()
    return [
        {
            "id": a.id,
            "name": a.name,
            "description": a.description or "",
            "category": a.category or "",
            "tags": a.tags or [],
            "tools": [],
            "skills": [],
            "integrations": [],
            "source": _PUBLIC_TEMPLATE_AGENT_SOURCE,
        }
        for a in agents
    ]


# ---------------------------------------------------------------------------
# Custom-agent provisioning (called from finalize_setup for create_custom)
# ---------------------------------------------------------------------------

async def _provision_custom_agent_for_mapping(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str = "",
    workspace_name: str,
    operating_context: str,
    primary_work: str,
    mapping: Dict[str, Any],
    requester_user_id: str | None = None,
) -> Tuple[str, str]:
    """Thin adapter from a workspace-architect mapping to the public
    ``agent_provisioning_service.provision_custom_agent`` function.

    The provisioning logic itself (Agent row + tool/skill/mcp bindings +
    auto-create missing skills) lives in the dedicated service module
    so any caller -- finalize, retroactive auto-map button, an operator
    CLI -- can reuse it without depending on workspace_setup_service.
    """
    from packages.core.services.agent_provisioning_service import (
        provision_custom_agent, spec_from_create_agent_draft,
    )

    create_draft = dict(mapping.get("create_agent_draft") or {})
    _ensure_workspace_custom_agent_tool_bindings(create_draft)
    spec = spec_from_create_agent_draft(
        create_draft,
        workspace_id=workspace_id,
        workspace_name=workspace_name,
        operating_context=operating_context,
        primary_work=primary_work,
        service_key=mapping.get("service_key", ""),
    )
    result = await provision_custom_agent(
        db, entity_id=entity_id, spec=spec, requester_user_id=requester_user_id,
    )
    unresolved_bindings = [
        warning
        for warning in result.warnings
        if warning.startswith(("tool not found:", "skill not found:", "mcp server not found:"))
    ]
    if unresolved_bindings:
        raise WorkspaceProvisioningError(
            "Custom agent references unavailable bindings: " + "; ".join(unresolved_bindings)
        )
    return result.agent_id, result.agent_name


def _ensure_workspace_custom_agent_tool_bindings(create_draft: Dict[str, Any]) -> None:
    """Normalize capability-first bindings for workspace-created custom agents.

    ``create_draft`` comes from an LLM-authored workspace setup proposal. Newer
    proposals may include ``business_capabilities``; older resolver paths only
    know raw ``tool_bindings`` or that a custom agent is needed. Runtime owns
    the merge/expansion so setup and provisioning don't drift.
    """
    has_skills = bool(
        create_draft.get("skill_bindings")
        or create_draft.get("skill_binding_refs")
        or create_draft.get("missing_skill_specs")
    )
    create_draft["tool_bindings"] = list(
        normalize_workspace_custom_agent_tool_bindings(
            create_draft.get("tool_bindings") or [],
            business_capability_ids=create_draft.get("business_capabilities") or [],
            has_skills=has_skills,
        )
    )
