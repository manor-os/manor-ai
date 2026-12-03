"""The webhook events Manor sends, and who hears them.

The run, approval and rollout families are sent only to endpoints that name
the exact event: an endpoint with no events (which has always meant "every
event") keeps the events it had and never starts receiving these. Only names
in these families are checked when an endpoint is saved; any other name is
accepted as before. An endpoint limited to Workspaces hears only events of
those Workspaces.

Pausing a Workspace cancels its events not yet sent (a send already under
way finishes), so a receiver should reconcile from ``GET /api/v1/workflows/runs``.

``payload_fields`` lists the keys of ``data`` as the senders write them; a
legacy name with none is one the web app offers but Manor does not send today.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

logger = logging.getLogger(__name__)

NEW_FAMILY_PREFIXES = ("workflow_run.", "approval.", "delivery_rollout.")

_TASK_OUTCOME_FIELDS = [
    "task_id", "title", "workspace_id", "task_status", "engine", "error_type", "error_message",
    "prompt", "issue", "acceptance_exceptions", "unconfirmed_effects",
]
_RUN_FIELDS = [
    "run_id", "workflow_id", "binding_id", "workspace_id", "status", "trigger_source",
    "parent_run_id", "started_at", "completed_at", "error", "credits_total",
]
_APPROVAL_FIELDS = ["request_id", "workspace_id", "kind", "status", "decision", "origin_kind"]
_ROLLOUT_FIELDS = ["rollout_id", "source_workspace_id", "release_version", "wave", "status"]


def _event(description: str, payload_fields: list[str]) -> dict[str, Any]:
    return {"description": description, "payload_fields": payload_fields}


EVENT_CATALOG: dict[str, dict[str, Any]] = {
    "task.created": _event(
        "A task was created.", ["task_id", "title", "creator_id", "assignee_id", "workspace_id"],
    ),
    "task.updated": _event("A task changed.", []),
    "task.completed": _event("A task finished.", []),
    "task.succeeded": _event("A task finished successfully.", _TASK_OUTCOME_FIELDS),
    "task.deleted": _event("A task was deleted.", []),
    "task.failed": _event("A task failed.", _TASK_OUTCOME_FIELDS),
    "task.assigned": _event("A task was given to someone.", [
        "task_id", "title", "creator_id", "assignee_id", "previous_assignee_id", "assigned_by", "workspace_id",
    ]),
    "task.reassigned": _event("A task moved to someone else.", ["task_id", "old_assignee", "new_assignee"]),
    "task.moved": _event("A task moved to another stage.", ["task_id", "old_status", "new_status"]),
    "task.escalated": _event("A task was escalated.", ["task_id", "escalation_level", "action"]),
    "task.retried": _event("A task was started again.", [
        "task_id", "mode", "retry_count", "requested_by", "runtime_context_restored",
    ]),
    "task.status_changed": _event("A task's status changed.", [
        "task_id", "title", "old_status", "new_status", "creator_id", "assignee_id", "changed_by", "workspace_id",
    ]),
    "task.hitl_requested": _event("A task is waiting for a person.", [
        "task_id", "plan_id", "step_ids", "lease_id", "worker_id", "prompt", "task_status",
    ]),
    "task.hitl_reminder": _event("A task is still waiting for a person.", ["task_id"]),
    "order.created": _event("An order was placed.", ["order_id", "order_number", "title"]),
    "order.status_changed": _event(
        "An order's status changed.", ["order_id", "order_number", "old_status", "new_status"],
    ),
    "document.uploaded": _event("A file was added to Knowledge.", ["document_id", "name"]),
    "document.updated": _event("A Knowledge file changed.", []),
    "agent.executed": _event("An agent finished a piece of work.", []),
    "conversation.created": _event("A conversation started.", []),
    "user.invited": _event("Someone was invited to the account.", []),
    "user.login": _event("Someone signed in.", ["user_id", "email", "username"]),
    "workflow_run.started": _event("A Workflow run started.", _RUN_FIELDS),
    "workflow_run.completed": _event("A Workflow run finished.", _RUN_FIELDS),
    "workflow_run.failed": _event("A Workflow run failed.", _RUN_FIELDS),
    "workflow_run.cancelled": _event("A Workflow run was stopped.", _RUN_FIELDS),
    "workflow_run.paused": _event("A Workflow run paused (each pause is its own event).", _RUN_FIELDS),
    "approval.requested": _event("Something is waiting for a person's approval.", _APPROVAL_FIELDS),
    "approval.resolved": _event("An approval was answered or expired.", _APPROVAL_FIELDS),
    "delivery_rollout.wave_passed": _event(
        "A rollout wave's clients are healthy; the next wave can start.", _ROLLOUT_FIELDS,
    ),
    "delivery_rollout.paused": _event("A rollout stopped for a check.", _ROLLOUT_FIELDS),
    "delivery_rollout.completed": _event("Every client in a rollout has the release.", _ROLLOUT_FIELDS),
    "delivery_rollout.rolled_back": _event("A rollout's clients were sent the previous release.", _ROLLOUT_FIELDS),
}


def is_new_family(event_type: str) -> bool:
    return event_type.startswith(NEW_FAMILY_PREFIXES)


def unknown_event_names(names: Iterable[str]) -> list[str]:
    """New-family names an endpoint cannot subscribe to (any other name is accepted)."""
    return [name for name in names if is_new_family(name) and name not in EVENT_CATALOG]


def warn_if_unknown(event_type: str) -> None:
    if event_type not in EVENT_CATALOG and not event_type.startswith("webhook."):
        logger.warning("event type %s is not in the webhook event catalog", event_type)


def endpoint_subscribes(endpoint: Any, event_type: str, workspace_id: str | None) -> bool:
    """Whether this endpoint hears this event (delivery and "is anyone listening" share it)."""
    events = list(getattr(endpoint, "events", None) or [])
    if is_new_family(event_type):
        if event_type not in events:
            return False
    elif events and event_type not in events:
        return False
    limited = list(getattr(endpoint, "workspace_ids", None) or [])
    return not limited or (workspace_id is not None and workspace_id in limited)
