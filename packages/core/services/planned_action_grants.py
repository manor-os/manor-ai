"""``planned_action_v1``: an approved plan item authorizes exact later provider calls.

A person approves a plan once (a Workflow approval wait). For every approved
item the plan Flow creates one grant. A later executor run attaches it and may
make only the declared tool calls, on the declared account, inside the
declared window, at most ``max_calls`` times each, and only while the item's
code quality check (written by the declared QA Workflow) passed on the same
bytes. Anything else falls back to the normal approval path.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models.base import generate_ulid
from packages.core.models.workflow import WorkflowActionGrant, WorkflowProject

PLANNED_ACTION_GRANT_TYPE = "planned_action_v1"
PLANNED_ACTION_ACTION_KEY = "workspace.workflow.planned_action"
PLANNED_ACTION_MAX_TTL_SECONDS = 16 * 86400
PLANNED_ACTION_MAX_CALLS = 500
# TikTok requires a person to confirm every post; a plan approval never covers it.
PLANNED_ACTION_EXCLUDED_TOOLS = frozenset({"mcp__tiktok__post_video", "mcp__tiktok__post_photo"})
# A late scheduler tick may still publish shortly after the window closes.
_EXPIRY_GRACE = timedelta(hours=1)
# "以后直接执行": the owner lets later plans run without the weekly card.
STANDING_GRANT_TYPE = "planned_action_standing_v1"
STANDING_TTL = timedelta(days=90)
# The owner's own chat message ("做一条周末海鲜锅的视频") is consent for a small, near-term ask.
OWNER_REQUEST_MAX_AGE = timedelta(hours=24)
OWNER_REQUEST_MAX_ITEMS = 3
OWNER_REQUEST_MAX_WINDOW = timedelta(days=7)


def _aware(value: Any, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO time") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed


def normalize_planned_action_scope(scope: Any) -> dict[str, Any]:
    if not isinstance(scope, dict) or scope.get("version") != 1:
        raise ValueError("planned action scope must be version 1")
    item_project_id = str(scope.get("item_project_id") or "").strip()
    qa_workflow_id = str(scope.get("qa_workflow_id") or "").strip()
    if not item_project_id or not qa_workflow_id:
        raise ValueError("planned action scope needs item_project_id and qa_workflow_id")
    window = scope.get("window") if isinstance(scope.get("window"), dict) else {}
    not_before = _aware(window.get("not_before"), "window.not_before")
    not_after = _aware(window.get("not_after"), "window.not_after")
    if not_after <= not_before:
        raise ValueError("window.not_after must follow window.not_before")
    actions = scope.get("actions")
    if not isinstance(actions, list) or not actions:
        raise ValueError("planned action scope needs at least one action")
    normalized: list[dict[str, Any]] = []
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("each action must be an object")
        tool = str(action.get("tool") or "").strip()
        account_id = str(action.get("account_id") or "").strip()
        max_calls = action.get("max_calls")
        args_match = action.get("args_match") or {}
        if not tool.startswith("mcp__") or tool in PLANNED_ACTION_EXCLUDED_TOOLS:
            raise ValueError(f"{tool or 'tool'} cannot be planned")
        if not account_id:
            raise ValueError("each action needs the connected account_id")
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or not 1 <= max_calls <= PLANNED_ACTION_MAX_CALLS:
            raise ValueError("max_calls must be 1-500")
        if not isinstance(args_match, dict) or any(
            not isinstance(value, (str, int, float, bool)) for value in args_match.values()
        ):
            raise ValueError("args_match must map argument names to plain values")
        normalized.append({"tool": tool, "account_id": account_id, "max_calls": max_calls,
                           "args_match": dict(args_match)})
    return {
        "version": 1,
        "item_project_id": item_project_id,
        "qa_workflow_id": qa_workflow_id,
        "window": {"not_before": not_before.isoformat(), "not_after": not_after.isoformat()},
        "actions": normalized,
        "calls": [0 for _ in normalized],
    }


def match_planned_action(scope: dict[str, Any], *, tool_name: str, arguments: dict[str, Any],
                         account_id: str | None, now: datetime) -> int | None:
    """Index of the declared action this exact call is, or ``None``."""
    if not account_id or tool_name in PLANNED_ACTION_EXCLUDED_TOOLS:
        return None
    window = scope.get("window") or {}
    try:
        if not _aware(window.get("not_before"), "not_before") <= now <= _aware(window.get("not_after"), "not_after"):
            return None
    except ValueError:
        return None
    calls = scope.get("calls") or []
    for index, action in enumerate(scope.get("actions") or []):
        if action.get("tool") != tool_name or action.get("account_id") != account_id:
            continue
        if index >= len(calls) or calls[index] >= action.get("max_calls", 0):
            continue
        if any(arguments.get(key) != value for key, value in (action.get("args_match") or {}).items()):
            continue
        return index
    return None


def planned_action_item_ready(scope: dict[str, Any], state: dict[str, Any]) -> bool:
    """The item passed the declared QA Workflow on the bytes it will publish."""
    content = str(state.get("content_sha256") or "")
    return bool(
        state.get("qa_status") == "pass"
        and len(content) == 64
        and state.get("qa_checked_sha256") == content
        and state.get("qa_workflow_id") == scope.get("qa_workflow_id")
    )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _live(grant: WorkflowActionGrant | None, now: datetime) -> bool:
    return bool(grant is not None and grant.revoked_at is None and grant.consumed_at is None
                and _utc(grant.expires_at) > now)


async def create_planned_action_grant(db: AsyncSession, *, entity_id: str, workspace_id: str,
                                      workflow_run_id: str, scope: dict[str, Any], granted_by: str,
                                      consent: dict[str, Any] | None = None,
                                      now: datetime | None = None) -> WorkflowActionGrant:
    normalized = normalize_planned_action_scope(scope)
    normalized["consent"] = dict(consent or {"kind": "approval"})
    now = _utc(now or datetime.now(timezone.utc))
    not_after = datetime.fromisoformat(normalized["window"]["not_after"])
    expires_at = min(not_after + _EXPIRY_GRACE, now + timedelta(seconds=PLANNED_ACTION_MAX_TTL_SECONDS))
    if expires_at <= now:
        raise ValueError("the item's publishing window has already passed")
    grant = WorkflowActionGrant(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id,
        workflow_run_id=workflow_run_id, project_id=normalized["item_project_id"],
        action_key=PLANNED_ACTION_ACTION_KEY, grant_type=PLANNED_ACTION_GRANT_TYPE,
        scope=normalized, granted_by=granted_by, granted_at=now, expires_at=expires_at,
    )
    db.add(grant)
    await db.flush()
    return grant


async def find_planned_action_grant(db: AsyncSession, *, entity_id: str, workspace_id: str,
                                    project_id: str, granted_by: str,
                                    now: datetime | None = None) -> WorkflowActionGrant | None:
    """The newest live grant this person gave for this item, if any."""
    now = _utc(now or datetime.now(timezone.utc))
    rows = (await db.execute(
        select(WorkflowActionGrant).where(
            WorkflowActionGrant.entity_id == entity_id,
            WorkflowActionGrant.workspace_id == workspace_id,
            WorkflowActionGrant.project_id == project_id,
            WorkflowActionGrant.grant_type == PLANNED_ACTION_GRANT_TYPE,
            WorkflowActionGrant.granted_by == granted_by,
        ).order_by(WorkflowActionGrant.granted_at.desc())
    )).scalars().all()
    return next((grant for grant in rows if _live(grant, now)), None)


async def authorize_planned_action_call(db: AsyncSession, *, grant_id: str, entity_id: str, user_id: str,
                                        workspace_id: str, tool_name: str, arguments: dict[str, Any],
                                        account_id: str | None,
                                        now: datetime | None = None) -> WorkflowActionGrant | None:
    """Spend one call of the grant for this exact call, or return ``None`` (caller then asks a person)."""
    now = _utc(now or datetime.now(timezone.utc))
    grant = (await db.execute(
        select(WorkflowActionGrant).where(
            WorkflowActionGrant.id == grant_id,
            WorkflowActionGrant.entity_id == entity_id,
            WorkflowActionGrant.workspace_id == workspace_id,
            WorkflowActionGrant.granted_by == user_id,
            WorkflowActionGrant.grant_type == PLANNED_ACTION_GRANT_TYPE,
        ).with_for_update()
    )).scalar_one_or_none()
    if not _live(grant, now):
        return None
    scope = dict(grant.scope or {})
    project = await db.get(WorkflowProject, grant.project_id) if grant.project_id else None
    if (project is None or project.entity_id != entity_id or project.workspace_id != workspace_id
            or project.id != scope.get("item_project_id")
            or not planned_action_item_ready(scope, project.state if isinstance(project.state, dict) else {})):
        return None
    index = match_planned_action(scope, tool_name=tool_name, arguments=arguments,
                                 account_id=account_id, now=now)
    if index is None:
        return None
    calls = list(scope.get("calls") or [])
    calls[index] += 1
    scope["calls"] = calls
    grant.scope = scope  # reassign so the JSONB change is persisted
    if all(used >= action["max_calls"] for used, action in zip(calls, scope["actions"])):
        grant.consumed_at = now
    await db.flush()
    return grant


async def verify_owner_request_consent(db: AsyncSession, *, message_id: str, entity_id: str, workspace_id: str,
                                       user_id: str, item_count: int, latest_not_after: datetime,
                                       now: datetime | None = None) -> dict[str, str]:
    """The owner's own chat message is consent for at most 3 items within 7 days, once."""
    from packages.core.models.task import Conversation, Message

    now = _utc(now or datetime.now(timezone.utc))
    message = await db.get(Message, message_id)
    if (message is None or message.role != "user" or message.author_kind != "user"
            or (message.meta or {}).get("author_user_id") != user_id):
        raise ValueError("consent must be a message the owner wrote")
    conversation = await db.get(Conversation, message.conversation_id)
    if conversation is None or conversation.workspace_id != workspace_id or conversation.entity_id != entity_id:
        raise ValueError("consent message is not in this Workspace")
    if now - _utc(message.created_at) > OWNER_REQUEST_MAX_AGE:
        raise ValueError("consent message is older than 24 hours")
    if not 1 <= item_count <= OWNER_REQUEST_MAX_ITEMS:
        raise ValueError("one message can approve at most 3 items")
    if _utc(latest_not_after) - now > OWNER_REQUEST_MAX_WINDOW:
        raise ValueError("one message can approve publishing within 7 days only")
    used = (await db.execute(select(WorkflowActionGrant.id).where(
        WorkflowActionGrant.entity_id == entity_id,
        WorkflowActionGrant.workspace_id == workspace_id,
        WorkflowActionGrant.grant_type == PLANNED_ACTION_GRANT_TYPE,
        WorkflowActionGrant.scope["consent"]["message_id"].as_string() == message_id,
    ).limit(1))).scalar_one_or_none()
    if used is not None:
        raise ValueError("this message was already used as consent")
    return {"kind": "owner_request", "message_id": message_id}


