"""Workspace Agent tools for Manor AI in workspace chat.

These handlers are the durable operation layer behind natural-language
Workspace chat. Internal masters reach them through
``manor(action="workspace")``; narrow historical names remain as compatibility
or external least-privilege entries.
"""
from __future__ import annotations

import json
from typing import Any

from packages.core.ai.runtime.composite_tools import WorkspaceToolAction
from packages.core.ai.runtime.stat_actions import STAT_ASSESSMENT_GUIDANCE, runtime_stat_action
from packages.core.ai.runtime.workspace_composite_actions import (
    runtime_visualize_workspace_ledgers_action,
)
from packages.core.ai.runtime import (
    runtime_get_goal_status_action,
    runtime_update_goal_value_action,
    runtime_workspace_add_knowledge_documents_action,
    runtime_workspace_add_rule_action,
    runtime_workspace_answer_task_blocker_action,
    runtime_workspace_create_knowledge_folder_action,
    runtime_workspace_create_task_action,
    runtime_workspace_delegate_service_action,
    runtime_workspace_list_knowledge_action,
    runtime_workspace_operation_action,
    runtime_workspace_remove_knowledge_document_action,
    runtime_workspace_request_strategist_review_action,
    runtime_workspace_resolve_hitl_action,
    runtime_workspace_update_task_runtime_action,
    runtime_workspace_update_knowledge_policy_action,
)
from packages.core.ai.runtime.tool_context import RUNTIME_TOOL_CONTEXT_KEYS
from packages.core.ai.runtime.workspace_operation_actions import (
    WORKSPACE_OPERATION_CONFIGURATION_GUIDANCE,
    WORKSPACE_OPERATION_ACTIONS,
    describe_operation_patch_ops,
)

from packages.core.services.workspace_operation_service import operation_patch_item_schema


_WORKSPACE_PROTECTED_CONTEXT_KEYS = frozenset(
    {
        "entity_id",
        "user_id",
        "workspace_id",
        "conversation_id",
        "actor_agent_id",
    }
    | set(RUNTIME_TOOL_CONTEXT_KEYS)
)


def _workspace_action_params(params: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in params.items()
        if key not in _WORKSPACE_PROTECTED_CONTEXT_KEYS
    }


WORKSPACE_AGENT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_agent",
        "description": "Workspace control: search, task, knowledge, rule, strategist.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(WorkspaceToolAction.values()),
                },
                "params": {
                    "type": "object",
                    "description": (
                        "Action-specific parameters. For delegate_service include "
                        "service_key or agent_subscription_id, prompt, and optional max_rounds; "
                        "to run several services at once pass tasks: [{service_key or "
                        "agent_subscription_id, prompt}] (up to 20, one per service). "
                        "For read_delegation_result pass run_id and optional offset to read "
                        "the rest of a shortened delegated answer. "
                        "Repeated calls continue the same private Agent session in this conversation; "
                        "pass the returned session_id to bind a follow-up explicitly. "
                        "The default round budget matches normal chat. continue_interrupted=true: "
                        "Continue after you have checked the previous turn's effects; this does not repeat it. "
                        "For add_rule include description; add explicit rule_type plus action_patterns "
                        "or capability_patterns when runtime enforcement is required. "
                        "For get_goal_status pass optional goal_id; the current workspace_id "
                        "is applied automatically. For update_goal_value pass goal_id (or goal_key) AND value in the same params object, "
                        "and optional note to append a verified manual goal_measurements row. "
                        "For add_assessed_metrics pass templates (latest_video_views, latest_video_comments, "
                        "latest_video_likes, followers, active_users), optional service_key and cadence=daily|weekly. "
                        "For resolve_hitl pass message_id or hitl_id and action='respond' "
                        "with response for ordinary input; payload.fields/answers and "
                        "payload.attachments may carry structured answers or file references. "
                        "Use action='approve'/'reject' only for approval decisions; "
                        "note is an optional approval explanation. "
                        "For operation pass params.action ("
                        + "/".join(WORKSPACE_OPERATION_ACTIONS)
                        + "), optional draft_id, and patches as [{op, payload}]; design_app takes "
                        "brief and optional audience and feedback instead of patches; test_app takes only an "
                        "optional draft_id. "
                        "Use operation action=get_current first for read-only source "
                        "rule keys/types/patterns and live governance before changing restrictions. "
                        "create_draft requires nonempty patches in the same call. "
                        + WORKSPACE_OPERATION_CONFIGURATION_GUIDANCE
                        + describe_operation_patch_ops()
                        + STAT_ASSESSMENT_GUIDANCE
                    ),
                },
            },
            "required": ["action"],
        },
    },
}


WORKSPACE_LIST_KNOWLEDGE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_list_knowledge",
        "description": (
            "List workspace Knowledge Nets and attached documents. "
            "Use before changing workspace knowledge when the user refers to a "
            "net or document by name. Returned documents include markdown_link; "
            "copy it verbatim when mentioning a file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "include_documents": {
                    "type": "boolean",
                    "description": "Include document details for each group. Default true.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum documents per group, default 20.",
                },
            },
            "required": [],
        },
    },
}


