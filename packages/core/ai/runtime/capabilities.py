from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from packages.core.ai.runtime.channel_tools import RUNTIME_CHANNEL_ATTACHMENT_TOOL_NAME
from packages.core.ai.runtime.profiles import (
    EXTERNAL_RUNTIME_PROFILES,
    INTERNAL_RUNTIME_PROFILES,
    RuntimeProfile,
)


RiskLevel = Literal["safe", "write", "external", "destructive", "financial", "admin"]

# Canonical registry of the management tool *family*.  This is used to keep
# capability visibility, approval policy, runtime-envelope injection, and
# self-management blocking in sync.  It is not an Agent instance, schedule,
# subscription, or delivery-destination configuration.
AGENT_INITIATIVE_TOOL_NAMES = (
    "create_agent_initiative",
    "list_agent_initiatives",
    "get_agent_initiative",
    "update_agent_initiative",
    "mute_agent_initiative",
    "unmute_agent_initiative",
    "pause_agent_initiative",
    "resume_agent_initiative",
    "delete_agent_initiative",
    "run_agent_initiative_now",
    "list_agent_initiative_runs",
)

_INTERNAL_PROFILES = (
    RuntimeProfile.OWNER_COPILOT,
    RuntimeProfile.AGENT_DELEGATE,
    RuntimeProfile.WORKSPACE_OPERATOR,
    RuntimeProfile.WORKSPACE_ARCHITECT,
    RuntimeProfile.TASK_WORKER_FEEDBACK,
    RuntimeProfile.WORKFLOW_STEP,
    RuntimeProfile.BACKGROUND_WORKER,
)
_CUSTOMER_SAFE_PROFILES = tuple(
    profile for profile in RuntimeProfile if profile in EXTERNAL_RUNTIME_PROFILES
)
_VOICE_AND_EDITOR_PROFILES = (
    RuntimeProfile.FILE_EDITOR_PATCH,
    RuntimeProfile.VOICE_SAFE,
)
_ALL_RUNTIME_PROFILES = _INTERNAL_PROFILES + _CUSTOMER_SAFE_PROFILES + _VOICE_AND_EDITOR_PROFILES

def _sandbox_execute_tool_names() -> tuple[str, ...]:
    names: tuple[str, ...] = ("sandbox", "video_edit")
    return names


_TOOL_CAPABILITY_ALIAS_TARGETS = {
    "sandbox_create": "sandbox",
    "sandbox_exec": "sandbox",
    "sandbox_status": "sandbox",
    "sandbox_respond": "sandbox",
    "sandbox_cancel": "sandbox",
    "sandbox_read_file": "sandbox",
    "sandbox_write_file": "sandbox",
    "sandbox_save_result": "sandbox",
    "sandbox_destroy": "sandbox",
}


@dataclass(frozen=True)
class BusinessCapability:
    id: str
    name: str
    description: str
    tool_names: tuple[str, ...] = ()
    profiles: tuple[RuntimeProfile, ...] = ()
    risk_level: RiskLevel = "safe"
    required_approval: bool = False
    metadata: dict = field(default_factory=dict)
    output_shape: str | None = None
    """Canonical shape name from packages.core.contracts.shapes; None = unconstrained (legacy)."""


