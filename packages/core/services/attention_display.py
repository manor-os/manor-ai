"""Shared, display-only identity for a pending decision. Never an approval key."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any


def display_text(value: Any) -> str:
    if not isinstance(value, str) or "{{" in value or "}}" in value:
        return ""
    value = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value).split())
    if value.startswith(("/viewer/", "http://", "https://")):
        return ""
    if value.startswith(("{", "[")):
        try:
            json.loads(value)
        except ValueError:
            pass  # Titles such as "[Demo] My song" are plain text too.
        else:
            return ""
    if re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}|[0-9a-f-]{32,36}", value, re.IGNORECASE):
        return ""
    return value[:240]


def normalize_attention_context(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    title = display_text(value.get("subject_title"))
    if not title:
        return {}
    subtitle = display_text(value.get("subject_subtitle"))
    return {"subject_title": title, **({"subject_subtitle": subtitle} if subtitle else {})}


def _timestamp(value: Any) -> str | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        if not isinstance(parsed, datetime) or parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def attention_display_context(
    action: dict, *, requested_at: Any = None, result: Any = None,
    subject_title: Any = None, workflow_name: Any = None, started_at: Any = None,
) -> dict[str, Any]:
    """Prefer request snapshots; only use explicit object names for legacy cards."""
    result = result if isinstance(result, dict) else {}
    saved = action.get("display_context")
    saved = saved if isinstance(saved, dict) else {}
    context = (normalize_attention_context(action.get("attention_context"))
               or normalize_attention_context(saved)
               or normalize_attention_context(result.get("attention_context")))
    review = action.get("review", result.get("review"))
    review = review if isinstance(review, dict) else {}
    display = review.get("display") if isinstance(review.get("display"), dict) else {}
    # A collection's first member is never its identity.
    title = next((text for candidate in (action.get("task_title"), display.get("title"),
                                        review.get("title"), subject_title, workflow_name)
                  if (text := display_text(candidate))), "")
    label = next((text for candidate in (saved.get("action_label"), action.get("review_title"),
                                        result.get("review_title"), action.get("title"), action.get("prompt"))
                  if (text := display_text(candidate))), "")
    at = _timestamp(saved.get("requested_at")) if saved.get("time_source") == "request" else None
    at = at or _timestamp(result.get("attention_requested_at")) or _timestamp(requested_at)
    source = "request" if at else "run_start"
    at = at or _timestamp(started_at)
    return {"subject_subtitle": None, **(context or {"subject_title": title}), "action_label": label,
            "requested_at": at, "time_source": source}


async def attach_attention_display(db: Any, items: list[dict], actions: list[dict], *, entity_id: str, workspace_id: str) -> None:
    """Batch explicit, Workspace-scoped relationships; no trace loads or writes."""
    from sqlalchemy import func, select
    from packages.core.models.workflow import WorkflowRun, WorkflowProject
    from packages.core.models.hitl_request import HitlRequest
    from packages.core.models.task import Task

    run_ids = {action.get("workflow_run_id") for action in actions if action.get("workflow_run_id")}
    current = WorkflowRun.step_results[WorkflowRun.current_step_id]
    runs = {row.id: row for row in (await db.execute(select(
        WorkflowRun.id, WorkflowRun.current_step_id,
        WorkflowRun.definition_snapshot["name"].as_string().label("name"),
        WorkflowRun.trigger_data["_workflow_name"].as_string().label("trigger_name"),
        WorkflowRun.trigger_data["_workflow_runtime_context"]["workflow_project_id"].as_string().label("project_id"),
        func.jsonb_build_object(
            "attention_context", current["attention_context"],
            "attention_requested_at", current["attention_requested_at"],
            "review_title", current["review_title"],
            "review", func.jsonb_build_object("title", current["review"]["title"],
                                             "display", current["review"]["display"]),
        ).label("result"),
    ).where(WorkflowRun.id.in_(run_ids), WorkflowRun.entity_id == entity_id,
            WorkflowRun.workspace_id == workspace_id))).all()} if run_ids else {}
    project_ids = {run.project_id for run in runs.values() if run.project_id}
    projects = dict((await db.execute(select(
        WorkflowProject.id, WorkflowProject.state["display"]["title"].as_string(),
    ).where(WorkflowProject.id.in_(project_ids), WorkflowProject.entity_id == entity_id,
            WorkflowProject.workspace_id == workspace_id))).all()) if project_ids else {}
    request_ids = {item["source_id"] for item in items}
    requests = {row.id: row for row in (await db.execute(select(
        HitlRequest.id, HitlRequest.created_at, HitlRequest.context, Task.title,
    ).outerjoin(Task, (Task.id == HitlRequest.origin_task_id) & (Task.entity_id == entity_id)
                & (Task.workspace_id == workspace_id)).where(
        HitlRequest.id.in_(request_ids), HitlRequest.entity_id == entity_id,
        HitlRequest.workspace_id == workspace_id,
    ))).all()} if request_ids else {}
    for item, action in zip(items, actions):
        run = runs.get(action.get("workflow_run_id"))
        request = requests.get(item["source_id"])
        result = run.result if run and action.get("step_id") == run.current_step_id else None
        if request and isinstance(request.context, dict):
            action = {**action, "task_title": request.context.get("task_title") or action.get("task_title"),
                      "attention_context": normalize_attention_context(action.get("attention_context"))
                      or request.context.get("attention_context")}
        item["display_context"] = attention_display_context(
            action, requested_at=request.created_at if request else item.get("created_at"), result=result,
            subject_title=request.title if request else projects.get(run.project_id) if run else None,
            workflow_name=(run.trigger_name or run.name) if run else None,
        )