WORKSPACE_CREATE_KNOWLEDGE_FOLDER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_create_knowledge_folder",
        "description": (
            "Create a user-manageable workspace Knowledge Net. Nets are "
            "optional document networks inside the workspace's knowledge; documents added here "
            "remain normal Knowledge documents."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Knowledge Net name."},
                "purpose": {
                    "type": "string",
                    "description": "How agents should use this Knowledge Net.",
                },
                "use_by_default": {
                    "type": "boolean",
                    "description": "Prefer this Knowledge Net in workspace retrieval policy.",
                },
            },
            "required": ["name"],
        },
    },
}


WORKSPACE_ADD_KNOWLEDGE_DOCUMENTS_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_add_knowledge_documents",
        "description": (
            "Attach existing Knowledge documents to workspace knowledge. Use the "
            "default Workspace Knowledge collection when no group is specified. "
            "This does not duplicate or move the documents."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "document_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Existing document ids to attach.",
                },
                "document_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Document names to resolve when ids are not known.",
                },
                "group_id": {"type": "string", "description": "Optional target Knowledge Net/group id."},
                "group_name": {
                    "type": "string",
                    "description": "Optional target Knowledge Net name. If omitted, uses Workspace Knowledge.",
                },
                "create_group_if_missing": {
                    "type": "boolean",
                    "description": "Create group_name as a Knowledge Net if it does not exist.",
                },
                "use_by_default": {
                    "type": "boolean",
                    "description": "Prefer the target group in workspace retrieval policy.",
                },
            },
            "required": [],
        },
    },
}


WORKSPACE_REMOVE_KNOWLEDGE_DOCUMENT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_remove_knowledge_document",
        "description": (
            "Detach a document from workspace knowledge without deleting the "
            "document from the user's Knowledge base."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "document_id": {"type": "string", "description": "Document id to detach."},
                "document_name": {"type": "string", "description": "Document name to resolve if id is unknown."},
                "group_id": {"type": "string", "description": "Optional group id to detach from."},
                "group_name": {"type": "string", "description": "Optional group name to detach from."},
                "all_groups": {
                    "type": "boolean",
                    "description": "When true or no group is given, detach from all workspace knowledge groups.",
                },
            },
            "required": [],
        },
    },
}


WORKSPACE_UPDATE_KNOWLEDGE_POLICY_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_update_knowledge_policy",
        "description": (
            "Update workspace knowledge retrieval policy or Knowledge Net metadata, such "
            "as auto-search, cite sources, strict mode, net purpose, and "
            "whether a net is preferred by default."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "auto_search": {"type": "boolean", "description": "Let agents search workspace knowledge when relevant."},
                "citation_required": {"type": "boolean", "description": "Prefer citations/source names when knowledge affects an answer."},
                "strict_mode": {"type": "boolean", "description": "For knowledge tasks, stay inside workspace knowledge unless user adds more sources."},
                "retrieval_mode": {
                    "type": "string",
                    "enum": ["auto", "manual", "strict"],
                    "description": "Workspace retrieval mode.",
                },
                "group_id": {"type": "string", "description": "Optional Knowledge Net/group id to update."},
                "group_name": {"type": "string", "description": "Optional Knowledge Net/group name to update."},
                "name": {"type": "string", "description": "Optional new Knowledge Net/group name."},
                "purpose": {"type": "string", "description": "Optional Knowledge Net/group purpose."},
                "use_by_default": {"type": "boolean", "description": "Add or remove the Knowledge Net from default/preferred groups."},
            },
            "required": [],
        },
    },
}