CORE_CAPABILITIES: dict[str, BusinessCapability] = {
    "response.render": BusinessCapability(
        id="response.render",
        name="Interactive response rendering",
        description="Render a validated template or sandboxed HTML surface in Manor web chat.",
        tool_names=("render_response_surface",),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
        ),
    ),
    "runtime.discovery": BusinessCapability(
        id="runtime.discovery",
        name="Runtime discovery",
        description="Discover tools and skills that are visible in this runtime surface.",
        tool_names=("search_tools", "call_tool", "list_skills", "get_skill_details"),
        profiles=_ALL_RUNTIME_PROFILES,
    ),
    "human.input": BusinessCapability(
        id="human.input",
        name="Ask the user",
        description="Pause the current work to ask the user a question and continue with the answer.",
        tool_names=("request_input",),
        profiles=_ALL_RUNTIME_PROFILES,
    ),
    "memory.write": BusinessCapability(
        id="memory.write",
        name="Remember",
        description="Save what the person said to memory, and record their verdict on a file.",
        tool_names=("remember", "review_file"),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.VOICE_SAFE,
        ),
    ),
    "web.safe_search": BusinessCapability(
        id="web.safe_search",
        name="Safe web search",
        description="Use read-only web search and fetch tools.",
        tool_names=("web_search", "web_fetch", "browse_web"),
        profiles=_ALL_RUNTIME_PROFILES,
    ),
    "skill.invoke": BusinessCapability(
        id="skill.invoke",
        name="Invoke visible skill",
        description="Invoke a skill that is visible and allowed in this runtime surface.",
        tool_names=("invoke_skill",),
        # Enumerated, not derived from INTERNAL_RUNTIME_PROFILES: external
        # profiles hold it (gated per Skill by allowed_surfaces) and the
        # workspace architect deliberately does not. The file editor holds it
        # by product decision 2026-10-06: it invokes any Skill the caller
        # could invoke in ordinary chat; Skill-level authorization is
        # unchanged and Skill outputs never replace the mounted file.
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
            RuntimeProfile.EXTERNAL_CUSTOMER_SAFE,
            RuntimeProfile.EXTERNAL_CHANNEL_SAFE,
            RuntimeProfile.FILE_EDITOR_PATCH,
            RuntimeProfile.VOICE_SAFE,
        ),
    ),
    "knowledge.public_search": BusinessCapability(
        id="knowledge.public_search",
        name="Public knowledge search",
        description="Search information that can be safely used for customer-facing replies.",
        tool_names=("workspace_search", "rag", "web_search", "web_fetch"),
        profiles=(
            RuntimeProfile.EXTERNAL_CUSTOMER_SAFE,
            RuntimeProfile.EXTERNAL_CHANNEL_SAFE,
        ),
    ),
    "customer_support.ticket_intake": BusinessCapability(
        id="customer_support.ticket_intake",
        name="Customer support ticket intake",
        description=(
            "Create a workspace task/ticket from a customer-facing chat while "
            "staying scoped to the current public conversation."
        ),
        tool_names=("workspace_create_task",),
        profiles=(
            RuntimeProfile.EXTERNAL_CUSTOMER_SAFE,
            RuntimeProfile.EXTERNAL_CHANNEL_SAFE,
        ),
        risk_level="write",
        required_approval=True,
    ),
    "customer_support.reply": BusinessCapability(
        id="customer_support.reply",
        name="Customer support reply",
        description="Answer customer questions and produce channel-safe replies.",
        tool_names=("workspace_search", "rag", RUNTIME_CHANNEL_ATTACHMENT_TOOL_NAME),
        profiles=(RuntimeProfile.EXTERNAL_CHANNEL_SAFE,),
        risk_level="external",
        required_approval=True,
    ),
    "workspace.operate": BusinessCapability(
        id="workspace.operate",
        name="Workspace operation",
        description="Create tasks, update workspace rules, and request strategist review.",
        tool_names=("workspace_agent", "workspace_operation", "workspace_resolve_hitl", "answer_task_blocker", "workspace_create_task", "delegate_to_agent"),
        profiles=(RuntimeProfile.WORKSPACE_OPERATOR,),
        risk_level="write",
        required_approval=True,
    ),
    "workspace.search": BusinessCapability(
        id="workspace.search",
        name="Workspace search",
        description="Search workspace state, knowledge, tasks, and generated artifacts.",
        tool_names=("workspace_search", "workspace_list_knowledge", "rag"),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
    ),
    "workspace.task": BusinessCapability(
        id="workspace.task",
        name="Workspace task management",
        description="Create or update workspace tasks and runtime requirements.",
        tool_names=("workspace_create_task", "workspace_update_task_runtime", "workspace_agent"),
        profiles=(
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="write",
        required_approval=True,
    ),
    "workspace.knowledge": BusinessCapability(
        id="workspace.knowledge",
        name="Workspace knowledge management",
        description="Manage workspace knowledge folders and document attachments.",
        tool_names=(
            "workspace_create_knowledge_folder",
            "workspace_add_knowledge_documents",
            "workspace_remove_knowledge_document",
            "workspace_update_knowledge_policy",
        ),
        profiles=(
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="write",
        required_approval=True,
    ),
    "workspace.governance": BusinessCapability(
        id="workspace.governance",
        name="Workspace governance",
        description="Update workspace rules and request strategist review.",
        tool_names=("workspace_add_rule", "workspace_request_strategist_review", "workspace_operation"),
        profiles=(
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="write",
        required_approval=True,
    ),
    "external.social": BusinessCapability(
        id="external.social",
        name="External social publishing",
        description="Publish, mutate, or delete social platform content through connected integrations.",
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="external",
        required_approval=True,
        metadata={"action_key_prefixes": ("social_post.",)},
    ),
    "external.email": BusinessCapability(
        id="external.email",
        name="External email sending",
        description="Send or delete email through connected integrations.",
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="external",
        required_approval=True,
        metadata={"action_key_prefixes": ("email.",)},
    ),
    "external.message": BusinessCapability(
        id="external.message",
        name="External message sending",
        description="Send channel replies, DMs, or customer-facing messages.",
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
            RuntimeProfile.EXTERNAL_CHANNEL_SAFE,
        ),
        risk_level="external",
        required_approval=True,
        metadata={"action_key_prefixes": ("external_message.", "channel.reply")},
    ),
    "communication.notify": BusinessCapability(
        id="communication.notify",
        name="User notification",
        description=(
            "Find team members and send Manor notifications through "
            "user-configured channels."
        ),
        tool_names=("find_team_members", "notify_user"),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
            RuntimeProfile.VOICE_SAFE,
        ),
        risk_level="external",
    ),
    "file.read": BusinessCapability(
        id="file.read",
        name="File read",
        description="Inspect files and locate matching file paths.",
        tool_names=("read_file", "list_files", "glob_files", "grep_files"),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
    ),
    "file.write": BusinessCapability(
        id="file.write",
        name="File write",
        description="Create, edit, or generate workspace files.",
        tool_names=("generate_file", "patch_file", "replace_file"),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="write",
        required_approval=True,
    ),
    # A bundle grants every tool it lists, so a tool that serves one kind of
    # work gets its own capability instead of riding on a general one.
    "media.music": BusinessCapability(
        id="media.music",
        name="Licensed music library",
        description=(
            "Search Manor's licensed free music catalog and import a track into "
            "Knowledge for an audio or video project."
        ),
        tool_names=("search_free_music", "import_free_music"),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="write",
        required_approval=True,
    ),
    "sandbox.execute": BusinessCapability(
        id="sandbox.execute",
        name="Sandbox execution",
        description="Run isolated sandbox commands and exchange sandbox files.",
        tool_names=_sandbox_execute_tool_names(),
        # Product decision 2026-10-06: every internal principal may use the
        # Sandbox, including profiles added later; external principals never.
        profiles=INTERNAL_RUNTIME_PROFILES,
        risk_level="write",
        required_approval=True,
    ),
    "automation.manage": BusinessCapability(
        id="automation.manage",
        name="Automation management",
        description=(
            "Find eligible Agents and create, list/query, run, toggle, or cancel "
            "Manor's background scheduled jobs (recurring Agent or Workflow runs). "
            "To schedule a post, message, or meeting in a connected service, use "
            "that service's own scheduling action when it has one; a scheduled job "
            "is for work Manor itself must start at a time. "
            "Conversation-bound proactive updates are Agent Initiatives."
        ),
        tool_names=(
            "query_entity_agents",
            "create_scheduled_job",
            "list_scheduled_jobs",
            "query_scheduled_jobs",
            "cancel_scheduled_job",
            "toggle_scheduled_job",
            "update_scheduled_job",
            "run_scheduled_job_now",
        ),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="admin",
        required_approval=True,
    ),
    "initiative.manage": BusinessCapability(
        id="initiative.manage",
        name="Agent Initiative management",
        description="Manage proactive rules for a private Agent or Manor Chat.",
        tool_names=AGENT_INITIATIVE_TOOL_NAMES,
        # Tool visibility uses one eager baseline for internal non-master
        # agents. Non-chat runtime surfaces still fail closed in the handler,
        # and Initiative-owned scheduled runs additionally block every
        # mutation name in their durable driver envelope.
        profiles=(RuntimeProfile.OWNER_COPILOT, RuntimeProfile.AGENT_DELEGATE),
        risk_level="admin",
        required_approval=True,
    ),
    "workflow.run": BusinessCapability(
        id="workflow.run",
        name="Workflow execution",
        description="Discover, start, inspect, cancel, resume, or retry user-facing Workspace Flows.",
        tool_names=(
            "list_workspace_flows",
            "start_workspace_flow",
            "get_workflow_run",
            "cancel_workflow_run",
            "resume_workflow_run",
            "retry_workflow_run",
            "revise_workflow_result",
        ),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="write",
        required_approval=False,
    ),
    "workflow.manage": BusinessCapability(
        id="workflow.manage",
        name="Workflow management",
        description="Create, inspect, edit, validate, deploy, test, run, and import reusable workflows.",
        tool_names=(
            "list_workflows",
            "run_workflow",
            "list_workflow_definitions",
            "get_workflow",
            "create_workflow",
            "ai_edit_workflow",
            "update_workflow",
            "validate_workflow",
            "deploy_workflow",
            "delete_workflow",
            "test_workflow",
            "test_workflow_node",
            "list_workflow_runs",
            "get_workflow_run",
            "cancel_workflow_run",
            "resume_workflow_run",
            "retry_workflow_run",
            "revise_workflow_result",
            "import_workflow",
        ),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="admin",
        required_approval=True,
    ),
    "manor.composite": BusinessCapability(
        id="manor.composite",
        name="Manor composite actions",
        description="Use the Manor composite gateway for first-party business actions.",
        tool_names=("manor",),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.TASK_WORKER_FEEDBACK,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="write",
        required_approval=True,
    ),
    "cli.execute": BusinessCapability(
        id="cli.execute",
        name="CLI execution",
        description="Run shell commands in the caller's sandbox through the bash tool.",
        tool_names=("bash",),
        profiles=(
            RuntimeProfile.OWNER_COPILOT,
            RuntimeProfile.AGENT_DELEGATE,
            RuntimeProfile.WORKSPACE_OPERATOR,
            RuntimeProfile.WORKFLOW_STEP,
            RuntimeProfile.BACKGROUND_WORKER,
        ),
        risk_level="destructive",
        required_approval=True,
    ),
    "workspace.architect": BusinessCapability(
        id="workspace.architect",
        name="Workspace architect typed tools",
        description="Use typed draft-construction tools for workspace setup and repair.",
        tool_names=(
            "ws_ask_user",
            "ws_commit_basics",
            "ws_propose_service",
            "ws_propose_goal",
            "ws_propose_agent_mapping",
            "ws_request_custom_agent",
            "ws_propose_channel",
            "ws_flag_missing_integration",
            "ws_propose_rule",
            "ws_propose_automation",
            "ws_set_evaluation",
            "ws_set_planning_policy",
            "ws_set_budget",
            "ws_search_entity_agents",
            "ws_search_blueprints",
            "ws_suggest_blueprint",
            "ws_apply_blueprint",
            "ws_get_draft",
            "ws_read_source",
            "ws_lint_draft",
            "ws_mark_ready",
        ),
        profiles=(RuntimeProfile.WORKSPACE_ARCHITECT,),
        risk_level="write",
        required_approval=True,
    ),
    "file.patch": BusinessCapability(
        id="file.patch",
        name="File patch proposal",
        description="Inspect the current file context and its native file-engine operations.",
        tool_names=(
            "read_file",
            "list_files",
            "glob_files",
            "grep_files",
            "inspect_file_engine",
        ),
        profiles=(RuntimeProfile.FILE_EDITOR_PATCH,),
        risk_level="safe",
    ),
    "file.editor_write": BusinessCapability(
        id="file.editor_write",
        name="File editor write",
        description=(
            "Apply an approval-gated native patch to the exact file mounted by the active editor."
        ),
        tool_names=("patch_file",),
        profiles=(RuntimeProfile.FILE_EDITOR_PATCH,),
        risk_level="write",
        required_approval=True,
    ),
}


