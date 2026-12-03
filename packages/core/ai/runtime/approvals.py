from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol

from packages.core.ai.runtime.capabilities import AGENT_INITIATIVE_TOOL_NAMES
from packages.core.ai.runtime.envelope import RuntimeEnvelope
from packages.core.ai.runtime.events import RuntimeEventType

if TYPE_CHECKING:
    from packages.core.ai.runtime.approval_classifier import RuntimeToolClassification
    from packages.core.ai.runtime.tool_effect_classification import (
        RuntimeWorkspaceFileScope,
    )


_ACTION_KEY_CAPABILITY_ALIASES: dict[str, str] = {
    **{name: "initiative.manage" for name in AGENT_INITIATIVE_TOOL_NAMES},
    "workspace_agent": "workspace.operate",
    "workspace_operation": "workspace.operate",
    "workspace_create_task": "workspace.task",
    "workspace_update_task_runtime": "workspace.task",
    "workspace_create_knowledge_folder": "workspace.knowledge",
    "workspace_add_knowledge_documents": "workspace.knowledge",
    "workspace_remove_knowledge_document": "workspace.knowledge",
    "workspace_update_knowledge_policy": "workspace.knowledge",
    "workspace_add_rule": "workspace.governance",
    "workspace_request_strategist_review": "workspace.governance",
    "workspace_search": "workspace.search",
    "workspace_list_knowledge": "workspace.search",
    "rag": "workspace.search",
    "web_search": "web.safe_search",
    "web_fetch": "web.safe_search",
    "browse_web": "web.safe_search",
    "write_file": "file.write",
    "edit_file": "file.write",
    "patch_file": "file.write",
    "replace_file": "file.write",
    "delete_file": "file.write",
    "generate_file": "file.write",
    "code_project": "file.write",
    "sandbox_create": "sandbox.execute",
    "sandbox": "sandbox.execute",
    "sandbox_exec": "sandbox.execute",
    "sandbox_status": "sandbox.execute",
    "sandbox_respond": "sandbox.execute",
    "sandbox_cancel": "sandbox.execute",
    "sandbox_read_file": "sandbox.execute",
    "sandbox_write_file": "sandbox.execute",
    "sandbox_save_result": "sandbox.execute",
    "sandbox_destroy": "sandbox.execute",
    "video_edit": "sandbox.execute",
    "query_entity_agents": "automation.manage",
    "create_scheduled_job": "automation.manage",
    "list_scheduled_jobs": "automation.manage",
    "query_scheduled_jobs": "automation.manage",
    "cancel_scheduled_job": "automation.manage",
    "toggle_scheduled_job": "automation.manage",
    "update_scheduled_job": "automation.manage",
    "run_scheduled_job_now": "automation.manage",
    "bash": "cli.execute",
    "code.run": "cli.execute",
    "code.path_check": "cli.execute",
}
_SOCIAL_PROVIDER_MARKERS = (
    "twitter",
    "x_",
    "x.",
    "facebook",
    "instagram",
    "linkedin",
    "xiaohongshu",
    "rednote",
    "tiktok",
    "youtube",
)
_SOCIAL_MUTATION_MARKERS = (
    "publish",
    "post",
    "draft",
    "schedule",
    "comment",
    "reply",
    "like",
    "follow",
    "delete",
    "update",
    "create",
    "send",
)
_EMAIL_PROVIDER_MARKERS = ("gmail", "outlook", "email", "imap", "smtp", "mail")
_EMAIL_MUTATION_MARKERS = ("send", "delete", "draft", "update", "create", "reply", "forward")
_MESSAGE_PROVIDER_MARKERS = (
    "whatsapp",
    "telegram",
    "slack",
    "discord",
    "sms",
    "twilio",
    "wechat",
    "line",
    "messenger",
)
_MESSAGE_MUTATION_MARKERS = ("send", "reply", "message", "dm", "delete")


@dataclass(frozen=True)
class RuntimeToolBlockEvent:
    type: RuntimeEventType
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeApprovalRequest:
    tool_name: str
    arguments: dict[str, Any]
    entity_id: str
    user_id: str
    workspace_id: str | None = None
    # The run's real conversation, None for a conversation-less Task worker
    # or Workflow run. Anything that means "this chat" reads this field.
    conversation_id: str | None = None
    task_id: str | None = None
    step_id: str | None = None
    envelope: RuntimeEnvelope | None = None
    declared_effect: str | None = None
    classification: "RuntimeToolClassification | None" = None
    workspace_file_scope: "RuntimeWorkspaceFileScope | None" = None
    operation_id: str | None = None
    account_id: str | None = None
    # Set only for sandbox-bound tools: the sandbox binding the call runs in
    # (see ``runtime_authorization_sandbox_binding_key``).
    sandbox_binding_key: str | None = None

    @property
    def approval_scope_id(self) -> str | None:
        """The scope this call's approvals are minted and spent under.

        A sandbox-bound tool is authorized against its sandbox binding, so a
        conversation-less run still has a scope the binding check and its
        approval origin can find. Every other tool uses the conversation.
        """

        return self.sandbox_binding_key or self.conversation_id