WORKSPACE_CREATE_TASK_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_create_task",
        "description": (
            "Create a new task or customer support ticket inside the current "
            "workspace and persist any task-specific runtime instructions, "
            "required knowledge references, and guardrail rules in "
            "task.details.runtime_context. Use this in workspace chat or "
            "public/customer chat when the user asks Manor AI to prepare, do, "
            "follow up, coordinate a concrete piece of work, or record an "
            "issue/request for staff. For installed Workspace Flows that already "
            "have a chat entrypoint, use start_workspace_flow so a WorkflowRun is "
            "created. Never say a workflow has started unless a WorkflowRun exists."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short task title."},
                "description": {"type": "string", "description": "Task details and expected outcome."},
                "priority": {
                    "type": "integer",
                    "description": "Priority: 5=critical, 4=high, 3=medium, 2=low, 1=minimal.",
                },
                "task_type": {
                    "type": "string",
                    "description": (
                        "Task type slug. Use interactive when the work itself is an "
                        "adaptive conversation, such as teaching, coaching, practice, "
                        "or a mock interview; otherwise default to general."
                    ),
                },
                "session_config": {
                    "type": "object",
                    "description": (
                        "Optional interactive-session contract, such as objective, "
                        "opening, phases, rubric, completion criteria, or source context."
                    ),
                },
                "assignee_id": {
                    "type": "string",
                    "description": "User/staff id, only when the user names a person to do it; the Task then waits for them.",
                },
                "agent_id": {"type": "string", "description": "Optional agent id to associate with the task."},
                "agent_type": {"type": "string", "description": "Optional agent type/service key hint."},
                "deadline": {"type": "string", "description": "Optional ISO-8601 deadline."},
                "runtime_instructions": {
                    "type": "string",
                    "description": "Task-only instructions from the user's latest message.",
                },
                "required_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Document ids, file refs, or knowledge group refs required for this task.",
                },
                "rules": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Task-only guardrails. Each rule may include description, "
                        "rule_type, action_patterns, severity, and rule_key. Target "
                        "the actual constrained action: use external_message.send for "
                        "message-content rules; use workspace.task.create only when "
                        "the user explicitly forbids creating nested tasks from this task."
                    ),
                },
                "knowledge_query": {
                    "type": "string",
                    "description": "Natural-language description of knowledge the worker should consult.",
                },
                "owner_service_key": {
                    "type": "string",
                    "description": (
                        "Optional active workspace service responsible for this task. "
                        "Without a pinned owner, first execution and retries use the "
                        "workspace team, constrained by delegate_service_keys when supplied."
                    ),
                },
                "delegate_service_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional workspace service keys the planner may delegate to.",
                },
                "depends_on_task_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional predecessor task ids whose outputs are required before "
                        "this task can start. Use when the user's request depends on "
                        "previous or running workspace task outputs."
                    ),
                },
                "goal_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional active workspace goal ids or metric keys this task is "
                        "intended to move. Use when the user's request is part of a "
                        "specific goal."
                    ),
                },
                "start": {
                    "type": "boolean",
                    "description": (
                        "In Chat the Task starts by default and the Workspace Agent assigns it. "
                        "Set false only when the user says it is for later or not to start yet."
                    ),
                },
            },
            "required": ["title"],
        },
    },
}


WORKSPACE_UPDATE_TASK_RUNTIME_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_update_task_runtime",
        "description": (
            "Add or replace runtime instructions, required references, and "
            "task-only guardrail rules for an existing workspace task. Use when "
            "the user gives extra requirements for a specific task during "
            "workspace chat. Default behavior is append-only; set replace=true "
            "only when the user explicitly wants to overwrite prior runtime context. "
            "For added roles or review stages on an active task, use this tool instead "
            "of creating workspace-wide rules or new tasks."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Existing workspace task id."},
                "runtime_instructions": {"type": "string", "description": "Additional task-only instructions."},
                "required_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Additional document/file/knowledge refs required for the task.",
                },
                "rules": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Additional task-only guardrails.",
                },
                "knowledge_query": {
                    "type": "string",
                    "description": "Knowledge the task should consult.",
                },
                "replace": {
                    "type": "boolean",
                    "description": "When true, replace runtime_context instead of appending.",
                },
                "start": {
                    "type": "boolean",
                    "description": "Start this pending Task's own run now (e.g. one drafted earlier).",
                },
                "depends_on_task_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Earlier stages' task ids: this pending Task starts when they complete.",
                },
            },
            "required": ["task_id"],
        },
    },
}


WORKSPACE_START_TASK_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_start_task",
        "description": (
            "Start a pending workspace Task (for example one drafted earlier without "
            "starting): it runs with its own instructions, Agents and rules."
        ),
        "parameters": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "Pending workspace task id."}},
            "required": ["task_id"],
        },
    },
}

WORKSPACE_HOLD_FOR_APPROVAL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_hold_for_approval",
        "description": (
            "Pause kinds of action at a review card for the rest of this conversation, when "
            "the user asks for that here (\"stop at the card\", \"let me check before you "
            "save\"). It only adds reviews. Standing Workspace rules use add_rule instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "categories": {
                    "type": "array", "minItems": 1,
                    "items": {"type": "string", "enum": [
                        "files", "communication", "publishing", "deletion",
                        "purchases", "automation", "browser", "workspace",
                    ]},
                    "description": "files covers Knowledge and file writes.",
                },
                "reason": {"type": "string", "description": "The user's words, briefly."},
            },
            "required": ["categories"],
        },
    },
}

WORKSPACE_ADD_RULE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_add_rule",
        "description": (
            "Add a persistent workspace-level operating rule/guardrail. Natural-language "
            "description is agent-visible guidance only. For runtime enforcement, explicitly "
            "supply rule_type plus action_patterns or capability_patterns; no keyword inference "
            "is performed. action_patterns must be action keys Manor runs (a rule naming "
            "anything else is rejected); for a whole kind of action use the operation "
            'draft\'s approval_selectors, e.g. [{"kind": "category", "category": "publishing"}]. '
            "A limit or condition such as 'at most 6 per "
            "person' is guidance: omit rule_type and action_patterns. By default "
            "this creates an operation draft and asks the user to approve before "
            "syncing runtime governance. Use only when the user clearly wants "
            "the rule to apply to the workspace beyond a single task. Do not "
            "use for temporary task roles, review stages, or downstream workflow "
            "appended to an existing task."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "The rule in the user's words.",
                },
                "rule_key": {
                    "type": "string",
                    "description": "Optional stable key. Generated from description when omitted.",
                },
                "rule_type": {
                    "type": "string",
                    "enum": [
                        "approval_required",
                        "hitl_required",
                        "require_approval",
                        "deny",
                        "never_allow",
                        "block",
                        "draft_only",
                        "auto_approve",
                        "allow",
                        "exception",
                    ],
                    "description": "Explicit enforcement type. Omit for non-runtime operating guidance.",
                },
                "action_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional governance action keys Manor runs, e.g. social_post.publish, "
                        "external_message.send, workspace.file.create, or <integration>.<action>."
                    ),
                },
                "capability_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional explicit Manor Runtime BusinessCapability patterns.",
                },
                "severity": {"type": "string", "description": "Optional severity label."},
                "notes": {"type": "string", "description": "Optional operator notes."},
                "user_confirmation": {
                    "type": "boolean",
                    "description": (
                        "Set true only when the user has explicitly approved applying this "
                        "exact rule change. Default false creates a review draft first."
                    ),
                },
            },
            "required": ["description"],
        },
    },
}