_LEGACY_INTERNAL_PROFILES = {
    RuntimeProfile.OWNER_COPILOT,
    RuntimeProfile.AGENT_DELEGATE,
    RuntimeProfile.WORKSPACE_OPERATOR,
    RuntimeProfile.WORKSPACE_ARCHITECT,
    RuntimeProfile.TASK_WORKER_FEEDBACK,
    RuntimeProfile.WORKFLOW_STEP,
    RuntimeProfile.BACKGROUND_WORKER,
}


def capability_tool_name(name: str) -> str:
    """Return the capability-declared tool a legacy alias stands for."""

    clean = str(name or "").strip()
    return _TOOL_CAPABILITY_ALIAS_TARGETS.get(clean, clean)


def capabilities_for_tool_names(
    tool_names: set[str],
    *,
    profile: RuntimeProfile | None = None,
) -> list[BusinessCapability]:
    canonical_names = {
        _TOOL_CAPABILITY_ALIAS_TARGETS.get(name, name)
        for name in tool_names
    }
    matches: list[BusinessCapability] = []
    for capability in CORE_CAPABILITIES.values():
        if profile is not None and capability.profiles and profile not in capability.profiles:
            continue
        if canonical_names.intersection(capability.tool_names):
            matches.append(capability)
    return matches