@dataclass(frozen=True)
class RuntimeApprovalPreview:
    """A gate decision made without side effects.

    ``clear`` means the live gate would let the call run (or refuse it)
    without stopping for a human. ``request`` carries the same file scope and
    classification the live gate would use.
    """

    clear: bool
    request: RuntimeApprovalRequest


@dataclass(frozen=True)
class RuntimeApprovalAction:
    kind: str
    action_key: str
    risk_level: str
    title: str
    resource_kind: str | None = None
    operation: str | None = None
    resource_id: str | None = None
    capability_id: str | None = None
    # Declared effect (governance.action_effects). Dynamic families whose
    # factory knows the effect (MCP) pass it; everything else is filled from
    # the declaration table, never guessed. ``None`` impact = undeclared.
    impact: str | None = None
    category: str | None = None
    gate: str | None = None
    # Further keys whose explicit rules judge this action: a relay judged by
    # the operation it guards also answers to that operation's rules.
    aliases: tuple[str, ...] = ()
    # Keys whose explicit rules may only deny/ask: a relay's own key once it
    # is judged as the operation it guards.
    restrict_only_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.capability_id:
            object.__setattr__(
                self,
                "capability_id",
                runtime_capability_id_for_action_key(
                    self.action_key,
                    resource_kind=self.resource_kind,
                ),
            )
        from packages.core.governance.action_effects import declared_action_effect

        declared = declared_action_effect(self.action_key)
        if self.impact is None and declared is not None:
            object.__setattr__(self, "impact", declared.impact)
        if self.category is None and declared is not None:
            object.__setattr__(self, "category", declared.category)
        if self.impact == "read":
            # A basic browser read keeps its declared browser category.
            browser = self.category == "browser" or (declared is not None and declared.category == "browser")
            object.__setattr__(self, "category", "browser" if browser else "read")
        if self.gate is None:
            object.__setattr__(
                self, "gate", declared.gate.value if declared is not None else "policy",
            )

    def policy_effect(self) -> dict[str, str | None]:
        """The declared effect keywords every policy evaluation of this action uses."""
        return {"impact": self.impact, "category": self.category, "gate": self.gate}


def runtime_capability_id_for_action_key(
    action_key: str | None,
    *,
    provider: str | None = None,
    resource_kind: str | None = None,
) -> str | None:
    """Map approval action keys to Runtime BusinessCapability ids."""
    key = str(action_key or "").strip()
    provider_key = str(provider or "").strip().lower()
    resource = str(resource_kind or "").strip().lower()
    if not key:
        return None
    if key in _ACTION_KEY_CAPABILITY_ALIASES:
        return _ACTION_KEY_CAPABILITY_ALIASES[key]
    if key.startswith("workspace.task."):
        return "workspace.task"
    if key.startswith("workspace.knowledge."):
        return "workspace.knowledge"
    if key.startswith(("workspace.rule.", "workspace.strategist.", "workspace.operation.")):
        return "workspace.governance"
    if key.startswith("workspace.file."):
        return "file.write"
    if key.startswith("workspace.automation.agent_initiative."):
        return "initiative.manage"
    if key.startswith("workspace.automation."):
        return "automation.manage"
    if key.startswith("agent.initiative."):
        return "initiative.manage"
    if key.startswith("workspace.workflow."):
        return "workflow.manage"
    if key.startswith("sandbox."):
        return "sandbox.execute"
    if key.startswith(("social_post.", "social.")):
        return "external.social"
    if key.startswith("email."):
        return "external.email"
    if key.startswith("external_message.") or key == "channel.reply":
        return "external.message"
    if key == "cli.exec":
        return "cli.execute"
    if provider_key in {"chrome", "browser_mcp"}:
        return "manor.composite"
    if resource in {"file", "workspace_file"}:
        return "file.write"
    if resource == "sandbox_file":
        return "sandbox.execute"
    if key.startswith("workspace.") or resource in {
        "client",
        "order",
        "skill",
        "workspace",
        "workspace_task",
        "workspace_operation",
    }:
        return "manor.composite"
    lower_key = key.lower()
    if provider_key:
        if any(marker in provider_key for marker in _SOCIAL_PROVIDER_MARKERS) and any(
            marker in lower_key for marker in _SOCIAL_MUTATION_MARKERS
        ):
            return "external.social"
        if any(marker in provider_key for marker in _EMAIL_PROVIDER_MARKERS) and any(
            marker in lower_key for marker in _EMAIL_MUTATION_MARKERS
        ):
            return "external.email"
        if any(marker in provider_key for marker in _MESSAGE_PROVIDER_MARKERS) and any(
            marker in lower_key for marker in _MESSAGE_MUTATION_MARKERS
        ):
            return "external.message"
    return None