WORKSPACE_REQUEST_STRATEGIST_REVIEW_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_request_strategist_review",
        "description": (
            "Request a Strategist review for the current workspace. Use when "
            "the user asks Manor AI to plan, reprioritize, propose next tasks, "
            "or reassess workspace goals/rules/knowledge after new context. Do not "
            "use merely because the user appended task-local roles or review stages; "
            "persist those with workspace_update_task_runtime unless the user explicitly "
            "asks to replan or create follow-up tasks now. Pausing automatic running "
            "still permits an explicit user-requested review; background automatic "
            "reviews remain stopped. Deleted or unavailable workspaces cannot start "
            "a review. Report any block truthfully.\n\n"
            "TWO-STEP CONTRACT: if proposals from an earlier review are still "
            "awaiting the user's decision, this returns "
            "{\"needs_decision\": true, \"conflict\": {...}} and does NOT start a "
            "review. Do not retry blindly. Tell the user how many proposals are "
            "open, name them, and ask whether to start a fresh review and reject "
            "the open ones. Only if they say yes, call this tool again with "
            "supersede=true — that rejects the open proposals and runs the review."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Why the review is needed."},
                "countdown_seconds": {
                    "type": "integer",
                    "description": "Delay before dispatch, 0-300 seconds. Default 1.",
                },
                "supersede": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY after the user confirmed, in this "
                        "conversation, that the still-open proposals from the "
                        "previous review may be rejected and replaced. Never set "
                        "it on the first call."
                    ),
                },
            },
            "required": [],
        },
    },
}


WORKSPACE_OPERATION_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_operation",
        "description": (
            "Draft, validate, preview, apply, or discard workspace runtime "
            "changes. Use for workspace-wide service/agent/tool/skill/channel/"
            "integration/rule/budget/heartbeat/strategist changes. Applying "
            "requires explicit user confirmation. Use action=get_current for read-only "
            "source rules and live governance; inspect the blocking rule before drafting "
            "a restriction change and re-read the policy after approval."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(WORKSPACE_OPERATION_ACTIONS),
                },
                "draft_id": {"type": "string", "description": (
                    "Operation draft id when updating an existing draft. "
                    "create_draft returns the user's review card only when the "
                    "draft validates; otherwise it returns status='needs_fix' "
                    "with the validation errors and no card is shown. Fix the "
                    "errors with patch_draft on this draft_id — the review card "
                    "is returned once the draft is valid."
                )},
                "source_event_id": {"type": "string", "description": "Optional source label for audit."},
                "patches": {
                    "type": "array",
                    "items": operation_patch_item_schema(),
                    "description": (
                        "Operation patches as {op, payload}. create_draft requires nonempty "
                        "patches in the same call; do not create an empty draft first. "
                        + WORKSPACE_OPERATION_CONFIGURATION_GUIDANCE
                        + describe_operation_patch_ops()
                        + " Use goal.measurement_sources.update to attach "
                        "measurement_source, measurement_cadence, baseline_value, "
                        "or current_value to existing goals by goal_key, "
                        "metric_key, key, id, or title. For manual dashboard "
                        "entry sources, set provider='manual' with "
                        "params.preserve_workspace_manual=true so workspace "
                        "goals do not default back to internal task-impact "
                        "measurement. "
                        "Prefer capability_binding.upsert with "
                        "capability_type='capability' and capability_id such as "
                        "'workspace.task', 'workspace.knowledge', or "
                        "'automation.manage' when the request maps to a Manor "
                        "runtime BusinessCapability. Use direct tool_name only "
                        "for narrow custom tools. Do not use action labels such "
                        "as 'publish' as capability_type; use 'action' for "
                        "plain action keys. "
                        "For a user's request to stop using an integration in this "
                        "Workspace, use integration.remove with payload.provider. "
                        "To restore a previously disabled provider, use "
                        "integration.enable. To add an integration, discover "
                        "the provider's server_key and then use "
                        "capability_binding.upsert with payload.binding fields "
                        "owner_scope (workspace_agent/service/agent/task; "
                        "omit it or use workspace_agent unless a specific "
                        "service_key/agent_id/task_id owns the binding), "
                        "capability_type='mcp', integration_key='<server_key>'. "
                        "A provider the user has not connected yet can still be added: "
                        "validation warns integration_pending_connection, the draft "
                        "applies with it waiting, and the Workspace asks in its chat to "
                        "connect it. Keep the user's rules for it. Only include allowed_tools when the user wants to "
                        "narrow that server's actions. Add "
                        "rule.add patches for approval/review requirements."
                    ),
                },
                "user_confirmation": {
                    "type": "boolean",
                    "description": "Must be true to apply a draft after the user confirms.",
                },
                "brief": {"type": "string", "description": (
                    "design_app only: what the person wants to do from the App page, in their words."
                )},
                "audience": {"type": "string", "description": (
                    "design_app only: who the page is for and what they act on first, as the person chose it."
                )},
                "feedback": {"type": "string", "description": (
                    "design_app only: why the last design was sent back and what to change; pass its draft_id too."
                )},
            },
            "required": ["action"],
        },
    },
}


