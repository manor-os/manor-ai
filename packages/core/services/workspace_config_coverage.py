"""What a person can configure on a Workspace, and how conversation reaches it.

One row per detail a person would name ("when an automation runs", "which
Agent does this service"). A row says which write routes hold the detail and,
per surface, which tool sets, changes or removes it:

* ``architect`` – while a Workspace is being created (``ws_*`` draft tools);
* ``add`` / ``change`` / ``remove`` – in chat on a Workspace that exists;
* ``mcp`` – from an outside coding agent through the hosted MCP endpoint.

A cell is a tuple of references, or one of ``MISSING`` (no path today),
``NA`` (the verb does not apply) or ``handover(...)`` (a person must do it
themselves: a credential, a payment). A reference names something a model can
call::

    ws_propose_rule          an Architect draft tool
    op:rule.update           a Workspace operation patch op
    tool:update_workflow     a native agent tool
    manor:update_workspace   a ``manor`` gateway action
    wsop:design_app          a ``workspace_operation`` tool action
    mcp:upsert_workflow      a hosted MCP tool

``tests/test_workspace_config_coverage.py`` holds this table to the code: every
Workspace-building write route is either a row's route or listed in
``NOT_CONFIGURATION`` with its reason, and every reference resolves to a
registered tool. Routes are written without the ``/api/v1`` prefix.

Scope: the routers in ``SCOPED_ROUTERS``. Entity-level Knowledge documents,
account integrations and personal memory files are named by rows here but
their own routers are outside the route check.
"""
from __future__ import annotations

from dataclasses import dataclass

Cell = tuple[str, ...]

MISSING: Cell = ("missing",)
NA: Cell = ("n/a",)


def handover(what: str) -> Cell:
    """A person does this themselves; chat points them to it."""
    return (f"handover:{what}",)


def is_missing(cell: Cell) -> bool:
    return cell == MISSING


def references(cell: Cell) -> tuple[str, ...]:
    """The callable references in a cell (none for MISSING, NA or a handover)."""
    if cell in (MISSING, NA) or (len(cell) == 1 and cell[0].startswith("handover:")):
        return ()
    return cell


@dataclass(frozen=True)
class Detail:
    key: str
    area: str
    title: str
    routes: tuple[str, ...]
    architect: Cell
    add: Cell
    change: Cell
    remove: Cell
    mcp: Cell
    note: str = ""

    def cells(self) -> dict[str, Cell]:
        return {"architect": self.architect, "add": self.add, "change": self.change,
                "remove": self.remove, "mcp": self.mcp}


SCOPED_ROUTERS = frozenset({
    "workspaces", "workflows", "skills", "scheduler", "goals", "workspace_stats", "agents",
    "agent_initiatives", "governance", "approval_settings", "workspace_collaboration",
    "blueprints", "client_delivery",
})