@dataclass(frozen=True)
class RuntimeApprovalDecision:
    allowed: bool
    classification: "RuntimeToolClassification"
    blocked_result: str | None = None
    event: RuntimeToolBlockEvent | None = None
    request: RuntimeApprovalRequest | None = None

    @classmethod
    def allow(
        cls,
        classification: "RuntimeToolClassification",
        request: RuntimeApprovalRequest | None = None,
    ) -> "RuntimeApprovalDecision":
        return cls(allowed=True, classification=classification, request=request)

    @classmethod
    def block(
        cls,
        tool_name: str,
        blocked_result: str,
        classification: "RuntimeToolClassification",
        request: RuntimeApprovalRequest | None = None,
    ) -> "RuntimeApprovalDecision":
        from packages.core.ai.runtime.tool_results import RuntimeGateToolResult

        # The single host mint site for gate outcomes: the handler never ran.
        if not isinstance(blocked_result, RuntimeGateToolResult):
            blocked_result = RuntimeGateToolResult(blocked_result)
        return cls(
            allowed=False,
            classification=classification,
            blocked_result=blocked_result,
            event=runtime_event_from_tool_block_result(tool_name, blocked_result),
            request=request,
        )


class RuntimeApprovalPolicyAdapter(Protocol):
    def classify_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> "RuntimeToolClassification":
        ...

    async def guard_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> str | None:
        ...


@dataclass(frozen=True)
class LegacyWorkspaceApprovalPolicyAdapter:
    """Compatibility adapter for the runtime approval governance service."""

    def classify_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> "RuntimeToolClassification":
        from packages.core.ai.runtime.approval_classifier import classify_runtime_tool
        from packages.core.ai.runtime.chrome_routing import chrome_policy_arguments

        discovered_grants = getattr(
            request.envelope,
            "discovered_tool_grants",
            None,
        )
        discovered = (
            discovered_grants.metadata(request.tool_name)
            if discovered_grants is not None
            else None
        )

        classification_arguments = chrome_policy_arguments(
            request.tool_name,
            request.arguments,
            getattr(request.envelope, "metadata", None),
        )
        return classify_runtime_tool(
            request.tool_name,
            classification_arguments,
            entity_id=request.entity_id,
            workspace_id=request.workspace_id,
            task_id=request.task_id,
            workspace_file_scope=request.workspace_file_scope,
            declared_effect=(
                request.declared_effect
                if request.declared_effect is not None
                else (discovered.effect if discovered is not None else None)
            ),
        )

    async def guard_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> str | None:
        return await self._guard(request, preview=False)

    async def preview_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> bool:
        """True when the live gate would let this call run with no human stop."""
        from packages.core.ai.runtime.approval_service import RUNTIME_GATE_PREVIEW_UNDECIDED

        result = await self._guard(replace(request, arguments=dict(request.arguments)), preview=True)
        return result != RUNTIME_GATE_PREVIEW_UNDECIDED

    async def _guard(self, request: RuntimeApprovalRequest, *, preview: bool) -> str | None:
        from packages.core.ai.runtime.approval_service import guard_runtime_tool_action
        from packages.core.ai.runtime.media_outputs import runtime_media_output_approval_scope

        plan = request.workspace_file_scope.media_output_plan if request.workspace_file_scope else None
        with runtime_media_output_approval_scope(plan):
            return await guard_runtime_tool_action(
                name=request.tool_name,
                arguments=request.arguments,
                entity_id=request.entity_id,
                user_id=request.user_id,
                workspace_id=request.workspace_id,
                conversation_id=request.approval_scope_id,
                task_id=request.task_id,
                step_id=request.step_id,
                runtime_envelope=request.envelope,
                classification=request.classification,
                operation_id=request.operation_id, account_id=request.account_id,
                preview=preview,
            )