WORKSPACE_RESOLVE_HITL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "workspace_resolve_hitl",
        "description": (
            "Resolve an open workspace chat HITL request when the user's latest "
            "message is semantically answering it. Use the Open Workspace HITL "
            "Requests context to choose the target; do not call this for unrelated "
            "chat or unclear intent. Use respond with response for human_input/needs_input cards, "
            "and approve/reject for workspace_operation_review cards. For a failed Workflow's "
            "workflow_retry card, approve retries that run with its original inputs and brief "
            "(the user asks to continue or finish it) and reject cancels it. Other kinds "
            "keep their dedicated card controls; never resolve authorization with a reply."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "The pending_action message_id from Open Workspace HITL Requests.",
                },
                "hitl_id": {
                    "type": "string",
                    "description": "The HITL id/draft_id/review_id when message_id is not available.",
                },
                "action": {
                    "type": "string",
                    "enum": ["respond", "approve", "reject"],
                    "description": "respond submits ordinary input; approve/reject relays an explicit approval decision.",
                },
                "response": {
                    "type": "string",
                    "description": "The user's ordinary reply, restated faithfully. Required for respond unless payload contains structured answers or attachments.",
                },
                "note": {
                    "type": "string",
                    "description": "Optional explanation for an approve/reject decision. Ordinary reply text belongs in response.",
                },
                "payload": {
                    "type": "object",
                    "description": "Optional structured input fields/answers or existing Knowledge attachment references; file access is checked when resolving.",
                    "properties": {
                        "fields": {"type": "object"},
                        "answers": {"type": "object"},
                        "attachments": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string", "minLength": 1},
                                    "document_id": {"type": "string", "minLength": 1},
                                },
                                "anyOf": [{"required": ["id"]}, {"required": ["document_id"]}],
                            },
                        },
                    },
                },
            },
            "required": ["action"],
        },
    },
}


ANSWER_TASK_BLOCKER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "answer_task_blocker",
        "description": (
            "Route the user's answer to an open task blocker back to the paused "
            "task. Use the Open Task Blockers context to pick the request_id when "
            "the user's latest message answers, confirms, or declines one of them. "
            "The original task resumes with its own tools — never re-delegate the "
            "same goal instead of answering the blocker. Not for login walls "
            "(those need the card's sign-in flow) or unrelated chat."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "request_id": {
                    "type": "string",
                    "description": "The blocker's request_id from Open Task Blockers.",
                },
                "answer": {
                    "type": "string",
                    "description": "The user's answer, restated faithfully (free-form blockers).",
                },
                "answers": {
                    "type": "object",
                    "description": "Structured answers keyed by the blocker's question fields (form blockers).",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "true only when the user explicitly confirmed a destructive action.",
                },
                "refuse": {
                    "type": "boolean",
                    "description": "true when the user declines — cancels the blocked step.",
                },
            },
            "required": ["request_id"],
        },
    },
}


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