DETAILS: tuple[Detail, ...] = (
    # ── The Workspace itself ────────────────────────────────────────────
    Detail(
        "workspace.identity", "Workspace", "name, kind, description and what it is for",
        routes=("PUT /workspaces/{workspace_id}",),
        architect=("ws_commit_basics",), add=NA, change=("manor:update_workspace",), remove=NA,
        mcp=MISSING,
    ),
    Detail(
        "workspace.language", "Workspace", "the language its pages are written in and its work is produced in",
        routes=(),
        architect=("ws_commit_basics",), add=NA, change=MISSING, remove=NA, mcp=MISSING,
        note="Chosen once while it is built (asked when the brief's language differs from the account's); "
             "no way yet to change it afterwards.",
    ),
    Detail(
        "workspace.settings", "Workspace", "notification, retry, learning and access settings",
        routes=("PUT /workspaces/{workspace_id}",),
        architect=MISSING, add=NA, change=MISSING, remove=NA, mcp=MISSING,
    ),
    Detail(
        "workspace.pause", "Workspace", "pause or resume the Workspace's own work",
        routes=("POST /workspaces/{workspace_id}/pause", "POST /workspaces/{workspace_id}/resume",
                "POST /workspaces/{workspace_id}/resume/v2"),
        architect=NA, add=NA, change=MISSING, remove=NA, mcp=MISSING,
        note="manor:update_workspace accepts `status` and skips the pause logic that stops autonomy jobs.",
    ),
    Detail(
        "workspace.delete", "Workspace", "delete, restore or permanently remove the Workspace",
        routes=("DELETE /workspaces/{workspace_id}", "POST /workspaces/{workspace_id}/restore",
                "DELETE /workspaces/trash/{workspace_id}", "POST /workspaces/trash/purge"),
        architect=NA, add=NA, change=NA, remove=MISSING, mcp=MISSING,
    ),
    Detail(
        "operating_model", "Workspace", "the written operating model as a whole",
        routes=("PUT /workspaces/{workspace_id}/operating-model",),
        architect=NA, add=NA,
        change=("op:operating_model.update", "op:operating_model.replace", "manor:update_operating_model"),
        remove=NA,
        mcp=("mcp:stage_workspace_operating_model_update", "mcp:stage_workspace_operating_model_replace"),
        note="Descriptive: `automations` and `processes` written here do not change scheduled jobs or "
             "Workflows. manor:update_operating_model replaces the whole model.",
    ),
    # ── Services and the Agents that do them ────────────────────────────
    Detail(
        "service", "Services", "a service the Workspace offers",
        routes=("POST /workspaces/{workspace_id}/services", "DELETE /workspaces/{workspace_id}/services/{service_key}"),
        architect=("ws_propose_service", "ws_remove"),
        add=("op:service_role.upsert", "manor:add_workspace_service"),
        change=("op:service_role.upsert",),
        remove=("op:service_role.remove", "manor:remove_workspace_service"),
        mcp=("mcp:stage_workspace_service_role_upsert", "mcp:stage_workspace_service_role_remove"),
    ),
    Detail(
        "service.agent", "Services", "which Agent does a service, with its instructions for this Workspace",
        routes=("POST /workspaces/{workspace_id}/agents", "DELETE /workspaces/{workspace_id}/agents/{service_key}",
                "POST /agents/subscriptions", "DELETE /agents/subscriptions/{subscription_id}"),
        architect=("ws_propose_agent_mapping", "ws_request_custom_agent"),
        add=("op:agent_binding.upsert", "manor:map_agent_to_service"),
        change=("op:agent_binding.upsert", "op:agent_mappings.replace"),
        remove=("op:agent_binding.remove", "manor:unmap_agent_from_service"),
        mcp=("mcp:stage_workspace_agent_binding_upsert", "mcp:stage_workspace_agent_binding_remove",
             "mcp:stage_workspace_agent_mappings_replace"),
    ),
    Detail(
        "agent", "Agents", "an Agent of its own",
        routes=("POST /agents", "DELETE /agents/{agent_id}"),
        architect=("ws_request_custom_agent",),
        add=("tool:provision_agent", "op:agent_binding.upsert"), change=NA, remove=MISSING,
        mcp=("mcp:stage_workspace_agent_binding_upsert",),
    ),
    Detail(
        "agent.instructions", "Agents", "an Agent's persona and standing instructions",
        routes=("PUT /agents/{agent_id}", "POST /agents/{agent_id}/ai-update"),
        architect=("ws_request_custom_agent",), add=NA, change=("tool:write_agent_file",), remove=NA,
        mcp=MISSING,
    ),
    Detail(
        "agent.model", "Agents", "which model an Agent uses",
        routes=("PUT /agents/{agent_id}",),
        architect=MISSING, add=NA, change=MISSING, remove=NA, mcp=MISSING,
    ),
    Detail(
        "agent.tools", "Agents", "the tools and connected apps an Agent may use",
        routes=("POST /agents/{agent_id}/tools", "DELETE /agents/{agent_id}/tools"),
        architect=("ws_request_custom_agent",),
        add=("op:capability_binding.upsert",), change=("op:capability_binding.upsert",),
        remove=("op:capability_binding.remove",),
        mcp=("mcp:stage_workspace_capability_binding_upsert", "mcp:stage_workspace_capability_binding_remove"),
    ),
    Detail(
        "agent.skills", "Agents", "the Skills an Agent has",
        routes=("POST /skills/agents/{agent_id}/bindings/{skill_id}",
                "DELETE /skills/agents/{agent_id}/bindings/{skill_id}"),
        architect=("ws_request_custom_agent",),
        add=("op:skill_binding.upsert",), change=("op:skill_binding.upsert",), remove=MISSING,
        mcp=("mcp:stage_workspace_skill_binding_upsert",),
    ),
    Detail(
        "agent.worker", "Agents", "which connected machine runs an Agent",
        routes=("POST /agents/subscriptions/{subscription_id}/workers",
                "DELETE /agents/subscriptions/{subscription_id}/workers/{worker_id}"),
        architect=MISSING, add=MISSING, change=NA, remove=MISSING, mcp=MISSING,
    ),
    Detail(
        "agent.initiative", "Agents", "something an Agent watches or does on its own",
        routes=("POST /agent-subscriptions/{subscription_id}/initiatives",
                "PATCH /agent-initiatives/{initiative_id}", "DELETE /agent-initiatives/{initiative_id}",
                "POST /agent-initiatives/{initiative_id}/pause", "POST /agent-initiatives/{initiative_id}/resume",
                "POST /agent-initiatives/{initiative_id}/mute", "POST /agent-initiatives/{initiative_id}/unmute"),
        architect=MISSING,
        add=("tool:create_agent_initiative",),
        change=("tool:update_agent_initiative", "tool:pause_agent_initiative", "tool:resume_agent_initiative",
                "tool:mute_agent_initiative", "tool:unmute_agent_initiative"),
        remove=("tool:delete_agent_initiative",),
        mcp=MISSING,
        note="Owner chat and Agent delegates only; Workspace chat does not have these tools.",
    ),
    # ── Skills ──────────────────────────────────────────────────────────
    Detail(
        "skill", "Skills", "a Skill's content",
        routes=("POST /skills", "PUT /skills/{skill_id}", "POST /skills/{skill_id}/ai-update",
                "DELETE /skills/{skill_id}", "POST /skills/batch-import", "POST /skills/install-github"),
        architect=("ws_request_custom_agent",),
        add=("manor:create_skill",), change=("manor:update_skill",), remove=("manor:delete_skill",),
        mcp=("mcp:upsert_skill",),
    ),
    Detail(
        "skill.credentials", "Skills", "the secret a Skill signs in with",
        routes=("PUT /skills/{skill_id}/credentials",),
        architect=NA, add=handover("enter the secret on the Skill page"),
        change=handover("enter the secret on the Skill page"), remove=handover("clear it on the Skill page"),
        mcp=NA,
    ),
    # ── Workflows ───────────────────────────────────────────────────────
    Detail(
        "workflow", "Workflows", "a Workflow",
        routes=("POST /workflows", "PUT /workflows/{workflow_id}", "DELETE /workflows/{workflow_id}",
                "POST /workflows/import", "POST /workflows/templates/{template_id}/install"),
        architect=("ws_propose_workflow", "ws_design_workflows", "ws_propose_record_collection",
                   "ws_propose_source_watch"),
        add=("tool:create_workflow",), change=("tool:update_workflow", "tool:ai_edit_workflow"),
        remove=("tool:delete_workflow",),
        mcp=("mcp:upsert_workflow",),
        note="The record-collection and source-watch patterns exist only in the Architect.",
    ),
    Detail(
        "workflow.step", "Workflows", "one step of a Workflow: its instructions, an approval, a branch, a run input",
        routes=("PUT /workflows/{workflow_id}", "POST /workflows/ai-edit"),
        architect=("ws_propose_workflow", "ws_design_workflows"),
        add=("tool:ai_edit_workflow",), change=("tool:ai_edit_workflow",), remove=("tool:ai_edit_workflow",),
        mcp=("mcp:upsert_workflow",),
        note="No step-level edit: ai_edit_workflow rewrites the whole graph and update_workflow takes every step.",
    ),
    Detail(
        "workflow.binding", "Workflows", "how a Workflow starts: its trigger, schedule and saved inputs",
        routes=("POST /workflows/bindings", "PUT /workflows/bindings/{binding_id}",
                "DELETE /workflows/bindings/{binding_id}"),
        architect=("ws_propose_automation",),
        add=("tool:deploy_workflow",), change=MISSING, remove=MISSING, mcp=MISSING,
        note="deploy_workflow on an active binding of the same trigger answers created:false and drops the new "
             "trigger config and inputs.",
    ),
    # ── Automations ─────────────────────────────────────────────────────
    Detail(
        "automation", "Automations", "a scheduled automation: when it runs and what it does",
        routes=("POST /jobs", "PUT /jobs/{job_id}", "DELETE /jobs/{job_id}"),
        architect=("ws_propose_automation",),
        add=("tool:create_scheduled_job",), change=MISSING, remove=("tool:cancel_scheduled_job",),
        mcp=("mcp:upsert_scheduled_job",),
        note="Chat can create, cancel and switch on or off, but not change the schedule or the instructions. "
             "`automations` in the operating model is descriptive.",
    ),
    Detail(
        "automation.enabled", "Automations", "whether an automation is switched on",
        routes=("POST /jobs/{job_id}/toggle",),
        architect=("ws_propose_automation",), add=NA, change=("tool:toggle_scheduled_job",), remove=NA,
        mcp=("mcp:toggle_scheduled_job",),
    ),
    # ── Goals and Stats ─────────────────────────────────────────────────
    Detail(
        "goal", "Goals", "a Goal, its target and how it is measured",
        routes=("POST /goals", "PUT /goals/{goal_id}", "DELETE /goals/{goal_id}",
                "PUT /workspaces/{workspace_id}/goals"),
        architect=("ws_propose_goal", "ws_confirm_creation_preferences"),
        add=("op:goal.upsert", "tool:create_goal"),
        change=("op:goal.upsert", "op:goal.measurement_sources.update", "manor:update_workspace_goals"),
        remove=("op:goals.replace",),
        mcp=("mcp:stage_workspace_goal_upsert", "mcp:stage_workspace_goals_replace",
             "mcp:stage_workspace_goal_measurement_sources_update"),
        note="goals.replace pauses the Goals it drops; it does not delete them.",
    ),
    Detail(
        "stat", "Stats", "a number the Workspace tracks",
        routes=("POST /workspaces/{workspace_id}/stats", "PATCH /workspaces/{workspace_id}/stats/{stat_id}",
                "DELETE /workspaces/{workspace_id}/stats/{stat_id}",
                "POST /workspaces/{workspace_id}/stats/assessed-metrics"),
        architect=("ws_propose_stat",),
        add=("tool:configure_workspace_stat", "manor:add_assessed_metrics"), change=MISSING,
        remove=("tool:delete_workspace_stats",),
        mcp=("mcp:upsert_stat", "mcp:add_assessed_metrics"),
        note="configure_workspace_stat creates or reuses; it cannot edit a Stat that exists.",
    ),
    # ── Rules, approvals, money, autonomy ───────────────────────────────
    Detail(
        "rule", "Rules", "a rule the Workspace follows",
        routes=("PUT /workspaces/{workspace_id}/rules",),
        architect=("ws_propose_rule",),
        add=("op:rule.add", "tool:workspace_add_rule"), change=("op:rule.update", "manor:update_workspace_rules"),
        remove=("op:rule.remove",),
        mcp=("mcp:stage_workspace_rule_add", "mcp:stage_workspace_rule_update", "mcp:stage_workspace_rule_remove",
             "mcp:stage_workspace_rules_replace"),
        note="A rule added without a type and patterns guides Agents but is not enforced.",
    ),
    Detail(
        "approval.policy", "Approvals", "when the Workspace asks before acting: the mode and its ask, allow and deny rules",
        routes=("PUT /workspaces/{workspace_id}/governance", "PUT /workspaces/{workspace_id}/governance/approval-matrix",
                "PUT /approval-settings/workspaces/{workspace_id}"),
        architect=MISSING, add=MISSING, change=MISSING, remove=MISSING, mcp=MISSING,
        note="governance_policy.update refuses everything but the risk ceiling and per-kind budgets.",
    ),
    Detail(
        "approval.risk_ceiling", "Approvals", "the highest risk the Workspace may take on and its per-kind budgets",
        routes=("PUT /workspaces/{workspace_id}/governance",),
        architect=MISSING, add=NA, change=("op:governance_policy.update",), remove=NA,
        mcp=("mcp:stage_workspace_governance_policy_update",),
    ),
    Detail(
        "approval.always_allow", "Approvals", "an 'Always allow' a person chose",
        routes=("DELETE /workspaces/{workspace_id}/governance/standing-grants/{kind}/{value}",),
        architect=NA, add=NA, change=NA, remove=("manor:stop_always_allow",), mcp=MISSING,
        note="Granted from an approval card, never by a tool.",
    ),
    Detail(
        "budget", "Budget", "how much the Workspace may spend",
        routes=("PUT /workspaces/{workspace_id}/budget",),
        architect=("ws_set_budget",), add=NA, change=("op:budget_policy.update",), remove=NA,
        mcp=("mcp:stage_workspace_budget_policy_update",),
    ),
    Detail(
        "autonomy", "Autonomy", "how much the Workspace does on its own and how often it reviews itself",
        routes=("POST /workspaces/{workspace_id}/heartbeat/enable", "POST /workspaces/{workspace_id}/heartbeat/disable"),
        architect=("ws_set_autonomy",), add=NA,
        change=("op:heartbeat_policy.update", "op:strategist.update"), remove=NA,
        mcp=("mcp:stage_workspace_heartbeat_policy_update", "mcp:stage_workspace_strategist_update"),
    ),
    Detail(
        "evaluation", "Autonomy", "how the Workspace judges its own results",
        routes=(),
        architect=("ws_set_evaluation",), add=NA, change=("op:evaluation.update",), remove=NA,
        mcp=("mcp:stage_workspace_evaluation_update",),
    ),
    # ── Knowledge and memory ────────────────────────────────────────────
    Detail(
        "knowledge.collection", "Knowledge", "a Knowledge collection and the documents in it",
        routes=("POST /workspaces/{workspace_id}/documents/groups",
                "PUT /workspaces/{workspace_id}/documents/groups/{group_id}",
                "DELETE /workspaces/{workspace_id}/documents/groups/{group_id}",
                "POST /workspaces/{workspace_id}/documents/groups/{group_id}/members",
                "DELETE /workspaces/{workspace_id}/documents/groups/{group_id}/members/{document_id}",
                "POST /workspaces/{workspace_id}/documents/folders/{folder_id}"),
        architect=("ws_attach_knowledge",),
        add=("tool:workspace_create_knowledge_folder", "tool:workspace_add_knowledge_documents"),
        change=("tool:workspace_add_knowledge_documents", "tool:workspace_remove_knowledge_document"),
        remove=MISSING,
        mcp=("mcp:add_knowledge_document", "mcp:configure_knowledge_starter"),
    ),
    Detail(
        "knowledge.policy", "Knowledge", "how Agents look things up in Knowledge",
        routes=(),
        architect=MISSING, add=NA,
        change=("op:knowledge_policy.update", "tool:workspace_update_knowledge_policy"), remove=NA,
        mcp=("mcp:stage_workspace_knowledge_policy_update",),
    ),
    Detail(
        "memory", "Knowledge", "what the Workspace remembers",
        routes=(),
        architect=MISSING, add=("tool:remember",), change=("tool:remember",), remove=("tool:remember",),
        mcp=MISSING,
    ),
    # ── Channels and connected apps ─────────────────────────────────────
    Detail(
        "channel", "Channels", "a channel people reach the Workspace through",
        routes=("POST /workspaces/{workspace_id}/channels",
                "PATCH /workspaces/{workspace_id}/channels/{channel_binding_id}",
                "DELETE /workspaces/{workspace_id}/channels/{channel_binding_id}"),
        architect=("ws_propose_channel", "ws_remove"),
        add=("op:channel.upsert",), change=("op:channel.upsert", "manor:bind_channel", "manor:unbind_channel"),
        remove=MISSING,
        mcp=("mcp:stage_workspace_channel_upsert",),
        note="unbind_channel stops an Agent answering a channel; nothing detaches the channel itself.",
    ),
    Detail(
        "integration.use", "Connected apps", "which connected apps this Workspace may use, and how far",
        routes=("POST /workspaces/{workspace_id}/resolve-integrations",),
        architect=("ws_flag_missing_integration",),
        add=("op:integration.enable",), change=("op:integration_scope.update",), remove=("op:integration.remove",),
        mcp=("mcp:stage_workspace_integration_enable", "mcp:stage_workspace_integration_scope_update",
             "mcp:stage_workspace_integration_remove"),
        note="integration.enable restores the requirement; it does not connect an account.",
    ),
    Detail(
        "integration.account", "Connected apps", "connecting an account",
        routes=(),
        architect=handover("connect the account when the Workspace asks"),
        add=handover("connect the account in Integrations"),
        change=handover("reconnect the account in Integrations"),
        remove=handover("disconnect the account in Integrations"),
        mcp=NA,
    ),
    # ── People ──────────────────────────────────────────────────────────
    Detail(
        "member", "People", "who on the team works in this Workspace",
        routes=("POST /workspaces/{workspace_id}/staff", "DELETE /workspaces/{workspace_id}/staff/{staff_id}"),
        architect=("ws_assign_staff",), add=MISSING, change=NA, remove=MISSING, mcp=MISSING,
    ),
    Detail(
        "collaborator", "People", "an outside collaborator's access",
        routes=("POST /workspaces/{workspace_id}/collaboration",
                "POST /workspaces/{workspace_id}/collaboration/{grant_id}/{action}",
                "PUT /workspaces/{workspace_id}/collaboration-group"),
        architect=NA, add=MISSING, change=MISSING, remove=MISSING, mcp=MISSING,
    ),
    # ── The App page ────────────────────────────────────────────────────
    Detail(
        "app.page", "App", "the App page: its text, layout, entries, forms and look",
        routes=("POST /workspaces/{workspace_id}/app-view/design",),
        architect=("ws_design_app_view", "ws_accept_app_view"), add=NA,
        change=("op:app_view.update", "wsop:design_app"), remove=NA,
        mcp=("mcp:design_workspace_app_view", "mcp:stage_workspace_app_view_update"),
    ),
    Detail(
        "app.action", "App", "what the App's main button and entries start",
        routes=(),
        architect=("ws_design_app_view",),
        add=("op:workflow_binding.attach",), change=("op:workflow_binding.attach",), remove=MISSING,
        mcp=("mcp:stage_workspace_workflow_binding_attach",),
    ),
    # ── Ledgers ─────────────────────────────────────────────────────────
    Detail(
        "ledger.configuration", "Ledgers", "which ledgers the Workspace keeps and how",
        routes=("PUT /workspaces/{workspace_id}/ledgers/configuration",),
        architect=MISSING, add=NA, change=MISSING, remove=NA, mcp=MISSING,
    ),
    # ── Releasing and delivering the Workspace ──────────────────────────
    Detail(
        "release", "Release", "the Workspace as a package: export, release, upgrade, revert, promote",
        routes=("POST /workspaces/{workspace_id}/export-blueprint", "POST /workspaces/{workspace_id}/export-blueprint-package",
                "POST /workspaces/{workspace_id}/export-blueprint-payload", "POST /workspaces/{workspace_id}/promote",
                "PUT /workspaces/{workspace_id}/blueprint-export/knowledge-documents/{document_id}/initial-template",
                "POST /workspaces/{workspace_id}/blueprint/releases", "POST /workspaces/{workspace_id}/blueprint/revert",
                "POST /workspaces/{workspace_id}/blueprint/upgrade", "POST /workspaces/{workspace_id}/blueprint/upgrade/preview",
                "POST /workspaces/{workspace_id}/blueprint/upgrade/v2", "POST /workspaces/{workspace_id}/blueprint/upgrade/v3",
                "POST /workspaces/{workspace_id}/blueprint/upgrade/v3/preview",
                "POST /workspaces/{workspace_id}/blueprint/upgrade/v3/recommended"),
        architect=("ws_apply_blueprint",), add=NA, change=MISSING, remove=NA,
        mcp=("mcp:export_blueprint", "mcp:publish_workspace_release", "mcp:preview_workspace_upgrade",
             "mcp:apply_workspace_upgrade", "mcp:revert_workspace_upgrade", "mcp:promote_workspace"),
    ),
    Detail(
        "client_delivery", "Release", "delivering the Workspace to a client and updating it",
        routes=("POST /clients/{client_id}/deliveries", "POST /clients/{client_id}/deliveries/{delivery_id}/{action}",
                "POST /clients/{client_id}/deliveries/{delivery_id}/publish-update",
                "POST /clients/{client_id}/deliveries/{delivery_id}/publish-update-file",
                "POST /workspaces/{workspace_id}/delivery-phase",
                "PUT /clients/{client_id}/deliveries/{delivery_id}/auto-sync",
                "PUT /workspaces/{workspace_id}/delivery-auto-sync"),
        architect=NA,
        add=("manor:prepare_client_delivery",), change=("manor:rotate_client_delivery",),
        remove=("manor:revoke_client_delivery",),
        mcp=("mcp:deliver_to_client", "mcp:publish_delivery_update", "mcp:set_delivery_auto_sync"),
        note=("Chat can invite, resend and revoke; publishing an update to a delivered Workspace, and "
              "whether it follows its source automatically, are MCP only."),
    ),
)