@dataclass(frozen=True)
class RuntimeApprovalMiddleware:
    """Runtime middleware facade for approval-related execution events."""

    name: str = "approval"
    policy_adapter: RuntimeApprovalPolicyAdapter = field(
        default_factory=LegacyWorkspaceApprovalPolicyAdapter,
    )

    def apply_sync(self, envelope: RuntimeEnvelope) -> RuntimeEnvelope:
        return envelope

    async def guard_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> RuntimeApprovalDecision:
        """Run approval policy and return a structured runtime decision."""
        guarded_request = await self._classified_request(request)
        classification = guarded_request.classification
        blocked = await self.policy_adapter.guard_request(guarded_request)
        if blocked:
            return RuntimeApprovalDecision.block(
                request.tool_name,
                blocked,
                classification,
                guarded_request,
            )
        return RuntimeApprovalDecision.allow(classification, guarded_request)

    async def preview_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> RuntimeApprovalPreview:
        """The gate's answer for this call, decided without writing anything.

        Same file scope, classification and policy decision as
        ``guard_request``. An adapter that cannot preview is never clear.
        """
        guarded_request = await self._classified_request(request)
        preview = getattr(self.policy_adapter, "preview_request", None)
        clear = bool(await preview(guarded_request)) if callable(preview) else False
        return RuntimeApprovalPreview(clear=clear, request=guarded_request)

    async def _classified_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> RuntimeApprovalRequest:
        from packages.core.ai.runtime.tool_effect_classification import (
            RuntimeToolClassification,
        )

        resolved_request = request
        if isinstance(self.policy_adapter, LegacyWorkspaceApprovalPolicyAdapter):
            from packages.core.ai.runtime.approval_classifier import (
                resolve_runtime_workspace_file_scope,
            )

            resolved_request = replace(
                request,
                workspace_file_scope=await resolve_runtime_workspace_file_scope(
                    tool_name=request.tool_name,
                    arguments=request.arguments,
                    entity_id=request.entity_id,
                    workspace_id=request.workspace_id,
                    task_id=request.task_id,
                ),
            )
        classification = self.policy_adapter.classify_request(resolved_request)
        if not isinstance(classification, RuntimeToolClassification):
            raise TypeError(
                "Runtime approval adapters must return RuntimeToolClassification"
            )
        return replace(resolved_request, classification=classification)

    def classify_request(
        self,
        request: RuntimeApprovalRequest,
    ) -> "RuntimeToolClassification":
        return self.policy_adapter.classify_request(request)

    async def guard_tool_action(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        entity_id: str,
        user_id: str,
        workspace_id: str | None,
        conversation_id: str | None,
        task_id: str | None = None,
        step_id: str | None = None,
        runtime_envelope: RuntimeEnvelope | None = None,
    ) -> str | None:
        """Run the Manor runtime approval gate for a concrete tool call.

        This delegates to the existing workspace governance implementation
        while making ApprovalMiddleware the stable runtime boundary.
        """
        decision = await self.guard_request(RuntimeApprovalRequest(
            tool_name=tool_name,
            arguments=arguments,
            entity_id=entity_id,
            user_id=user_id,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            task_id=task_id,
            step_id=step_id,
            envelope=runtime_envelope,
        ))
        return decision.blocked_result

    def tool_block_event(
        self,
        tool_name: str,
        result: str | dict[str, Any],
    ) -> RuntimeToolBlockEvent | None:
        return runtime_event_from_tool_block_result(tool_name, result)


def _payload_from_tool_result(result: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    if isinstance(result, str) and result.strip():
        try:
            parsed = json.loads(result)
        except Exception:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def runtime_event_from_tool_block_result(
    tool_name: str,
    result: str | dict[str, Any],
) -> RuntimeToolBlockEvent | None:
    """Translate a blocking tool payload into a standard runtime event."""
    payload = _payload_from_tool_result(result)
    error = str(payload.get("error") or "").strip()
    from packages.core.ai.runtime.provider_approvals import (
        normalize_provider_approval,
        provider_approval_runtime_event_data,
    )

    # Runtime events only need the provider approval's public projection. The
    # durable continuation path receives the original typed arguments through
    # ProviderApprovalCollector; this result-only path does not. Use an empty
    # argument object here so legacy provider receipts still emit a truthful
    # approval_required event without weakening persisted replay validation.
    provider_approval = normalize_provider_approval(tool_name, {}, payload)
    if provider_approval is not None:
        return RuntimeToolBlockEvent(
            type="approval_required",
            data=provider_approval_runtime_event_data(provider_approval),
        )
    if error == "approval_required":
        hitl = payload.get("hitl") if isinstance(payload.get("hitl"), dict) else {}
        operation = payload.get("operation") if isinstance(payload.get("operation"), dict) else {}
        data = {
            "tool_name": tool_name,
            "approval_token": payload.get("approval_token") or hitl.get("id"),
            "action_key": payload.get("action_key") or hitl.get("action") or operation.get("action_key"),
            "matched_rule": payload.get("matched_rule") or operation.get("matched_rule"),
        }
        capability_id = (
            payload.get("capability_id")
            or hitl.get("capability_id")
            or operation.get("capability_id")
        )
        if capability_id:
            data["capability_id"] = capability_id
        return RuntimeToolBlockEvent(
            type="approval_required",
            data=data,
        )
    if error:
        return RuntimeToolBlockEvent(
            type="tool_denied",
            data={
                "tool_name": tool_name,
                "code": error,
                "reason": payload.get("message") or payload.get("reason"),
            },
        )
    return None