async def _workspace_agent_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    raw_action = str(kwargs.get("action") or "").strip()
    raw_params = kwargs.get("params") or {}
    params = raw_params if isinstance(raw_params, dict) else {}
    if not raw_action:
        return _dumps({"error": "action is required"})

    try:
        action = WorkspaceToolAction(raw_action)
    except ValueError:
        return _dumps({"error": f"unsupported workspace_agent action: {raw_action}"})

    if action is WorkspaceToolAction.SEARCH:
        from packages.core.ai.runtime import runtime_workspace_search

        return await runtime_workspace_search(
            entity_id=entity_id,
            workspace_id=workspace_id,
            **_workspace_action_params(params),
        )

    if action in {WorkspaceToolAction.GET_STAT_STATUS, WorkspaceToolAction.RECORD_STAT_ASSESSMENT,
                  WorkspaceToolAction.ADD_ASSESSED_METRICS}:
        return await runtime_stat_action(
            action=action.value, entity_id=entity_id, workspace_id=workspace_id,
            user_id=user_id, params=_workspace_action_params(params),
            origin={"workflow_run_id": kwargs.get("_workflow_run_id_from_context"),
                    "task_id": kwargs.get("task_id"), "conversation_id": conversation_id},
        )

    handlers = {
        WorkspaceToolAction.CREATE_TASK: _workspace_create_task_handler,
        WorkspaceToolAction.UPDATE_TASK_RUNTIME: _workspace_update_task_runtime_handler,
        WorkspaceToolAction.START_TASK: _workspace_start_task_handler,
        WorkspaceToolAction.HOLD_FOR_APPROVAL: _workspace_hold_for_approval_handler,
        WorkspaceToolAction.LIST_KNOWLEDGE: _workspace_list_knowledge_handler,
        WorkspaceToolAction.CREATE_KNOWLEDGE_FOLDER: _workspace_create_knowledge_folder_handler,
        WorkspaceToolAction.ADD_KNOWLEDGE_DOCUMENTS: _workspace_add_knowledge_documents_handler,
        WorkspaceToolAction.REMOVE_KNOWLEDGE_DOCUMENT: _workspace_remove_knowledge_document_handler,
        WorkspaceToolAction.UPDATE_KNOWLEDGE_POLICY: _workspace_update_knowledge_policy_handler,
        WorkspaceToolAction.ADD_RULE: _workspace_add_rule_handler,
        WorkspaceToolAction.GET_GOAL_STATUS: _workspace_get_goal_status_handler,
        WorkspaceToolAction.UPDATE_GOAL_VALUE: _workspace_update_goal_value_handler,
        WorkspaceToolAction.OPERATION: _workspace_operation_handler,
        WorkspaceToolAction.REQUEST_STRATEGIST_REVIEW: _workspace_request_strategist_review_handler,
        WorkspaceToolAction.DELEGATE_SERVICE: _workspace_delegate_service_handler,
        WorkspaceToolAction.READ_DELEGATION_RESULT: _workspace_read_delegation_result_handler,
        WorkspaceToolAction.RESOLVE_HITL: _workspace_resolve_hitl_handler,
        WorkspaceToolAction.ANSWER_TASK_BLOCKER: _answer_task_blocker_handler,
        WorkspaceToolAction.VISUALIZE_LEDGERS: _workspace_visualize_ledgers_handler,
        WorkspaceToolAction.LIST_ATTENTION: _workspace_list_attention_handler,
        WorkspaceToolAction.LIST_TRACKING: _workspace_list_tracking_handler,
    }
    handler = handlers.get(action)
    if not handler:
        return _dumps({"error": f"unsupported workspace_agent action: {raw_action}"})

    # Stamp the active agent persona so task logs/comments it writes are
    # attributed to that agent in the activity UI (not a generic
    # "workspace-agent"). The id is injected by the runtime tool harness.
    action_params = _workspace_action_params(params)
    context_kwargs = {
        key: value
        for key, value in kwargs.items()
        if key in RUNTIME_TOOL_CONTEXT_KEYS
    }
    runtime_task_id = str(context_kwargs.get("task_id") or "").strip()
    requested_task_id = str(params.get("task_id") or "").strip()
    targets_task = action in {WorkspaceToolAction.UPDATE_TASK_RUNTIME, WorkspaceToolAction.START_TASK}
    if (
        targets_task
        and runtime_task_id
        and requested_task_id
        and requested_task_id != runtime_task_id
    ):
        return _dumps({"error": "task_id conflicts with active runtime task"})
    if (
        targets_task
        and not runtime_task_id
        and requested_task_id
    ):
        # A global Workspace chat may target a task explicitly. A task-scoped
        # Runtime requires an exact match with its injected target above.
        action_params["task_id"] = requested_task_id
    actor_kwargs: dict[str, Any] = {}
    if action in {
        WorkspaceToolAction.CREATE_TASK,
        WorkspaceToolAction.UPDATE_TASK_RUNTIME,
        WorkspaceToolAction.START_TASK,
    }:
        actor_agent_id = str(kwargs.get("_agent_id_from_context") or "").strip()
        if actor_agent_id:
            actor_kwargs["actor_agent_id"] = actor_agent_id

    return await handler(
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        **context_kwargs,
        **actor_kwargs,
        **action_params,
    )


async def _workspace_create_task_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    actor_agent_id: str | None = None,
    **kwargs: Any,
) -> str:
    actor_agent_id = actor_agent_id or str(kwargs.get("_agent_id_from_context") or "").strip() or None
    actor_kwargs = {"actor_agent_id": actor_agent_id} if actor_agent_id else {}
    return await runtime_workspace_create_task_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        conversation_id=conversation_id or None,
        **actor_kwargs,
        params=kwargs,
    )


async def _workspace_update_task_runtime_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    actor_agent_id: str | None = None,
    **kwargs: Any,
) -> str:
    actor_agent_id = actor_agent_id or str(kwargs.get("_agent_id_from_context") or "").strip() or None
    actor_kwargs = {"actor_agent_id": actor_agent_id} if actor_agent_id else {}
    return await runtime_workspace_update_task_runtime_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        conversation_id=conversation_id or None,
        **actor_kwargs,
        params=kwargs,
    )


async def _workspace_start_task_handler(**kwargs: Any) -> str:
    """``update_task_runtime`` with ``start=true``: the name a model reaches for."""
    return await _workspace_update_task_runtime_handler(**{**kwargs, "start": True})