# Write routes in SCOPED_ROUTERS that do not hold a configurable detail.
_RUNS_WORK = "runs, retries or stops work"
_DRAFTS_ONLY = "drafts or previews something and saves nothing"
_CHANGE_REVIEW = "stages or applies a change that the rows above name"
_CREATES = "creates a Workspace; its details are the rows above"
_WORK_DATA = "records work data, not configuration"
_OTHER_SCOPE = "an account, personal or room setting, not a Workspace's"
_CATALOGUE = "manages a published Blueprint listing, not a Workspace"
_OWN_ANSWER = "a person's own answer or decision"
_RETIRED = "retired route"

NOT_CONFIGURATION: dict[str, str] = {
    # workspaces
    "POST /workspaces": _CREATES,
    "POST /workspaces/sandbox": _CREATES,
    "POST /workspaces/{workspace_id}/operation/drafts": _CHANGE_REVIEW,
    "PATCH /workspaces/{workspace_id}/operation/drafts/{draft_id}": _CHANGE_REVIEW,
    "POST /workspaces/{workspace_id}/operation/drafts/{draft_id}/apply": _CHANGE_REVIEW,
    "POST /workspaces/{workspace_id}/operation/drafts/{draft_id}/discard": _CHANGE_REVIEW,
    "POST /workspaces/{workspace_id}/operation/drafts/{draft_id}/validate": _CHANGE_REVIEW,
    "POST /workspaces/{workspace_id}/operation/repair": _RUNS_WORK,
    "POST /workspaces/{workspace_id}/learning-candidates/{candidate_id}/apply": _OWN_ANSWER,
    "POST /workspaces/{workspace_id}/learning-candidates/{candidate_id}/resolve": _OWN_ANSWER,
    "POST /workspaces/{workspace_id}/setup-input": _OWN_ANSWER,
    "POST /workspaces/{workspace_id}/webchat/review": _OWN_ANSWER,
    "POST /workspaces/{workspace_id}/setup/turn": _RETIRED,
    "POST /workspaces/{workspace_id}/setup/finalize": _RETIRED,
    "POST /workspaces/{workspace_id}/app-view/components/{component_key}/contexts/{project_id}/dismiss": _RUNS_WORK,
    # workflows
    "POST /workflows/bindings/{binding_id}/run": _RUNS_WORK,
    "POST /workflows/run-node": _RUNS_WORK,
    "POST /workflows/runs/{run_id}/approvals/{request_id}/resolve": _OWN_ANSWER,
    "POST /workflows/runs/{run_id}/cancel": _RUNS_WORK,
    "POST /workflows/runs/{run_id}/pause": _RUNS_WORK,
    "POST /workflows/runs/{run_id}/resume": _RUNS_WORK,
    "POST /workflows/runs/{run_id}/retry": _RUNS_WORK,
    "POST /workflows/runs/{run_id}/revise": _RUNS_WORK,
    "POST /workflows/runs/{run_id}/step": _RUNS_WORK,
    "POST /workflows/trigger": _RUNS_WORK,
    "POST /workflows/webhook/{token}": _RUNS_WORK,
    "POST /workflows/{workflow_id}/run": _RUNS_WORK,
    "POST /workflows/{workflow_id}/run-stream": _RUNS_WORK,
    "POST /workflow-projects/{project_id}/reschedule": _WORK_DATA,
    # skills
    "POST /skills/draft-questions": _DRAFTS_ONLY,
    "POST /skills/generate": _DRAFTS_ONLY,
    "POST /skills/generate-stream": _DRAFTS_ONLY,
    "POST /skills/{skill_id}/invoke": _RUNS_WORK,
    # scheduler
    "POST /jobs/{job_id}/run_now": _RUNS_WORK,
    "POST /executions": _RUNS_WORK,
    "PUT /executions/{execution_id}": _RUNS_WORK,
    # goals
    "POST /goals/{goal_id}/cancel": _RUNS_WORK,
    "POST /goals/{goal_id}/steps": _RUNS_WORK,
    "POST /goals/{goal_id}/measurements": _WORK_DATA,
    # stats
    "POST /workspaces/{workspace_id}/stats/{stat_id}/collect": _RUNS_WORK,
    "POST /workspaces/{workspace_id}/stats/{stat_id}/observations": _WORK_DATA,
    "PUT /workspaces/{workspace_id}/stats/quick-view": "a person's own page layout",
    # agents
    "POST /agents/draft-questions": _DRAFTS_ONLY,
    "POST /agents/generate": _DRAFTS_ONLY,
    "POST /agents/generate-draft-stream": _DRAFTS_ONLY,
    "POST /agents/generate-stream": _DRAFTS_ONLY,
    "POST /agents/preview": _DRAFTS_ONLY,
    "POST /agent-initiatives/{initiative_id}/run": _RUNS_WORK,
    # approval settings
    "POST /approval-settings/accounts/{entity_id}/preview": _DRAFTS_ONLY,
    "POST /approval-settings/personal/preview": _DRAFTS_ONLY,
    "POST /approval-settings/rooms/{room_id}/preview": _DRAFTS_ONLY,
    "POST /approval-settings/workspaces/{workspace_id}/preview": _DRAFTS_ONLY,
    "PUT /approval-settings/accounts/{entity_id}": _OTHER_SCOPE,
    "PUT /approval-settings/personal": _OTHER_SCOPE,
    "PUT /approval-settings/rooms/{room_id}": _OTHER_SCOPE,
    # collaboration
    "POST /workspace-collaborations/{grant_id}/accept": _OWN_ANSWER,
    "POST /workspace-collaborations/{grant_id}/session": "opens a session",
    "POST /workspaces/{workspace_id}/client-trials/{delivery_id}/session": "opens a session",
    "POST /clients/{client_id}/deliveries/{delivery_id}/maintenance/request": _OWN_ANSWER,
    # blueprints
    "POST /blueprints/install-package": _CREATES,
    "POST /blueprints/install-payload": _CREATES,
    "POST /blueprints/install-payload-preflight": _DRAFTS_ONLY,
    "POST /blueprints/{blueprint_id}/install": _CREATES,
    "POST /workspaces/{workspace_id}/blueprint-startup/reconcile": _RUNS_WORK,
    "PUT /blueprints/{blueprint_id}": _CATALOGUE,
    "DELETE /blueprints/{blueprint_id}": _CATALOGUE,
    "POST /blueprints/{blueprint_id}/share-token": _CATALOGUE,
    "DELETE /blueprints/{blueprint_id}/share-token": _CATALOGUE,
    "POST /blueprints/{blueprint_id}/showcase-assets": _CATALOGUE,
    "DELETE /blueprints/{blueprint_id}/showcase-assets/{asset_id}": _CATALOGUE,
    "POST /blueprints/{blueprint_id}/favorite": "a person's own bookmark",
    # client delivery
    "POST /client-deliveries/invites/{token}/accept": _OWN_ANSWER,
    "POST /clients/{client_id}/contacts": "client records, not a Workspace's",
    "PUT /clients/{client_id}/contacts/{contact_id}": "client records, not a Workspace's",
    "DELETE /clients/{client_id}/contacts/{contact_id}": "client records, not a Workspace's",
}

CHAT_VERBS = ("add", "change", "remove")


def chat_gaps() -> list[tuple[str, str]]:
    """(detail key, verb) pairs a person cannot do in chat on a live Workspace."""
    return [(d.key, verb) for d in DETAILS for verb in CHAT_VERBS if is_missing(d.cells()[verb])]


def coverage_summary() -> dict[str, object]:
    """Counts for the coverage metric: applicable cells and how many have a path."""
    summary: dict[str, object] = {"details": len(DETAILS)}
    for surface in ("architect", "add", "change", "remove", "mcp"):
        applicable = [d for d in DETAILS if d.cells()[surface] != NA]
        summary[surface] = {
            "applicable": len(applicable),
            "covered": sum(not is_missing(d.cells()[surface]) for d in applicable),
        }
    in_chat = [d for d in DETAILS if any(d.cells()[v] != NA for v in CHAT_VERBS)]
    summary["fully_adjustable_in_chat"] = {
        "applicable": len(in_chat),
        "covered": sum(not any(is_missing(d.cells()[v]) for v in CHAT_VERBS) for d in in_chat),
    }
    return summary