async def create_standing_consent_grant(db: AsyncSession, *, entity_id: str, workspace_id: str, workflow_run_id: str,
                                        granted_by: str, accounts: list[str],
                                        now: datetime | None = None) -> WorkflowActionGrant:
    now = _utc(now or datetime.now(timezone.utc))
    cleaned = sorted({str(account).strip() for account in (accounts or []) if str(account or "").strip()})
    if not cleaned:
        raise ValueError("standing consent needs the connected accounts it covers")
    grant = WorkflowActionGrant(
        id=generate_ulid(), entity_id=entity_id, workspace_id=workspace_id, workflow_run_id=workflow_run_id,
        project_id=None, action_key=PLANNED_ACTION_ACTION_KEY, grant_type=STANDING_GRANT_TYPE,
        scope={"version": 1, "accounts": cleaned}, granted_by=granted_by,
        granted_at=now, expires_at=now + STANDING_TTL)
    db.add(grant)
    await db.flush()
    return grant


async def find_standing_consent(db: AsyncSession, *, entity_id: str, workspace_id: str, granted_by: str,
                                now: datetime | None = None) -> WorkflowActionGrant | None:
    now = _utc(now or datetime.now(timezone.utc))
    rows = (await db.execute(select(WorkflowActionGrant).where(
        WorkflowActionGrant.entity_id == entity_id, WorkflowActionGrant.workspace_id == workspace_id,
        WorkflowActionGrant.grant_type == STANDING_GRANT_TYPE, WorkflowActionGrant.granted_by == granted_by,
    ).order_by(WorkflowActionGrant.granted_at.desc()))).scalars().all()
    return next((grant for grant in rows
                 if grant.revoked_at is None and _utc(grant.expires_at) > now), None)