async def _workspace_hold_for_approval_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    from packages.core.database import async_session
    from packages.core.governance.conversation_holds import HOLDABLE_CATEGORIES, add_conversation_holds

    raw = kwargs.get("categories")
    categories = [raw] if isinstance(raw, str) else list(raw or [])
    unknown = [c for c in categories if c not in HOLDABLE_CATEGORIES]
    if not categories or unknown:
        return json.dumps({
            "error": "invalid_categories", "unknown": unknown,
            "message": f"Hold one or more of: {', '.join(HOLDABLE_CATEGORIES)}.",
        })
    if not conversation_id:
        return json.dumps({"error": "conversation_required", "message": "Holds belong to a conversation."})
    async with async_session() as db:
        held = await add_conversation_holds(
            db, entity_id=entity_id, conversation_id=conversation_id,
            categories=categories, reason=str(kwargs.get("reason") or ""),
        )
        await db.commit()
    return json.dumps({
        "held": held,
        "next": (
            "Matching actions in this conversation now stop at an approval card. Go ahead with "
            "the work the user asked for; a held action waits for their approval."
        ),
    })


async def _workspace_list_knowledge_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_list_knowledge_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        params=kwargs,
    )


async def _workspace_create_knowledge_folder_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_create_knowledge_folder_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        params=kwargs,
    )


async def _workspace_add_knowledge_documents_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_add_knowledge_documents_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        params=kwargs,
    )


async def _workspace_remove_knowledge_document_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_remove_knowledge_document_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        params=kwargs,
    )


async def _workspace_update_knowledge_policy_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_update_knowledge_policy_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        params=kwargs,
    )


async def _workspace_operation_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_operation_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        conversation_id=conversation_id or None,
        params=kwargs,
    )


async def _workspace_resolve_hitl_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_resolve_hitl_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        user_id=user_id or None,
        params=kwargs,
    )


async def _workspace_visualize_ledgers_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_visualize_workspace_ledgers_action(
        entity_id=entity_id,
        tool_kwargs={
            "workspace_id": workspace_id,
            "conversation_id": conversation_id,
            **kwargs,
        },
    )


async def _workspace_add_rule_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_add_rule_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        conversation_id=conversation_id or None,
        params=kwargs,
    )


async def _workspace_delegate_service_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    from packages.core.ai.runtime.workspace_delegation_actions import runtime_settled_delegation

    return await runtime_settled_delegation(_workspace_delegate_service(
        entity_id=entity_id, user_id=user_id, workspace_id=workspace_id,
        conversation_id=conversation_id, **kwargs,
    ))


async def _workspace_delegate_service(
    *, entity_id: str, user_id: str, workspace_id: str, conversation_id: str, **kwargs: Any,
) -> str:
    if isinstance(kwargs.get("tasks"), list):
        shared = {key: value for key, value in kwargs.items() if key != "tasks"}
        return await _run_delegation_tasks(
            entity_id=entity_id, user_id=user_id, workspace_id=workspace_id,
            conversation_id=conversation_id, tasks=kwargs["tasks"], shared=shared,
        )
    from packages.core.ai.runtime.workspace_delegation_actions import (
        runtime_delegation_answer_budget,
        runtime_delegation_tool_result,
    )

    return runtime_delegation_tool_result(await runtime_workspace_delegate_service_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        conversation_id=conversation_id or None,
        params={**kwargs, "answer_max_chars": runtime_delegation_answer_budget(1)},
    ))


async def _workspace_read_delegation_result_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    from packages.core.ai.runtime.workspace_delegation_actions import runtime_read_delegation_result_action

    return await runtime_read_delegation_result_action(
        entity_id=entity_id,
        workspace_id=workspace_id or None,
        user_id=user_id or None,
        conversation_id=conversation_id or None,
        params=kwargs,
    )


async def _workspace_request_strategist_review_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_request_strategist_review_action(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        params=kwargs,
    )