def capability_for_id(capability_id: str | None) -> BusinessCapability | None:
    key = str(capability_id or "").strip()
    if not key:
        return None
    return CORE_CAPABILITIES.get(key)


def tool_names_for_capability_ids(
    capability_ids: set[str] | list[str] | tuple[str, ...],
    *,
    profile: RuntimeProfile | None = None,
) -> set[str]:
    names: set[str] = set()
    for capability_id in capability_ids:
        capability = capability_for_id(capability_id)
        if capability is None:
            continue
        if profile is not None and capability.profiles and profile not in capability.profiles:
            continue
        names.update(capability.tool_names)
    return names


def classified_tool_names_for_profile(
    profile: RuntimeProfile,
    tool_names: set[str],
) -> set[str]:
    names: set[str] = set()
    for capability in capabilities_for_tool_names(tool_names, profile=profile):
        names.update(
            name
            for name in tool_names
            if _TOOL_CAPABILITY_ALIAS_TARGETS.get(name, name)
            in capability.tool_names
        )
    return names


def allowed_tools_for_profile(profile: RuntimeProfile) -> set[str] | None:
    """Return hard allowed tools for constrained profiles.

    ``None`` means the profile is still backed by the legacy tool resolver while
    we migrate internal BusinessCapability bindings.
    """

    if profile in _LEGACY_INTERNAL_PROFILES:
        return None
    allowed: set[str] = set()
    for capability in CORE_CAPABILITIES.values():
        if profile in capability.profiles:
            allowed.update(capability.tool_names)
    return allowed


def capability_ids_for_profile_tools(
    profile: RuntimeProfile,
    tool_names: set[str],
) -> tuple[str, ...]:
    return tuple(
        capability.id
        for capability in capabilities_for_tool_names(tool_names, profile=profile)
    )


def unclassified_tool_names_for_profile(
    profile: RuntimeProfile,
    tool_names: set[str],
) -> tuple[str, ...]:
    classified = classified_tool_names_for_profile(profile, tool_names)
    return tuple(sorted(tool_names - classified))