async def _workspace_list_tracking_handler(
    entity_id: str = "",
    workspace_id: str = "",
    **kwargs: Any,
) -> str:
    """What this Workspace keeps an eye on, how often, and how much it says."""
    from sqlalchemy import select

    from packages.core.database import async_session
    from packages.core.models.workspace import Workspace
    from packages.core.services.workspace_tracking import workspace_tracking

    target = workspace_id or str(kwargs.get("workspace_id") or "")
    if not target:
        return _dumps({"error": "workspace_id is required"})
    async with async_session() as db:
        workspace = (await db.execute(
            select(Workspace).where(
                Workspace.id == target, Workspace.entity_id == entity_id, Workspace.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if workspace is None:
            return _dumps({"error": "workspace not found"})
        return _dumps(await workspace_tracking(db, workspace))


async def _workspace_list_attention_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    """Open situations in this Workspace that may need a person."""
    from packages.core.attention.query import list_open_attention, serialize_attention_item
    from packages.core.database import async_session

    target = workspace_id or str(kwargs.get("workspace_id") or "")
    if not target:
        return _dumps({"error": "workspace_id is required"})
    try:
        limit = int(kwargs.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    async with async_session() as db:
        items = [
            serialize_attention_item(item)
            for item in await list_open_attention(
                db, entity_id=entity_id, workspace_id=target, limit=limit,
            )
        ]
    return _dumps({
        "items": items,
        "count": len(items),
        "note": (
            "Kept in step with the Workspace every few minutes: waiting approvals and "
            "inputs, proposals waiting for a decision, accounts to reconnect, unfinished "
            "setup, paused automations, budget used, goals off pace, blocked or overdue work."
        ),
    })


async def _workspace_get_goal_status_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    params = dict(kwargs)
    if workspace_id:
        params.setdefault("workspace_id", workspace_id)
    return await runtime_get_goal_status_action(
        entity_id=entity_id,
        params=params,
        user_id=user_id or None,
    )


async def _workspace_update_goal_value_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    params = dict(kwargs)
    if workspace_id:
        params.setdefault("workspace_id", workspace_id)
    return await runtime_update_goal_value_action(
        entity_id=entity_id,
        params=params,
        user_id=user_id or None,
    )


async def _answer_task_blocker_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    return await runtime_workspace_answer_task_blocker_action(
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        params=dict(kwargs),
    )


async def _run_delegation_tasks(
    *,
    entity_id: str,
    user_id: str,
    workspace_id: str,
    conversation_id: str,
    tasks: list[Any],
    shared: dict[str, Any],
) -> str:
    """Run delegation tasks: one runs as before, several run at the same time.

    The shared delegation core checks the tasks (see
    ``runtime_delegation_batch``); chat then runs them nested in this turn.
    A lone task resolves its own agent; several are pinned by the parallel
    runner after its depth check.
    """
    from packages.core.ai.runtime.workspace_delegation_actions import (
        runtime_delegation_answer_budget,
        runtime_delegation_batch,
        runtime_delegation_batch_result,
        runtime_workspace_delegate_parallel,
    )

    batch = await runtime_delegation_batch(
        entity_id=entity_id, workspace_id=workspace_id, tasks=tasks, shared=shared, pin_targets=False,
    )
    if batch.error is not None:
        return batch.error
    items = batch.items
    if len(items) == 1:
        return runtime_delegation_batch_result(items, [await runtime_workspace_delegate_service_action(
            entity_id=entity_id,
            workspace_id=workspace_id,
            user_id=user_id or None,
            conversation_id=conversation_id or None,
            params={**shared, **items[0]["params"], "answer_max_chars": runtime_delegation_answer_budget(1)},
        )])
    return await runtime_workspace_delegate_parallel(
        entity_id=entity_id,
        workspace_id=workspace_id,
        user_id=user_id or None,
        conversation_id=conversation_id or None,
        items=items,
        shared_params=shared,
    )


async def _delegate_to_agent_handler(
    entity_id: str = "",
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    **kwargs: Any,
) -> str:
    """Hand tasks to Workspace agents named as people see them."""
    from packages.core.ai.runtime.workspace_delegation_actions import (
        runtime_delegation_tool_arguments,
        runtime_settled_delegation,
    )

    tasks, shared = runtime_delegation_tool_arguments(kwargs)
    return await runtime_settled_delegation(_run_delegation_tasks(
        entity_id=entity_id, user_id=user_id, workspace_id=workspace_id,
        conversation_id=conversation_id, tasks=tasks, shared=shared,
    ))


def get_tools():
    from packages.core.ai.runtime.workspace_delegation_actions import delegate_to_agent_schema

    return [
        (WORKSPACE_AGENT_SCHEMA, _workspace_agent_handler),
        (delegate_to_agent_schema(), _delegate_to_agent_handler),
        (WORKSPACE_CREATE_TASK_SCHEMA, _workspace_create_task_handler),
        (WORKSPACE_UPDATE_TASK_RUNTIME_SCHEMA, _workspace_update_task_runtime_handler),
        (WORKSPACE_LIST_KNOWLEDGE_SCHEMA, _workspace_list_knowledge_handler),
        (WORKSPACE_CREATE_KNOWLEDGE_FOLDER_SCHEMA, _workspace_create_knowledge_folder_handler),
        (WORKSPACE_ADD_KNOWLEDGE_DOCUMENTS_SCHEMA, _workspace_add_knowledge_documents_handler),
        (WORKSPACE_REMOVE_KNOWLEDGE_DOCUMENT_SCHEMA, _workspace_remove_knowledge_document_handler),
        (WORKSPACE_UPDATE_KNOWLEDGE_POLICY_SCHEMA, _workspace_update_knowledge_policy_handler),
        (WORKSPACE_OPERATION_SCHEMA, _workspace_operation_handler),
        (WORKSPACE_RESOLVE_HITL_SCHEMA, _workspace_resolve_hitl_handler),
        (ANSWER_TASK_BLOCKER_SCHEMA, _answer_task_blocker_handler),
        (WORKSPACE_ADD_RULE_SCHEMA, _workspace_add_rule_handler),
        (WORKSPACE_REQUEST_STRATEGIST_REVIEW_SCHEMA, _workspace_request_strategist_review_handler),
    ]
