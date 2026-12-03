from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
from typing import Any

from packages.core.ai.runtime.tool_context import runtime_injected_tool_context_args
from packages.core.database_runtime import release_read_transaction


_TASK_PRIORITY_LABELS = {
    "minimal": 1,
    "min": 1,
    "low": 2,
    "medium": 3,
    "normal": 3,
    "high": 4,
    "critical": 5,
    "urgent": 5,
}
_TASK_ASSIGNEE_ID_KEYS = ("assignee_id", "staff_id", "user_id")
_TASK_ASSIGNEE_EMAIL_KEYS = ("assignee_email", "staff_email", "user_email", "email")
_TASK_ASSIGNEE_NAME_KEYS = (
    "assignee_name",
    "staff_name",
    "user_name",
    "assigned_to",
    "assignee",
)
_TASK_AGENT_ID_KEYS = ("agent_id",)
_TASK_ASSIGNMENT_INPUT_KEYS = frozenset(
    (
        *_TASK_ASSIGNEE_ID_KEYS,
        *_TASK_ASSIGNEE_EMAIL_KEYS,
        *_TASK_ASSIGNEE_NAME_KEYS,
        *_TASK_AGENT_ID_KEYS,
    )
)
_TASK_SERVICE_ASSIGNMENT_KEYS = {"assignee_id", "agent_id"}
_TASK_ASSIGNMENT_ALIAS_KEYS = _TASK_ASSIGNMENT_INPUT_KEYS - _TASK_SERVICE_ASSIGNMENT_KEYS
_TASK_ASSIGNEE_REQUIRED_PARAMS = [
    "task_id",
    "assignee_id or staff_id or assignee_name or assignee_email or agent_id",
]
_TASK_UPDATE_ALLOWED_FIELDS = frozenset({
    "actual_output",
    "agent_id",
    "agent_type",
    "assignee_id",
    "category_id",
    "client_visible",
    "deadline",
    "delegate_service_keys",
    "description",
    "details",
    "estimated_hours",
    "expected_output",
    "input_contract",
    "owner_id",
    "owner_service_key",
    "owner_subscription_id",
    "parent_task_id",
    "priority",
    "required_skills",
    "sla_policy_id",
    "status",
    "task_type",
    "template_id",
    "title",
    "vendor_id",
    "visibility",
    "workspace_id",
})
_TASK_UPDATE_DETAIL_FIELDS = ("scheduled_at", "duration_minutes")
_TASK_UPDATE_CLEARABLE_FIELDS = {
    "actual_output",
    "agent_id",
    "agent_type",
    "assignee_id",
    "category_id",
    "deadline",
    "parent_task_id",
    "sla_policy_id",
    "template_id",
    "vendor_id",
}
_TASK_UPDATE_CLEAR_VALUES = {"", "clear", "none", "null", "unset"}
_TASK_UPDATE_FIELD_ALIASES = {
    "due": "deadline",
    "due_date": "deadline",
}
_TASK_CREATE_ALLOWED_FIELDS = frozenset({
    "agent_id",
    "agent_type",
    "assignee_id",
    "category_id",
    "conversation_id",
    "deadline",
    "description",
    "details",
    "delegate_service_keys",
    "duration_minutes",
    "owner_service_key",
    "owner_subscription_id",
    "priority",
    "scheduled_at",
    "task_type",
    "title",
    "workspace_id",
})
_WORKSPACE_UPDATE_ALLOWED_FIELDS = frozenset({
    "address",
    "attribute_tags",
    "category",
    "cover_image_url",
    "description",
    "identity_label",
    "kind",
    "latitude",
    "longitude",
    "name",
    "occupancy_status",
    "operating_context",
    "pms_property_id",
    "pms_unit_id",
    "primary_work",
    "property_type",
    "status",
})
_WORKSPACE_REVIEWED_UPDATE_FIELDS = frozenset({
    "operating_model", "monthly_budget_usd",
    "auto_pause_on_budget", "heartbeat_enabled", "heartbeat_cadence",
})
_CLIENT_FIELDS = frozenset({
    "address",
    "email",
    "meta",
    "name",
    "phone",
    "status",
})
_ORDER_CREATE_ALLOWED_FIELDS = frozenset({
    "amount",
    "assignee_id",
    "client_id",
    "currency",
    "description",
    "details",
    "due_date",
    "notes",
    "order_type",
    "title",
})
_ORDER_UPDATE_ALLOWED_FIELDS = frozenset({
    "amount",
    "assignee_id",
    "client_id",
    "completed_at",
    "currency",
    "description",
    "details",
    "due_date",
    "notes",
    "order_type",
    "paid_amount",
    "payment_status",
    "status",
    "title",
})
_NOTIFICATION_LIST_ALLOWED_FIELDS = frozenset({
    "limit",
    "offset",
    "unread_only",
})
_RUNTIME_MANOR_READ_CACHE_TTL_SECONDS = int(os.getenv("MANOR_TOOL_READ_CACHE_TTL_SECONDS", "900"))
_RUNTIME_MANOR_CACHE_NAMESPACE_BY_ACTION = {
    "list_documents": "documents",
    "search_documents": "documents",
    "list_workspace_artifacts": "documents",
    "list_document_folders": "documents",
    "list_document_groups": "documents",
    "list_staff": "staff",
    "list_integrations": "integrations",
    "list_ready_integrations": "integrations",
}

@dataclass(frozen=True)
class _TaskAssignmentInput:
    assignee_id: str = ""
    agent_id: str = ""
    email: str = ""
    name: str = ""

    @property
    def search_text(self) -> str:
        return self.email or self.name or self.assignee_id


def _normalize_task_priority(value: Any, default: int = 3) -> int:
    if isinstance(value, str):
        mapped = _TASK_PRIORITY_LABELS.get(value.strip().lower())
        if mapped is not None:
            return mapped
    try:
        return max(1, min(int(value), 5))
    except (TypeError, ValueError):
        return default


def _clean_param_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _category_lookup_to_task_type(value: Any) -> str | None:
    text = _clean_param_text(value)
    if not text:
        return None
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return slug or None


def _first_text(params: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = _clean_param_text(params.get(key))
        if value:
            return value
    return ""


def _looks_like_local_id(value: str) -> bool:
    return len(value) == 26 and all(ch.isalnum() and ch.upper() == ch for ch in value)


def _runtime_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _runtime_string_list(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, (list, tuple, set, frozenset)):
        return []
    return [str(item).strip() for item in values if str(item).strip()]


def _runtime_bounded_int(value: Any, default: int, maximum: int, minimum: int = 0) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _runtime_filter_params(
    params: Mapping[str, Any] | None,
    allowed_fields: frozenset[str],
    *,
    keep_empty: bool = False,
) -> dict[str, Any]:
    filtered: dict[str, Any] = {}
    for key, value in dict(params or {}).items():
        if key not in allowed_fields:
            continue
        if not keep_empty and value in (None, "", [], ()):
            continue
        filtered[key] = value
    return filtered


def _runtime_task_datetime_iso(value: Any) -> str | None:
    return value.isoformat() if value else None


async def _runtime_manor_read_cache_key(
    entity_id: str,
    action: str,
    params: Mapping[str, Any],
) -> str:
    from packages.core.services.tool_cache_version import get_tool_cache_version

    namespace = _RUNTIME_MANOR_CACHE_NAMESPACE_BY_ACTION.get(action, action)
    version = await get_tool_cache_version(entity_id, namespace)
    raw = json.dumps(params or {}, sort_keys=True, default=str, ensure_ascii=False)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    return f"tool:manor:{entity_id}:v{version}:{action}:{digest}"


async def _runtime_manor_get_cached_read(
    entity_id: str,
    action: str,
    params: Mapping[str, Any],
) -> str | None:
    try:
        from packages.core.cache import cache

        cached = await cache.get(await _runtime_manor_read_cache_key(entity_id, action, params))
        return cached if isinstance(cached, str) else None
    except Exception:
        return None


async def _runtime_manor_set_cached_read(
    entity_id: str,
    action: str,
    params: Mapping[str, Any],
    result: str,
) -> None:
    if _RUNTIME_MANOR_READ_CACHE_TTL_SECONDS <= 0:
        return
    try:
        from packages.core.cache import cache

        await cache.set(
            await _runtime_manor_read_cache_key(entity_id, action, params),
            result,
            ttl=_RUNTIME_MANOR_READ_CACHE_TTL_SECONDS,
        )
    except Exception:
        return


async def _runtime_manor_invalidate_read_cache(entity_id: str, *actions: str) -> None:
    try:
        from packages.core.services.tool_cache_version import bump_tool_cache_version

        namespaces = {
            _RUNTIME_MANOR_CACHE_NAMESPACE_BY_ACTION.get(action, action)
            for action in actions
        }
        await bump_tool_cache_version(entity_id, *sorted(namespaces))
    except Exception:
        return


def _runtime_want_details(params: Mapping[str, Any]) -> bool:
    return str(params.get("detail") or params.get("details") or "summary").lower() in {
        "details", "detail", "full", "true", "1",
    }


def _runtime_staff_summary(
    staff: Any,
    *,
    details: bool = False,
    include_assignment: bool = False,
) -> dict[str, Any]:
    assignment_id = getattr(staff, "user_id", None) or staff.id
    data = {
        "id": staff.id,
        "name": staff.name,
        "email": staff.email,
        "kind": getattr(staff, "kind", None),
        "title": staff.title,
        "status": staff.status,
    }
    if include_assignment:
        data.update({
            "staff_id": staff.id,
            "user_id": getattr(staff, "user_id", None),
            "assignment_id": assignment_id,
        })
    if details:
        meta = getattr(staff, "meta", None) or {}
        data.update({
            "company_name": getattr(staff, "company_name", None),
            "role_id": staff.role_id,
            "department": meta.get("department"),
            "role": meta.get("role"),
        })
    return data


def _runtime_doc_summary(doc: Any, *, details: bool = False) -> dict[str, Any]:
    from packages.core.ai.runtime.document_actions import runtime_document_to_dict

    return runtime_document_to_dict(
        doc,
        detail="details" if details else "summary",
    )


def _runtime_folder_rel_path(folder: Any, folder_by_id: Mapping[str, Any]) -> str:
    parts: list[str] = []
    current = folder
    seen: set[str] = set()
    while current and getattr(current, "id", None) not in seen:
        seen.add(current.id)
        parts.append(current.name)
        current = folder_by_id.get(current.parent_id) if current.parent_id else None
    return "/".join(reversed(parts))


def _runtime_folder_summary(
    folder: Any,
    *,
    folder_by_id: Mapping[str, Any] | None = None,
    document_count: int = 0,
) -> dict[str, Any]:
    data = {
        "id": folder.id,
        "name": folder.name,
        "parent_id": folder.parent_id,
        "document_count": document_count,
        "created_at": folder.created_at.isoformat() if getattr(folder, "created_at", None) else None,
    }
    if folder_by_id is not None:
        data["path"] = _runtime_folder_rel_path(folder, folder_by_id)
    return data


async def _runtime_load_document_folders(
    db: Any,
    entity_id: str,
) -> tuple[list[Any], dict[str, Any]]:
    from sqlalchemy import select

    from packages.core.models.document import DocumentFolder

    result = await db.execute(
        select(DocumentFolder).where(DocumentFolder.entity_id == entity_id)
    )
    folders = list(result.scalars().all())
    return folders, {folder.id: folder for folder in folders}


def _runtime_folder_subtree_ids(folders: list[Any], folder_id: str) -> set[str]:
    child_ids_by_parent: dict[str | None, list[str]] = {}
    for folder in folders:
        child_ids_by_parent.setdefault(folder.parent_id, []).append(folder.id)
    subtree: set[str] = set()
    stack = [folder_id]
    while stack:
        current_id = stack.pop()
        if current_id in subtree:
            continue
        subtree.add(current_id)
        stack.extend(child_ids_by_parent.get(current_id, []))
    return subtree


async def _runtime_validate_document_folder_position(
    db: Any,
    entity_id: str,
    *,
    name: str,
    parent_id: str | None = None,
    owner_id: str | None = None,
    folder_id: str | None = None,
) -> tuple[str, list[Any], dict[str, Any]]:
    from packages.core.services.knowledge_visibility import is_user_visible_folder_path

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Folder name is required")
    if "/" in clean_name or "\\" in clean_name:
        raise ValueError("Folder name cannot contain path separators")

    folders, folder_by_id = await _runtime_load_document_folders(db, entity_id)
    if parent_id in ("", "root"):
        parent_id = None
    if parent_id and parent_id not in folder_by_id:
        raise LookupError("Parent folder not found")

    if folder_id:
        if parent_id == folder_id:
            raise ValueError("Cannot move a folder into itself")
        current = folder_by_id.get(parent_id) if parent_id else None
        while current:
            if current.id == folder_id:
                raise ValueError("Cannot move a folder into its own child")
            current = folder_by_id.get(current.parent_id) if current.parent_id else None

    parent = folder_by_id.get(parent_id) if parent_id else None
    parent_parts = _runtime_folder_rel_path(parent, folder_by_id).split("/") if parent else []
    candidate_path = "/".join([part for part in [*parent_parts, clean_name] if part])
    if not is_user_visible_folder_path(candidate_path):
        raise ValueError("Cannot use hidden/system folder path")

    duplicate = next(
        (
            folder for folder in folders
            if folder.parent_id == parent_id
            and folder.name == clean_name
            and folder.owner_id == owner_id
            and folder.id != folder_id
        ),
        None,
    )
    if duplicate:
        raise FileExistsError("A folder with that name already exists here")
    return clean_name, folders, folder_by_id


def _runtime_split_document_folder_path(name: str) -> list[str]:
    return [
        part.strip()
        for part in str(name or "").replace("\\", "/").split("/")
        if part.strip()
    ]


async def _runtime_user_can_manage_folder(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None,
    folder: Any,
    capabilities: set[str],
) -> bool:
    """Authorize a user-scoped Runtime Manor folder mutation."""
    if not user_id:
        return True
    from packages.core.services.document_access import DocumentAccessContext

    access = await DocumentAccessContext.load(
        db,
        entity_id=entity_id,
        user_id=user_id,
        folder_ids={str(folder.id)},
    )
    if not await access.folder_path_readable(db, str(folder.id)):
        return False
    if access.can_manage_all_documents or folder.owner_id == user_id:
        return True
    return bool(access.folder_capabilities(str(folder.id)).intersection(capabilities))


async def _runtime_user_can_read_workspace(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None,
    workspace_id: str,
    runtime_workspace_id: str | None = None,
) -> bool:
    if not user_id:
        return bool(
            runtime_workspace_id
            and str(workspace_id) == str(runtime_workspace_id)
        )
    from packages.core.permissions import resolve_effective_user_role_name
    from packages.core.services.workspace_access import user_can_read_workspace_id

    role = await resolve_effective_user_role_name(
        db, user_id=user_id, entity_id=entity_id,
    )

    return await user_can_read_workspace_id(
        db,
        workspace_id=workspace_id,
        entity_id=entity_id,
        user_id=user_id,
        role=role,
    )


async def _runtime_create_document_folder_path(
    db: Any,
    entity_id: str,
    *,
    name: str,
    parent_id: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    from packages.core.models.base import generate_ulid
    from packages.core.models.document import DocumentFolder

    parts = _runtime_split_document_folder_path(name)
    if not parts:
        raise ValueError("Folder name is required")
    if parent_id in ("", "root"):
        parent_id = None

    created_folders: list[Any] = []
    current_parent_id = parent_id
    leaf = None
    folder_by_id: dict[str, Any] = {}

    for part in parts:
        folders, folder_by_id = await _runtime_load_document_folders(db, entity_id)
        parent = folder_by_id.get(current_parent_id) if current_parent_id else None
        if parent is not None and not await _runtime_user_can_manage_folder(
            db,
            entity_id=entity_id,
            user_id=user_id,
            folder=parent,
            capabilities={"upload_to", "edit"},
        ):
            raise LookupError("Parent folder not found or is not writable")
        existing = next(
            (
                folder for folder in folders
                if folder.parent_id == current_parent_id
                and folder.name == part
                and folder.owner_id == user_id
            ),
            None,
        )
        if existing:
            if user_id:
                from packages.core.services.document_access import user_can_read_folder_path

                if not await user_can_read_folder_path(
                    db,
                    entity_id=entity_id,
                    folder_id=existing.id,
                    user_id=user_id,
                    role=None,
                ):
                    raise LookupError("Folder already exists but is not available")
            leaf = existing
            current_parent_id = existing.id
            continue

        clean_name, _folders, folder_by_id = await _runtime_validate_document_folder_position(
            db,
            entity_id,
            name=part,
            parent_id=current_parent_id,
            owner_id=user_id,
        )
        folder = DocumentFolder(
            id=generate_ulid(),
            entity_id=entity_id,
            name=clean_name,
            parent_id=current_parent_id,
            owner_id=user_id,
            visibility="private",
        )
        db.add(folder)
        await db.flush()
        created_folders.append(folder)
        leaf = folder
        current_parent_id = folder.id

    await db.commit()
    folders, folder_by_id = await _runtime_load_document_folders(db, entity_id)
    if leaf is None:
        raise ValueError("Folder name is required")
    leaf = folder_by_id.get(leaf.id, leaf)
    return {
        "created": bool(created_folders),
        "existing": not bool(created_folders),
        "folder": _runtime_folder_summary(leaf, folder_by_id=folder_by_id),
        "created_folders": [
            _runtime_folder_summary(folder_by_id.get(folder.id, folder), folder_by_id=folder_by_id)
            for folder in created_folders
        ],
    }


def _task_assignment_input(params: Mapping[str, Any]) -> _TaskAssignmentInput:
    assignee_id = _first_text(params, *_TASK_ASSIGNEE_ID_KEYS)
    agent_id = _first_text(params, *_TASK_AGENT_ID_KEYS)
    email = _first_text(params, *_TASK_ASSIGNEE_EMAIL_KEYS)
    name = _first_text(params, *_TASK_ASSIGNEE_NAME_KEYS)

    if assignee_id and not _looks_like_local_id(assignee_id):
        if "@" in assignee_id and not email:
            email = assignee_id
        elif not name:
            name = assignee_id

    return _TaskAssignmentInput(
        assignee_id=assignee_id,
        agent_id=agent_id,
        email=email,
        name=name,
    )


def _has_task_assignment_input(params: Mapping[str, Any]) -> bool:
    return any(_clean_param_text(params.get(key)) for key in _TASK_ASSIGNMENT_INPUT_KEYS)


async def _collaborator_acting(db: Any, entity_id: str, user_id: str | None) -> bool:
    """Whether an external collaborator acts in this call: the run's user, or one steering it."""
    from packages.core.services.collaborator_steering import collaborators_acting_now
    from packages.core.services.runtime_authorization.collaborator import is_runtime_collaborator

    if collaborators_acting_now(entity_id):
        return True
    return bool(user_id) and await is_runtime_collaborator(str(user_id), entity_id, db=db)


async def collaborator_assignee_error(
    db: Any, entity_id: str, workspace_id: str | None, assignee_id: str | None, *, user_id: str | None,
) -> dict[str, Any] | None:
    """A collaborator assigns a Task only to a person seated in its Workspace."""
    if not assignee_id or not await _collaborator_acting(db, entity_id, user_id):
        return None
    _fields, _info, error = await _resolve_task_assignment(
        db, entity_id, {"assignee_id": assignee_id}, workspace_id=workspace_id, collaborator=True,
    )
    return error


async def _workspace_assignment_error(
    db: Any, entity_id: str, workspace_id: str | None, agent_id: str | None,
) -> dict[str, Any] | None:
    """A Workspace Task runs only through an Agent subscribed to that Workspace."""
    from packages.core.services.task_service import ensure_workspace_agent_assignment

    try:
        await ensure_workspace_agent_assignment(db, entity_id=entity_id, workspace_id=workspace_id, agent_id=agent_id)
    except ValueError as exc:
        return {"error": "agent_not_in_workspace", "message": str(exc), "agent_id": agent_id}
    return None


async def _resolve_task_assignment(
    db: Any,
    entity_id: str,
    params: Mapping[str, Any],
    *,
    workspace_id: str | None = None,
    collaborator: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Resolve an assignee by id, email or name.

    For an external collaborator (``collaborator``) only the Task's Workspace
    is searched: its seated people and its Agents. Other people's emails are
    never returned to them.
    """
    from sqlalchemy import and_, or_, select

    from packages.core.constants.agents import (
        MANOR_AGENT_ID,
        MANOR_AGENT_NAME,
        MANOR_AGENT_TYPE,
        is_master_agent,
    )
    from packages.core.models.staff import Staff
    from packages.core.models.user import User
    from packages.core.models.workspace import Agent, WorkspaceStaff

    lookup = _task_assignment_input(params)
    if not (lookup.agent_id or lookup.search_text):
        return {}, {}, None

    if lookup.agent_id and is_master_agent(lookup.agent_id, params.get("agent_type")):
        return (
            {"assignee_id": None, "agent_id": MANOR_AGENT_ID, "agent_type": MANOR_AGENT_TYPE},
            {"assignee_type": "manor_agent", "assignee_name": MANOR_AGENT_NAME},
            None,
        )

    if lookup.search_text and is_master_agent(lookup.search_text, params.get("agent_type")):
        return (
            {"assignee_id": None, "agent_id": MANOR_AGENT_ID, "agent_type": MANOR_AGENT_TYPE},
            {"assignee_type": "manor_agent", "assignee_name": MANOR_AGENT_NAME},
            None,
        )

    not_found = {
        "error": "assignee_not_found",
        "message": (
            "Could not resolve the assignee. Use list_staff/list_agents, "
            "then pass assignee_id, staff_id, user_id, agent_id, assignee_email, or assignee_name."
        ),
        "lookup": lookup.search_text,
    }
    # The collaborator's reach: the Workspace's Agents (its own and subscribed)
    # and the people seated in it. ``None`` for anyone else.
    workspace_agents = None
    if collaborator:
        if not workspace_id:
            return {}, {}, not_found
        from packages.core.models.workspace import AgentSubscription

        workspace_agents = select(AgentSubscription.agent_id).where(
            AgentSubscription.entity_id == entity_id,
            AgentSubscription.workspace_id == workspace_id,
            AgentSubscription.status == "active",
        ).union(select(Agent.id).where(Agent.entity_id == entity_id, Agent.workspace_id == workspace_id))

    def agent_scope():
        return () if workspace_agents is None else (Agent.id.in_(workspace_agents),)

    if lookup.agent_id:
        result = await db.execute(
            select(Agent).where(
                Agent.id == lookup.agent_id,
                Agent.deleted_at.is_(None),
                or_(
                    Agent.entity_id == entity_id,
                    and_(Agent.entity_id.is_(None), Agent.is_public.is_(True)),
                ),
                *agent_scope(),
            )
        )
        agent = result.scalar_one_or_none()
        if agent:
            return (
                {"assignee_id": None, "agent_id": agent.id, "agent_type": "agent"},
                {"assignee_type": "agent", "assignee_name": agent.name, "agent_id": agent.id},
                None,
            )
        return {}, {}, {"error": "agent_not_found", "agent_id": lookup.agent_id}

    workspace_staff_ids: set[str] = set()
    workspace_user_ids: set[str] = set()
    if workspace_id:
        rows = (await db.execute(
            select(WorkspaceStaff.staff_id, WorkspaceStaff.user_id).where(
                WorkspaceStaff.workspace_id == workspace_id,
                WorkspaceStaff.status == "active",
            )
        )).all()
        workspace_staff_ids = {row.staff_id for row in rows if row.staff_id}
        workspace_user_ids = {row.user_id for row in rows if row.user_id}

    async def _staff_candidates() -> list[Any]:
        clauses = []
        if lookup.assignee_id:
            clauses.extend([
                Staff.id == lookup.assignee_id,
                Staff.user_id == lookup.assignee_id,
            ])
        if lookup.email:
            clauses.append(Staff.email.ilike(lookup.email))
        if lookup.name:
            pattern = f"%{lookup.name}%"
            clauses.extend([Staff.name.ilike(pattern), Staff.email.ilike(pattern)])
        if not clauses:
            return []
        seated = (
            (or_(Staff.id.in_(workspace_staff_ids), Staff.user_id.in_(workspace_user_ids)),)
            if collaborator else ()
        )
        result = await db.execute(
            select(Staff).where(
                Staff.entity_id == entity_id,
                Staff.deleted_at.is_(None),
                or_(*clauses),
                *seated,
            )
        )
        candidates = list(result.scalars().all())
        if workspace_staff_ids or workspace_user_ids:
            candidates.sort(
                key=lambda s: 0
                if (s.id in workspace_staff_ids or getattr(s, "user_id", None) in workspace_user_ids)
                else 1
            )
        return candidates

    staff_candidates = await _staff_candidates()
    if staff_candidates:
        staff = staff_candidates[0]
        assignment_id = staff.user_id or staff.id
        return (
            {"assignee_id": assignment_id, "agent_id": None, "agent_type": None},
            {
                "assignee_type": "staff",
                "assignee_id": assignment_id,
                "staff_id": staff.id,
                "assignee_name": staff.name,
                **({} if collaborator else {"assignee_email": staff.email}),
            },
            None,
        )

    user_clauses = []
    if lookup.assignee_id:
        user_clauses.extend([
            User.id == lookup.assignee_id,
            User.entity_id == lookup.assignee_id,
        ])
    if lookup.email:
        user_clauses.append(User.email.ilike(lookup.email))
    if lookup.name:
        pattern = f"%{lookup.name}%"
        user_clauses.extend([
            User.display_name.ilike(pattern),
            User.email.ilike(pattern),
        ])
    if user_clauses:
        result = await db.execute(
            select(User).where(
                User.id.in_(workspace_user_ids) if collaborator else User.entity_id == entity_id,
                User.deleted_at.is_(None),
                or_(*user_clauses),
            )
        )
        users = list(result.scalars().all())
        if workspace_user_ids:
            users.sort(key=lambda u: 0 if u.id in workspace_user_ids else 1)
        if users:
            user = users[0]
            return (
                {"assignee_id": user.id, "agent_id": None, "agent_type": None},
                {
                    "assignee_type": "user",
                    "assignee_id": user.id,
                    "assignee_name": user.display_name or (None if collaborator else user.email),
                    **({} if collaborator else {"assignee_email": user.email}),
                },
                None,
            )

    if lookup.name:
        pattern = f"%{lookup.name}%"
        result = await db.execute(
            select(Agent).where(
                Agent.deleted_at.is_(None),
                or_(
                    Agent.entity_id == entity_id,
                    and_(Agent.entity_id.is_(None), Agent.is_public.is_(True)),
                ),
                or_(Agent.name.ilike(pattern), Agent.slug.ilike(pattern)),
                *agent_scope(),
            )
        )
        agent = result.scalars().first()
        if agent:
            return (
                {"assignee_id": None, "agent_id": agent.id, "agent_type": "agent"},
                {"assignee_type": "agent", "assignee_name": agent.name, "agent_id": agent.id},
                None,
            )

    if lookup.assignee_id and not lookup.email and not lookup.name and not collaborator:
        return (
            {"assignee_id": lookup.assignee_id, "agent_id": None, "agent_type": None},
            {"assignee_type": "unknown_id", "assignee_id": lookup.assignee_id},
            None,
        )

    return {}, {}, not_found


def _remove_task_assignment_aliases(params: dict[str, Any]) -> None:
    for key in _TASK_ASSIGNMENT_ALIAS_KEYS:
        params.pop(key, None)


def _is_task_update_clear_value(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in _TASK_UPDATE_CLEAR_VALUES


def _merge_task_details_for_update(existing_details: Any, detail_patch: Any) -> dict[str, Any]:
    from packages.core.services.task_execution_origin import TASK_EXECUTION_ORIGIN_KEYS

    merged = dict(existing_details or {})
    if detail_patch is None:
        return merged
    if not isinstance(detail_patch, dict):
        raise ValueError("details must be an object")
    merged.update({key: value for key, value in detail_patch.items() if key not in TASK_EXECUTION_ORIGIN_KEYS})
    return merged


async def _resolve_task_category_update(
    db: Any,
    entity_id: str,
    params: dict[str, Any],
) -> tuple[bool, str | None, dict[str, Any] | None]:
    from sqlalchemy import func, select

    from packages.core.models.task import TaskCategory

    source_key = None
    raw_value = None
    for key in ("category_id", "category_name", "category"):
        if key in params:
            source_key = key
            raw_value = params.pop(key)
            break

    params.pop("category_name", None)
    params.pop("category", None)

    if source_key is None:
        return False, None, None

    value = _clean_param_text(raw_value)
    if not value or _is_task_update_clear_value(raw_value):
        return True, None, None

    category = None
    if _looks_like_local_id(value):
        category = (await db.execute(
            select(TaskCategory).where(
                TaskCategory.entity_id == entity_id,
                TaskCategory.id == value,
            )
        )).scalar_one_or_none()
    if category is None:
        category = (await db.execute(
            select(TaskCategory).where(
                TaskCategory.entity_id == entity_id,
                func.lower(TaskCategory.name) == value.lower(),
            ).order_by(TaskCategory.sort_order, TaskCategory.name)
        )).scalars().first()

    if not category:
        return True, None, {
            "error": "category_not_found",
            "message": "Could not resolve task category. Use list_task_categories, then pass category_id or category_name.",
            "lookup": value,
        }
    return True, category.id, None


async def _prepare_task_update_fields(
    db: Any,
    entity_id: str,
    params: Mapping[str, Any],
    existing_task: Any,
    *,
    workspace_id: str | None = None,
    collaborator: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    update_params = dict(params)
    update_params.pop("task_id", None)

    for alias, canonical in _TASK_UPDATE_FIELD_ALIASES.items():
        if alias in update_params and canonical not in update_params:
            update_params[canonical] = update_params.pop(alias)

    category_present, category_id, category_error = await _resolve_task_category_update(
        db,
        entity_id,
        update_params,
    )
    if category_error:
        return {}, {}, category_error
    if category_present:
        update_params["category_id"] = category_id

    task_workspace_id = update_params.get("workspace_id") or existing_task.workspace_id or workspace_id
    assignment_fields, assignment_info, assignment_error = await _resolve_task_assignment(
        db,
        entity_id,
        update_params,
        workspace_id=task_workspace_id,
        collaborator=collaborator,
    )
    if assignment_error and _has_task_assignment_input(update_params):
        return {}, {}, assignment_error
    if assignment_fields:
        if error := await _workspace_assignment_error(
            db, entity_id, update_params.get("workspace_id") or existing_task.workspace_id,
            assignment_fields.get("agent_id"),
        ):
            return {}, {}, error
        update_params.update(assignment_fields)
    _remove_task_assignment_aliases(update_params)

    details_patch_present = "details" in update_params or any(
        key in update_params for key in _TASK_UPDATE_DETAIL_FIELDS
    )
    if details_patch_present:
        try:
            details = _merge_task_details_for_update(
                existing_task.details,
                update_params.pop("details", None),
            )
        except ValueError as exc:
            return {}, {}, {"error": "invalid_details", "message": str(exc)}
        for key in _TASK_UPDATE_DETAIL_FIELDS:
            if key in update_params:
                value = update_params.pop(key)
                details[key] = None if _is_task_update_clear_value(value) else value
        update_params["details"] = details

    if "priority" in update_params:
        update_params["priority"] = _normalize_task_priority(update_params.get("priority"))

    update_fields: dict[str, Any] = {}
    ignored_fields: list[str] = []
    for key, value in update_params.items():
        if key not in _TASK_UPDATE_ALLOWED_FIELDS:
            ignored_fields.append(key)
            continue
        if key in _TASK_UPDATE_CLEARABLE_FIELDS and _is_task_update_clear_value(value):
            value = None
        update_fields[key] = value

    if not update_fields:
        return {}, {}, {
            "error": "no_update_fields",
            "message": "No supported task fields were provided for update_task.",
            "supported_fields": sorted(
                _TASK_UPDATE_ALLOWED_FIELDS | {"category", "category_name", *_TASK_UPDATE_DETAIL_FIELDS},
            ),
            "ignored_fields": sorted(ignored_fields),
        }

    info: dict[str, Any] = {
        "updated_fields": sorted(update_fields.keys()),
    }
    if ignored_fields:
        info["ignored_fields"] = sorted(ignored_fields)
    if assignment_info:
        info.update(assignment_info)
    return update_fields, info, None


def runtime_manor_action_params_with_context(
    params: Mapping[str, Any] | None,
    *,
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    task_id: str = "",
) -> dict[str, Any]:
    """Return Manor action params enriched with Runtime tool context."""

    next_params = dict(params or {})
    for key, value in runtime_injected_tool_context_args(
        user_id=user_id,
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        task_id=task_id,
    ).items():
        if value not in (None, "", [], ()):
            next_params.setdefault(key, value)
    return next_params


async def runtime_manor_list_tasks(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """List tasks via the Runtime Manor task boundary."""

    from packages.core.services.task_service import list_tasks
    from packages.core.services.workspace_access import readable_workspace_ids_for_user

    if not user_id and not workspace_id:
        return json.dumps({"error": "user or Workspace context is required"})

    raw_params = dict(params or {})
    assignee_email = (
        raw_params.pop("assignee_email", None)
        or raw_params.pop("staff_email", None)
    )
    if assignee_email and not raw_params.get("assignee_id"):
        from sqlalchemy import select

        from packages.core.models.staff import Staff

        staff = (await db.execute(
            select(Staff).where(
                Staff.entity_id == entity_id,
                Staff.email.ilike(str(assignee_email)),
                Staff.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not staff:
            return json.dumps({
                "total": 0,
                "tasks": [],
                "reason": "assignee email not found",
            }, default=str)
        raw_params["assignee_id"] = staff.id
    hours = raw_params.pop("completed_last_hours", None)
    if hours and not raw_params.get("completed_after"):
        raw_params["completed_after"] = (
            datetime.now(timezone.utc) - timedelta(hours=float(hours))
        ).isoformat()

    allowed_filters = {
        "query",
        "status",
        "statuses",
        "workspace_id",
        "workspace_ids",
        "category_id",
        "category_ids",
        "assignee_id",
        "assignee_ids",
        "task_type",
        "task_types",
        "priority",
        "priorities",
        "priority_min",
        "priority_max",
        "created_after",
        "created_before",
        "updated_after",
        "updated_before",
        "completed_after",
        "completed_before",
        "deadline_after",
        "deadline_before",
        "parent_task_id",
        "include_automations",
    }
    service_params = {
        key: value
        for key, value in raw_params.items()
        if key in allowed_filters and value not in (None, "", [], ())
    }
    try:
        limit = max(1, min(int(raw_params.get("limit") or 50), 100))
        offset = max(0, int(raw_params.get("offset") or 0))
    except (TypeError, ValueError):
        return json.dumps({
            "error": "invalid_task_filters",
            "message": "limit and offset must be integers",
        })
    service_params.update({"limit": limit, "offset": offset})
    service_params["readable_workspace_ids"] = (
        await readable_workspace_ids_for_user(
            db,
            entity_id=entity_id,
            user_id=user_id,
            role=None,
        )
        if user_id
        else {str(workspace_id)}
    )

    try:
        tasks, total = await list_tasks(db, entity_id, **service_params)
    except (TypeError, ValueError) as exc:
        return json.dumps({
            "error": "invalid_task_filters",
            "message": str(exc),
        })
    next_offset = offset + len(tasks)
    has_more = next_offset < total
    return json.dumps({
        "total": total,
        "count": len(tasks),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": next_offset if has_more else None,
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "status": t.status,
                "priority": t.priority,
                "assignee_id": t.assignee_id,
                "workspace_id": t.workspace_id,
                "completed_at": _runtime_task_datetime_iso(t.completed_at),
                "created_at": _runtime_task_datetime_iso(t.created_at),
                "updated_at": _runtime_task_datetime_iso(t.updated_at),
                "description": (t.description or "")[:500],
            }
            for t in tasks
        ],
    }, default=str)


async def runtime_manor_get_task_details(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get task details via the Runtime Manor task boundary."""

    from packages.core.services.task_service import get_task

    task = await get_task(db, (params or {}).get("task_id", ""), entity_id)
    if not task:
        return json.dumps({"error": "Task not found"})
    task_workspace_id = str(getattr(task, "workspace_id", "") or "")
    if task_workspace_id:
        if user_id:
            from packages.core.services.workspace_access import user_can_read_workspace_id

            can_read = await user_can_read_workspace_id(
                db,
                workspace_id=task_workspace_id,
                entity_id=entity_id,
                user_id=user_id,
                role=None,
            )
        else:
            can_read = task_workspace_id == str(workspace_id or "")
        if not can_read:
            return json.dumps({"error": "Task not found"})
    elif not user_id:
        return json.dumps({"error": "Task not found"})
    return json.dumps({
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "description": task.description,
        "assignee_id": task.assignee_id,
        "workspace_id": task.workspace_id,
        "started_at": _runtime_task_datetime_iso(task.started_at),
        "completed_at": _runtime_task_datetime_iso(task.completed_at),
        "created_at": _runtime_task_datetime_iso(task.created_at),
        "updated_at": _runtime_task_datetime_iso(task.updated_at),
        "actual_output": task.actual_output,
    }, default=str)


async def runtime_manor_list_task_categories(db: Any, *, entity_id: str) -> str:
    """List task categories via the Runtime Manor task boundary."""

    from packages.core.services.task_service import list_categories

    categories = await list_categories(db, entity_id)
    return json.dumps({
        "total": len(categories),
        "categories": [
            {
                "id": category.id,
                "name": category.name,
                "icon": category.icon,
                "color": category.color,
                "sort_order": category.sort_order,
            }
            for category in categories
        ],
        "assignment_hint": "Pass category_id, category_name, or category to update_task/create_task.",
    }, default=str)


async def runtime_manor_create_task(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    workspace_id: str = "",
    user_id: str | None = None,
    actor_agent_id: str | None = None,
    runtime_tool_kwargs: dict[str, Any] | None = None,
) -> str:
    """Create a task via the Runtime Manor task boundary."""

    from packages.core.services.task_service import create_task

    create_params = dict(params or {})
    if "priority" in create_params:
        create_params["priority"] = _normalize_task_priority(create_params.get("priority"))
    category_warning = None
    category_present, category_id, category_error = await _resolve_task_category_update(
        db,
        entity_id,
        create_params,
    )
    if category_error:
        category_warning = category_error
        if not create_params.get("task_type"):
            create_params["task_type"] = (
                _category_lookup_to_task_type(category_error.get("lookup"))
                or "general"
            )
    if category_present:
        create_params["category_id"] = category_id
    assignment_fields, assignment_info, assignment_error = await _resolve_task_assignment(
        db,
        entity_id,
        create_params,
        workspace_id=create_params.get("workspace_id") or workspace_id,
        collaborator=await _collaborator_acting(db, entity_id, user_id),
    )
    if assignment_error and _has_task_assignment_input(create_params):
        return json.dumps(assignment_error, default=str)
    if assignment_fields:
        if error := await _workspace_assignment_error(
            db, entity_id, create_params.get("workspace_id"), assignment_fields.get("agent_id"),
        ):
            return json.dumps(error, default=str)
        create_params.update(assignment_fields)
    _remove_task_assignment_aliases(create_params)
    create_params = _runtime_filter_params(create_params, _TASK_CREATE_ALLOWED_FIELDS)
    from packages.core.services.task_execution_origin import (
        TASK_EXECUTION_ORIGIN_KEYS,
        record_manual_task_execution,
    )

    if isinstance(create_params.get("details"), dict):
        create_params["details"] = {
            key: value for key, value in create_params["details"].items()
            if key not in TASK_EXECUTION_ORIGIN_KEYS
        }
    from packages.core.ai.runtime.tool_context import runtime_tool_call_context_from_kwargs

    if source_conversation := runtime_tool_call_context_from_kwargs(runtime_tool_kwargs or {}).conversation_id:
        # Host provenance, as on every chat path that creates a Task: the
        # drafting chat, which lets a later start find this Task.
        create_params["conversation_id"] = source_conversation
    if create_params.get("task_type") == "interactive":
        # The injected conversation is the request's source chat, not the
        # Task-owned session Conversation created on the first Task turn.
        create_params["conversation_id"] = None
    from packages.core.ai.runtime.execution_origin import (
        runtime_origin_task_id,
        runtime_tool_is_user_requested,
    )

    task = await create_task(
        db,
        entity_id,
        **create_params,
        creator_id=user_id,
        creator_agent_id=actor_agent_id,
        # Created from inside a Task run: link it to that Task (provenance).
        origin_task_id=runtime_origin_task_id(runtime_tool_kwargs, entity_id=entity_id),
    )
    if user_id and await runtime_tool_is_user_requested(
        db, entity_id=entity_id, workspace_id=task.workspace_id, kwargs=runtime_tool_kwargs or {},
    ):
        record_manual_task_execution(task, user_id=user_id, action="runtime_task_create")
    else:
        task.details = {**(task.details or {}), "automation_origin": {"source": "runtime_task_tool"}}
    await db.commit()
    result = {
        "id": task.id,
        "title": task.title,
        "status": "created",
        "assignee_id": task.assignee_id,
        "agent_id": task.agent_id,
        "agent_type": task.agent_type,
        "assigned": bool(task.assignee_id or task.agent_id),
    }
    if category_warning:
        result["category_warning"] = category_warning
    result.update(assignment_info or {})
    return json.dumps(result, default=str)


async def _runtime_task_write_denied(
    db: Any,
    *,
    entity_id: str,
    task: Any,
    user_id: str | None,
    runtime_workspace_id: str | None,
) -> bool:
    """Whether this caller may not change a Task fetched by id.

    A ``task_id`` is model-chosen, so the Task's own Workspace is checked:
    a person needs write access there, and a user-less run may only touch
    Tasks of its own Workspace. Company Tasks outside any Workspace keep
    the entity-level check the gate already made.
    """

    task_workspace_id = str(getattr(task, "workspace_id", None) or "")
    if not task_workspace_id:
        return False
    if user_id:
        from packages.core.services.workspace_access import user_can_write_workspace_id

        return not await user_can_write_workspace_id(
            db, workspace_id=task_workspace_id, entity_id=entity_id, user_id=user_id,
        )
    return task_workspace_id != str(runtime_workspace_id or "")


async def runtime_manor_update_task(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    user_id: str | None = None,
    workspace_id: str = "",
    task_id: str | None = None,
    runtime_tool_kwargs: dict[str, Any] | None = None,
    authorization_workspace_id: str | None = None,
) -> str:
    """Update a task via the Runtime Manor task boundary."""

    from packages.core.services.task_service import get_task, update_task
    from packages.core.services.task_state_machine import TaskStatusTransitionError

    raw_params = dict(params or {})
    target_task_id = raw_params.get("task_id") or task_id
    if not target_task_id:
        return json.dumps({
            "error": "task_id_required",
            "message": "update_task requires task_id plus one or more fields to update.",
            "required_params": ["task_id"],
        })
    existing_task = await get_task(db, target_task_id, entity_id)
    if not existing_task or await _runtime_task_write_denied(
        db, entity_id=entity_id, task=existing_task, user_id=user_id,
        runtime_workspace_id=authorization_workspace_id,
    ):
        return json.dumps({"error": "Task not found"})
    update_fields, update_info, update_error = await _prepare_task_update_fields(
        db,
        entity_id,
        raw_params,
        existing_task,
        workspace_id=workspace_id,
        collaborator=await _collaborator_acting(db, entity_id, user_id),
    )
    if update_error:
        return json.dumps(update_error, default=str)
    from packages.core.ai.runtime.execution_origin import runtime_tool_is_user_requested

    manual_execution = await runtime_tool_is_user_requested(
        db, entity_id=entity_id, workspace_id=existing_task.workspace_id, kwargs=runtime_tool_kwargs or {},
    )
    from packages.core.constants.task import CancelSource

    try:
        task = await update_task(
            db,
            target_task_id,
            entity_id,
            user_id=user_id,
            manual_execution=manual_execution,
            # The agent chose to cancel; ``manual_execution`` says the turn
            # was started by a person, not that they asked for this cancel.
            cancel_source=CancelSource.SYSTEM.value,
            **update_fields,
        )
    except TaskStatusTransitionError as exc:
        return json.dumps({
            "error": "invalid_status_transition",
            "message": str(exc),
            "old_status": exc.old_status,
            "new_status": exc.new_status,
        }, default=str)
    await db.commit()
    return json.dumps({
        "updated": True,
        "id": task.id if task else None,
        "title": task.title if task else None,
        "status": task.status if task else None,
        "priority": task.priority if task else None,
        "category_id": task.category_id if task else None,
        "assignee_id": task.assignee_id if task else None,
        "agent_id": task.agent_id if task else None,
        **update_info,
    }, default=str)


async def runtime_manor_assign_task(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    workspace_id: str = "",
    task_id: str | None = None,
    user_id: str | None = None,
    runtime_tool_kwargs: dict[str, Any] | None = None,
    authorization_workspace_id: str | None = None,
) -> str:
    """Assign a task via the Runtime Manor task boundary."""

    from packages.core.services.task_service import get_task, update_task

    raw_params = dict(params or {})
    target_task_id = raw_params.get("task_id") or task_id
    if not target_task_id:
        return json.dumps({
            "error": "task_id_required",
            "message": "assign_task requires task_id plus an assignee identifier.",
            "required_params": _TASK_ASSIGNEE_REQUIRED_PARAMS,
        })
    existing_task = await get_task(db, target_task_id, entity_id)
    if not existing_task or await _runtime_task_write_denied(
        db, entity_id=entity_id, task=existing_task, user_id=user_id,
        runtime_workspace_id=authorization_workspace_id,
    ):
        return json.dumps({"error": "Task not found"})
    assignment_fields, assignment_info, assignment_error = await _resolve_task_assignment(
        db,
        entity_id,
        raw_params,
        workspace_id=raw_params.get("workspace_id") or existing_task.workspace_id or workspace_id,
        collaborator=await _collaborator_acting(db, entity_id, user_id),
    )
    if assignment_error:
        return json.dumps(assignment_error, default=str)
    if assignment_fields and (error := await _workspace_assignment_error(
        db, entity_id, existing_task.workspace_id, assignment_fields.get("agent_id"),
    )):
        return json.dumps(error, default=str)
    if not assignment_fields:
        return json.dumps({
            "error": "assignee_required",
            "message": (
                "assign_task requires an assignee. Use list_staff/list_agents, "
                "then pass assignee_id/staff_id/user_id/agent_id, or pass assignee_name/email."
            ),
            "required_params": _TASK_ASSIGNEE_REQUIRED_PARAMS,
        })
    from packages.core.ai.runtime.execution_origin import runtime_tool_is_user_requested
    from packages.core.constants.task import CancelSource

    task = await update_task(
        db,
        target_task_id,
        entity_id,
        user_id=user_id,
        manual_execution=await runtime_tool_is_user_requested(
            db, entity_id=entity_id, workspace_id=existing_task.workspace_id, kwargs=runtime_tool_kwargs or {},
        ),
        cancel_source=CancelSource.SYSTEM.value,  # an agent call, never a user cancel
        **assignment_fields,
    )
    await db.commit()
    if not task:
        return json.dumps({"error": "Task not found"})
    return json.dumps({
        "id": task.id,
        "assignee_id": task.assignee_id,
        "agent_id": task.agent_id,
        "agent_type": task.agent_type,
        "assigned": True,
        **(assignment_info or {}),
    }, default=str)


async def runtime_manor_add_task_comment(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    actor_agent_id: str | None = None,
    user_id: str | None = None,
    authorization_workspace_id: str | None = None,
) -> str:
    """Add a task comment/log entry via the Runtime Manor task boundary.

    The author is the running Agent, else the run's own user: a caller-supplied
    ``params.user_id`` never names the author.
    """

    from packages.core.constants.task import TaskLogType
    from packages.core.services.task_service import add_task_log, agent_log_authorship, get_task

    raw_params = params or {}
    task = await get_task(db, str(raw_params.get("task_id") or ""), entity_id)
    if task is None or await _runtime_task_write_denied(
        db, entity_id=entity_id, task=task, user_id=user_id, runtime_workspace_id=authorization_workspace_id,
    ):
        return json.dumps({"error": "Task not found"})
    created_by, meta, actor = await agent_log_authorship(db, actor_agent_id, fallback=user_id)
    log = await add_task_log(
        db,
        task_id=raw_params.get("task_id", ""),
        log_type=TaskLogType.coerce(
            raw_params.get("action_type"),
            default=TaskLogType.COMMENT,
        ),
        content=raw_params.get("content") or raw_params.get("comment", ""),
        actor=actor,
        created_by=created_by,
        metadata=meta,
    )
    await db.commit()
    return json.dumps({"id": getattr(log, "id", None), "added": True}, default=str)


async def runtime_manor_list_documents(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    person_in_chat: bool = False,
) -> str:
    """List Knowledge documents via the Runtime Manor document boundary."""

    from packages.core.ai.runtime.document_actions import runtime_list_documents_action

    return await runtime_list_documents_action(
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        params=dict(params or {}),
        db=db,
        person_in_chat=person_in_chat,
    )


async def runtime_manor_search_documents(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    user_wording: str | None = None,
    person_in_chat: bool = False,
) -> str:
    """Search Knowledge documents via the Runtime Manor document boundary."""

    from packages.core.ai.runtime.document_actions import runtime_search_documents_action

    return await runtime_search_documents_action(
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        params=dict(params or {}),
        db=db,
        user_wording=user_wording,
        person_in_chat=person_in_chat,
    )


async def runtime_manor_list_workspace_artifacts(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    user_id: str | None = None,
    workspace_id: str = "",
    task_id: str = "",
) -> str:
    """List workspace artifact documents via the Runtime Manor document boundary."""

    from sqlalchemy import select

    from packages.core.models.document import Document
    from packages.core.models.task import Task
    from packages.core.models.workspace import Workspace
    from packages.core.services.document_metadata import metadata_artifact, metadata_origin
    from packages.core.services.document_access import user_can_read_document

    raw_params = params or {}
    limit = _runtime_bounded_int(raw_params.get("limit"), 20, 50, 1)
    task_id_filter = str(raw_params.get("task_id") or raw_params.get("taskId") or task_id or "").strip()
    workspace_id_value = str(
        raw_params.get("workspace_id")
        or raw_params.get("workspaceId")
        or raw_params.get("workspace")
        or workspace_id
        or ""
    ).strip()
    if not workspace_id_value and task_id_filter:
        task = (
            await db.execute(
                select(Task).where(
                    Task.entity_id == entity_id,
                    Task.id == task_id_filter,
                )
            )
        ).scalar_one_or_none()
        workspace_id_value = str(getattr(task, "workspace_id", None) or "").strip()
    if not workspace_id_value:
        workspaces = (
            await db.execute(
                select(Workspace)
                .where(
                    Workspace.entity_id == entity_id,
                    Workspace.deleted_at.is_(None),
                )
                .order_by(Workspace.created_at.desc())
                .limit(6)
            )
        ).scalars().all()
        if user_id:
            from packages.core.permissions import resolve_effective_user_role_name
            from packages.core.services.workspace_access import (
                user_readable_workspace_ids,
            )

            role = await resolve_effective_user_role_name(
                db, user_id=user_id, entity_id=entity_id,
            )
            readable_workspace_ids = await user_readable_workspace_ids(
                db,
                entity_id=entity_id,
                user_id=user_id,
                role=role,
                workspace_ids={str(workspace.id) for workspace in workspaces},
            )
            workspaces = [
                workspace
                for workspace in workspaces
                if str(workspace.id) in readable_workspace_ids
            ]
        active_workspaces = [
            ws for ws in workspaces
            if getattr(ws, "status", None) == "active"
        ]
        candidates = active_workspaces or workspaces
        if len(candidates) == 1:
            workspace_id_value = str(candidates[0].id)
        else:
            return json.dumps({
                "error": "workspace_id is required",
                "message": (
                    "Multiple workspaces are available. Call again with workspace_id, "
                    "or run this from a workspace chat."
                ),
                "workspaces": [
                    {
                        "id": ws.id,
                        "name": ws.name,
                        "status": ws.status,
                    }
                    for ws in candidates[:5]
                ],
            }, ensure_ascii=False)

    if not await _runtime_user_can_read_workspace(
        db,
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id_value,
        runtime_workspace_id=workspace_id,
    ):
        return json.dumps({"error": "Workspace not found"})

    cache_params = {
        "workspace_id": workspace_id_value,
        "task_id": task_id_filter,
        "limit": limit,
        "user_id": user_id,
    }
    cached = await _runtime_manor_get_cached_read(
        entity_id,
        "list_workspace_artifacts",
        cache_params,
    )
    if cached is not None:
        return cached

    stmt = (
        select(Document)
        .where(
            Document.entity_id == entity_id,
            Document.is_trashed == False,  # noqa: E712
            Document.metadata_["origin"]["workspace_id"].astext == workspace_id_value,
        )
        .order_by(Document.created_at.desc())
        .limit(limit)
    )
    if task_id_filter:
        stmt = stmt.where(Document.metadata_["origin"]["task_id"].astext == task_id_filter)
    docs = (await db.execute(stmt)).scalars().all()
    artifacts = []
    for doc in docs:
        if not await user_can_read_document(
            db,
            doc,
            entity_id=entity_id,
            user_id=user_id,
            workspace_id=workspace_id_value,
            actor_type="agent",
        ):
            continue
        meta = doc.metadata_ or {}
        origin = metadata_origin(meta)
        artifact = metadata_artifact(meta)
        document_reference = _runtime_doc_summary(doc, details=True)
        document_reference.update({
            "document_id": doc.id,
            "name": doc.name,
            "source": doc.source,
            "file_type": doc.file_type,
            "mime_type": doc.mime_type,
            "file_size": doc.file_size,
            "fs_path": doc.fs_path,
            "task_id": origin.get("task_id"),
            "artifact_role": artifact.get("role"),
            "agent_id": origin.get("agent_id"),
            "conversation_id": origin.get("conversation_id"),
            "tool_name": origin.get("tool_name"),
            "created_at": doc.created_at.isoformat() if getattr(doc, "created_at", None) else None,
        })
        artifacts.append(document_reference)
    result = json.dumps({
        "workspace_id": workspace_id_value,
        "count": len(artifacts),
        "artifacts": artifacts,
    }, default=str)
    await _runtime_manor_set_cached_read(
        entity_id,
        "list_workspace_artifacts",
        cache_params,
        result,
    )
    return result


async def runtime_manor_get_document(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get document details via the Runtime Manor document boundary."""

    from packages.core.services.document_access import get_visible_document

    raw_params = params or {}
    workspace_scope = str(raw_params.get("workspace_id") or workspace_id or "").strip() or None
    doc = await get_visible_document(
        db,
        raw_params.get("document_id") or "",
        entity_id,
        user_id=user_id,
        workspace_id=workspace_scope,
        actor_type="agent",
    )
    if not doc:
        return json.dumps({"error": "Document not found"})
    return json.dumps({"document": _runtime_doc_summary(doc, details=True)}, default=str)


async def runtime_manor_list_document_folders(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """List Knowledge folders via the Runtime Manor document boundary."""

    if not user_id:
        return json.dumps({
            "error": "User context is required to list personal Knowledge folders"
        })

    from sqlalchemy import func as sqfunc, select

    from packages.core.models.document import Document
    from packages.core.services.knowledge_visibility import is_user_visible_folder_path

    raw_params = params or {}
    parent_id = raw_params.get("parent_id")
    if parent_id in ("", "root"):
        parent_id = None
    cache_params = {"parent_id": parent_id, "user_id": user_id}
    cached = await _runtime_manor_get_cached_read(
        entity_id,
        "list_document_folders",
        cache_params,
    )
    if cached is not None:
        return cached

    folders, folder_by_id = await _runtime_load_document_folders(db, entity_id)
    path_visible_folders = [
        folder for folder in folders
        if is_user_visible_folder_path(_runtime_folder_rel_path(folder, folder_by_id))
    ]
    documents = []
    if user_id and path_visible_folders:
        documents = list((await db.execute(
            select(Document).where(
                Document.entity_id == entity_id,
                Document.folder_id.in_({folder.id for folder in path_visible_folders}),
                Document.is_trashed == False,  # noqa: E712
            )
        )).scalars().all())
    if user_id:
        from packages.core.services.document_access import DocumentAccessContext

        access = await DocumentAccessContext.load(
            db,
            entity_id=entity_id,
            user_id=user_id,
            folder_ids={folder.id for folder in path_visible_folders},
            document_ids={document.id for document in documents},
        )
        all_visible_folders = [
            folder
            for folder in path_visible_folders
            if await access.folder_path_readable(db, folder.id)
        ]
        visible_folder_ids = {folder.id for folder in all_visible_folders}
        documents = [
            document
            for document in documents
            if document.folder_id in visible_folder_ids
            and await access.can_read_document(db, document, actor_type="agent")
        ]
    else:
        all_visible_folders = path_visible_folders
    visible_folders = all_visible_folders
    if "parent_id" in raw_params:
        visible_folders = [
            folder for folder in visible_folders
            if folder.parent_id == parent_id
        ]
    if user_id:
        direct_counts: dict[str, int] = {}
        for document in documents:
            if document.folder_id:
                direct_counts[str(document.folder_id)] = (
                    direct_counts.get(str(document.folder_id), 0) + 1
                )
    else:
        visible_folder_ids = {folder.id for folder in all_visible_folders}
        count_rows = (
            await db.execute(
                select(Document.folder_id, sqfunc.count())
                .where(
                    Document.entity_id == entity_id,
                    Document.folder_id.in_(visible_folder_ids),
                    Document.is_trashed == False,  # noqa: E712
                )
                .group_by(Document.folder_id)
            )
        ).all() if visible_folder_ids else []
        direct_counts = {row[0]: int(row[1] or 0) for row in count_rows}
    child_ids_by_parent: dict[str | None, list[str]] = {}
    for folder in all_visible_folders:
        child_ids_by_parent.setdefault(folder.parent_id, []).append(folder.id)
    count_cache: dict[str, int] = {}

    def recursive_document_count(folder_id: str, seen: set[str] | None = None) -> int:
        if folder_id in count_cache:
            return count_cache[folder_id]
        if seen is None:
            seen = set()
        if folder_id in seen:
            return direct_counts.get(folder_id, 0)
        seen.add(folder_id)
        total = direct_counts.get(folder_id, 0)
        for child_id in child_ids_by_parent.get(folder_id, []):
            total += recursive_document_count(child_id, seen.copy())
        count_cache[folder_id] = total
        return total

    visible_folders.sort(key=lambda folder: getattr(folder, "created_at", None), reverse=True)
    result = json.dumps({
        "count": len(visible_folders),
        "folders": [
            _runtime_folder_summary(
                folder,
                folder_by_id=folder_by_id,
                document_count=recursive_document_count(folder.id),
            )
            for folder in visible_folders
        ],
    }, default=str)
    await _runtime_manor_set_cached_read(
        entity_id,
        "list_document_folders",
        cache_params,
        result,
    )
    return result


async def runtime_manor_list_document_groups(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
) -> str:
    """List document groups via the Runtime Manor document boundary."""

    if not user_id:
        return json.dumps({
            "error": "User context is required to list Knowledge groups"
        })

    from packages.core.services.document_service import list_groups

    groups = await list_groups(db, entity_id)
    if user_id:
        from packages.core.permissions import resolve_effective_user_role_name
        from packages.core.services.document_access import DocumentAccessContext
        from packages.core.services.workspace_access import user_readable_workspace_ids

        access = await DocumentAccessContext.load(
            db, entity_id=entity_id, user_id=user_id,
        )
        role = await resolve_effective_user_role_name(
            db, user_id=user_id, entity_id=entity_id,
        )

        scoped_workspace_ids = {
            str(group.workspace_id) for group in groups if group.workspace_id
        }
        readable_workspace_ids = await user_readable_workspace_ids(
            db,
            entity_id=entity_id,
            user_id=user_id,
            role=role,
            workspace_ids=scoped_workspace_ids,
        )
        groups = [
            group
            for group in groups
            if (not group.workspace_id and access.can_manage_all_documents)
            or str(group.workspace_id) in readable_workspace_ids
        ]
    return json.dumps({
        "count": len(groups),
        "groups": [
            {
                "id": group.id,
                "name": group.name,
                "workspace_id": group.workspace_id,
            }
            for group in groups
        ],
    }, default=str)


async def runtime_manor_upload_document(
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    user_id: str | None = None,
    workspace_id: str = "",
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
    approval_token: str | None = None,
    runtime_envelope: Any | None = None,
) -> str:
    """Upload a file into Knowledge via the Runtime Manor document boundary."""

    import hashlib
    import stat
    import tempfile

    from packages.core.ai.runtime.file_actions import (
        RuntimeFileCommitError,
        RuntimeFileProjectionError,
        RuntimeFileProjectionTransactionFactory,
        runtime_entity_file_root,
        runtime_entity_filesystem_mutation_lock,
        runtime_guard_file_read_access,
        runtime_guard_file_mutation,
    )
    from packages.core.ai.runtime.file_contracts import FileMutationAction
    from packages.core.services.generated_media_naming import (
        collision_safe_artifact_path,
        resolve_workspace_artifact_base_dir,
        scope_workspace_artifact_path,
    )
    from packages.core.services.knowledge_visibility import is_user_visible_path, normalize_rel_path
    from packages.core.services.workspace_layout import WorkspaceArtifactDir

    raw_params = params or {}
    file_path = str(raw_params.get("file_path") or raw_params.get("path", "")).strip()
    name = normalize_rel_path(raw_params.get("name") or os.path.basename(file_path))
    if not file_path:
        return json.dumps({"error": "file_path is required"})
    if not is_user_visible_path(name):
        return json.dumps({"error": "Cannot upload hidden/system document path"})
    entity_root = runtime_entity_file_root(entity_id)
    if not entity_root:
        return json.dumps({"error": "Entity filesystem is not enabled"})
    entity_root = os.path.abspath(entity_root)
    os.makedirs(entity_root, exist_ok=True)
    source_candidate = file_path if os.path.isabs(file_path) else os.path.join(entity_root, file_path)
    source_path = os.path.realpath(source_candidate)
    try:
        source_in_entity = os.path.commonpath([entity_root, source_path]) == entity_root
    except ValueError:
        source_in_entity = False
    if not source_in_entity:
        return json.dumps({
            "error": "Upload source must be a user-visible file inside the Entity filesystem",
        })
    source_rel = normalize_rel_path(os.path.relpath(source_path, entity_root))
    if not source_rel or not is_user_visible_path(source_rel):
        return json.dumps({"error": "Cannot upload a hidden/system source file"})
    # Workspace uploads land in the Workspace/Task/Workflow archive, never at
    # the entity root; approval and the copy both use the scoped target.
    try:
        artifact_base = await resolve_workspace_artifact_base_dir(
            entity_id=entity_id,
            workspace_id=workspace_id or None,
            task_id=task_id,
        )
    except RuntimeError as exc:
        return json.dumps({"error": str(exc), "uploaded": False})

    staged_path: str | None = None
    try:
        async with runtime_entity_filesystem_mutation_lock(entity_root):
            source_blocked = await runtime_guard_file_read_access(
                entity_id=entity_id,
                user_id=user_id,
                workspace_id=workspace_id or None,
                runtime_envelope=runtime_envelope,
                tool_name="manor",
                paths=[source_rel],
            )
            if source_blocked:
                return source_blocked

            try:
                source_fd = os.open(source_path, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                return json.dumps({"error": f"File not found: {file_path}"})
            digest = hashlib.sha256()
            try:
                source_stat = os.fstat(source_fd)
                if not stat.S_ISREG(source_stat.st_mode):
                    return json.dumps({"error": f"File not found: {file_path}"})
                with tempfile.NamedTemporaryFile(prefix="manor-upload-", delete=False) as staged:
                    staged_path = staged.name
                    while chunk := os.read(source_fd, 1024 * 1024):
                        digest.update(chunk)
                        staged.write(chunk)
                    staged.flush()
                    os.fsync(staged.fileno())
            finally:
                os.close(source_fd)

            content_sha256 = digest.hexdigest()
            target_rel = collision_safe_artifact_path(
                entity_root,
                scope_workspace_artifact_path(
                    name, artifact_base, default_subdir=WorkspaceArtifactDir.DOCUMENTS.value,
                ),
            )
            blocked = await runtime_guard_file_mutation(
                entity_id=entity_id,
                user_id=user_id,
                conversation_id=conversation_id,
                workspace_id=workspace_id or None,
                task_id=task_id,
                runtime_envelope=runtime_envelope,
                tool_name="manor",
                action=FileMutationAction.UPLOAD_DOCUMENT,
                paths=[target_rel],
                approval_token=approval_token or raw_params.get("approval_token"),
                content_preview={
                    "upload": target_rel,
                    "source": os.path.basename(file_path),
                    "bytes": source_stat.st_size,
                },
                approval_payload={
                    "target": target_rel,
                    "content_sha256": content_sha256,
                    "bytes": source_stat.st_size,
                },
            )
            if blocked:
                return blocked

            try:
                async with RuntimeFileProjectionTransactionFactory.create(
                    entity_id,
                ) as transaction:
                    target = await transaction.copy_file(
                        target_rel,
                        staged_path,
                        expected_content_sha256=content_sha256,
                        expected_size=source_stat.st_size,
                        allow_empty=False,
                        require_missing=True,
                    )
                    sync = await transaction.project_file(
                        abs_path=target,
                        entity_root=entity_root,
                        source="agent",
                        created_by=user_id or "ai-agent",
                        force=True,
                        workspace_id=workspace_id or None,
                        task_id=task_id,
                        agent_id=agent_id,
                        conversation_id=conversation_id,
                        user_id=user_id,
                        tool_name="manor.save_file",
                        expected_content_sha256=content_sha256,
                    )
                    await transaction.commit()
            except RuntimeFileCommitError as exc:
                return json.dumps({
                    "error": f"Entity filesystem is not available: {exc}",
                    "uploaded": False,
                })
            except RuntimeFileProjectionError as exc:
                return json.dumps({
                    "error": (
                        "Upload could not be registered in Knowledge; the new "
                        f"file was rolled back: {exc.reason}"
                    ),
                    "uploaded": False,
                    "knowledge_sync_reason": exc.reason,
                })
            except Exception as exc:  # noqa: BLE001
                return json.dumps({
                    "error": f"Upload was not committed: {exc}",
                    "uploaded": False,
                })
    finally:
        if staged_path:
            try:
                os.unlink(staged_path)
            except FileNotFoundError:
                pass
    await _runtime_manor_invalidate_read_cache(
        entity_id,
        "list_documents",
        "search_documents",
    )

    from packages.core.ai.runtime.document_actions import (
        runtime_document_markdown_link,
        runtime_document_viewer_url,
    )

    uploaded_name = os.path.basename(target)
    return json.dumps(
        {
            "document_id": sync.document_id,
            "name": uploaded_name,
            "viewer_url": runtime_document_viewer_url(sync.document_id),
            "markdown_link": runtime_document_markdown_link(uploaded_name, sync.document_id),
            "status": "uploaded" if sync.synced else "skipped",
            "reason": sync.reason,
        },
        default=str,
    )


async def runtime_manor_delete_document(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Delete a Knowledge document via the Runtime Manor document boundary.

    ``document_ids`` deletes several in one call (a removed post's files): each
    is checked on its own, and one that is already gone is reported, not an error.
    """

    if not user_id:
        return json.dumps({"deleted": False, "error": "User context is required"})
    batch = (params or {}).get("document_ids")
    if batch is not None:
        if not isinstance(batch, list) or len(batch) > 200:
            return json.dumps({"deleted": False, "error": "document_ids must be a list of at most 200 IDs"})
        results = {}
        for document_id in dict.fromkeys(str(item or "").strip() for item in batch):
            if not document_id:
                continue
            outcome = json.loads(await runtime_manor_delete_document(
                db, entity_id=entity_id, user_id=user_id, workspace_id=workspace_id,
                params={"document_id": document_id},
            ))
            results[document_id] = outcome.get("error") or ("deleted" if outcome.get("deleted") else "not_deleted")
        return json.dumps({"deleted": sum(value == "deleted" for value in results.values()), "results": results})

    from packages.core.models.permission import Capability
    from packages.core.services.document_access import (
        effective_document_capabilities_for_user,
        get_visible_document,
    )
    from packages.core.services.document_service import delete_document

    raw_params = params or {}
    document_id = raw_params.get("document_id") or ""
    if user_id:
        document = await get_visible_document(
            db,
            document_id,
            entity_id,
            user_id=user_id,
            workspace_id=workspace_id,
            actor_type="agent",
        )
        if document is None:
            return json.dumps({"deleted": False, "error": "Document not found"})
        capabilities = await effective_document_capabilities_for_user(
            db,
            document=document,
            user_id=user_id,
        )
        if Capability.DELETE not in capabilities:
            return json.dumps({"deleted": False, "error": "Delete permission is required"})
    ok = await delete_document(
        db,
        document_id,
        entity_id,
    )
    await db.commit()
    if ok:
        await _runtime_manor_invalidate_read_cache(
            entity_id,
            "list_documents",
            "search_documents",
            "list_document_folders",
        )
    return json.dumps({"deleted": bool(ok)}, default=str)


async def runtime_manor_create_document_folder(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Create a Knowledge folder via the Runtime Manor document boundary."""

    if not user_id:
        return json.dumps({"error": "User context is required"})

    raw_params = params or {}
    name = raw_params.get("name") or raw_params.get("folder_name") or ""
    parent_id = raw_params.get("parent_id")
    if parent_id in ("", "root"):
        parent_id = None
    try:
        payload = await _runtime_create_document_folder_path(
            db,
            entity_id,
            name=name,
            parent_id=parent_id,
            user_id=user_id,
        )
    except (FileExistsError, LookupError, ValueError) as exc:
        return json.dumps({"error": str(exc)})
    await _runtime_manor_invalidate_read_cache(
        entity_id,
        "list_documents",
        "search_documents",
        "list_document_folders",
    )
    return json.dumps(payload, default=str)


async def runtime_manor_rename_document_folder(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Rename a Knowledge folder via the Runtime Manor document boundary."""

    if not user_id:
        return json.dumps({"error": "User context is required"})

    from sqlalchemy import select

    from packages.core.models.document import DocumentFolder

    raw_params = params or {}
    folder_id = raw_params.get("folder_id") or raw_params.get("id") or ""
    new_name = raw_params.get("name") or raw_params.get("new_name") or ""
    folder = (await db.execute(
        select(DocumentFolder).where(
            DocumentFolder.id == folder_id,
            DocumentFolder.entity_id == entity_id,
        )
    )).scalar_one_or_none()
    if not folder:
        return json.dumps({"error": "Folder not found"})
    if not await _runtime_user_can_manage_folder(
        db,
        entity_id=entity_id,
        user_id=user_id,
        folder=folder,
        capabilities={"manage_metadata", "edit"},
    ):
        return json.dumps({"error": "Folder not found or metadata permission is required"})
    try:
        clean_name, folders, folder_by_id = await _runtime_validate_document_folder_position(
            db,
            entity_id,
            name=new_name,
            parent_id=folder.parent_id,
            owner_id=folder.owner_id,
            folder_id=folder.id,
        )
    except (FileExistsError, LookupError, ValueError) as exc:
        return json.dumps({"error": str(exc)})
    from packages.core.services.workspace_artifacts import (
        contains_workspace_artifact_root,
        resolve_workspace_folder_binding,
    )
    workspace_binding = await resolve_workspace_folder_binding(
        db,
        entity_id=entity_id,
        folder_id=folder.id,
    )
    is_workspace_root = (
        workspace_binding is not None
        and workspace_binding.artifact_folder_id == folder.id
        and not workspace_binding.relative_parts
    )
    if is_workspace_root:
        from packages.core.services.entity_service import update_workspace
        from packages.core.services.workspace_access import (
            lock_workspace_access_boundary,
            user_can_manage_workspace,
        )

        await lock_workspace_access_boundary(
            db, workspace_id=workspace_binding.workspace_id, entity_id=entity_id,
        )
        if not await user_can_manage_workspace(
            db, workspace_id=workspace_binding.workspace_id, user_id=user_id,
        ):
            return json.dumps({"error": "Only Workspace owners/admins can rename this Workspace folder"})

        workspace = await update_workspace(
            db,
            workspace_binding.workspace_id,
            entity_id,
            name=clean_name,
        )
        if workspace is None:
            return json.dumps({"error": "Workspace not found"})
        await db.refresh(folder)
    else:
        if await contains_workspace_artifact_root(
            db,
            entity_id=entity_id,
            folder_ids=_runtime_folder_subtree_ids(folders, folder.id),
        ):
            return json.dumps({"error": "Folders containing Workspaces cannot be renamed"})
        folder.name = clean_name
    await db.flush()
    await db.commit()
    await _runtime_manor_invalidate_read_cache(
        entity_id,
        "list_documents",
        "search_documents",
        "list_document_folders",
    )
    folder_by_id[folder.id] = folder
    return json.dumps({
        "updated": True,
        "folder": _runtime_folder_summary(folder, folder_by_id=folder_by_id),
    }, default=str)


async def runtime_manor_move_document_folder(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Move a Knowledge folder via the Runtime Manor document boundary."""

    if not user_id:
        return json.dumps({"error": "User context is required"})

    from sqlalchemy import select

    from packages.core.models.document import DocumentFolder

    raw_params = params or {}
    folder_id = raw_params.get("folder_id") or raw_params.get("id") or ""
    parent_id = raw_params.get("parent_id")
    if parent_id in ("", "root"):
        parent_id = None
    folder = (await db.execute(
        select(DocumentFolder).where(
            DocumentFolder.id == folder_id,
            DocumentFolder.entity_id == entity_id,
        )
    )).scalar_one_or_none()
    if not folder:
        return json.dumps({"error": "Folder not found"})
    if not await _runtime_user_can_manage_folder(
        db,
        entity_id=entity_id,
        user_id=user_id,
        folder=folder,
        capabilities={"manage_metadata", "edit"},
    ):
        return json.dumps({"error": "Folder not found or metadata permission is required"})
    try:
        _clean_name, folders, folder_by_id = await _runtime_validate_document_folder_position(
            db,
            entity_id,
            name=folder.name,
            parent_id=parent_id,
            owner_id=folder.owner_id,
            folder_id=folder.id,
        )
    except (FileExistsError, LookupError, ValueError) as exc:
        return json.dumps({"error": str(exc)})
    if parent_id:
        destination = folder_by_id.get(parent_id)
        if destination is None or not await _runtime_user_can_manage_folder(
            db,
            entity_id=entity_id,
            user_id=user_id,
            folder=destination,
            capabilities={"upload_to", "edit"},
        ):
            return json.dumps({"error": "Destination folder not found or is not writable"})
    from packages.core.services.workspace_artifacts import contains_workspace_artifact_root
    if await contains_workspace_artifact_root(
        db,
        entity_id=entity_id,
        folder_ids=_runtime_folder_subtree_ids(folders, folder.id),
    ):
        return json.dumps({"error": "Workspace folders cannot be moved"})
    folder.parent_id = parent_id
    await db.flush()
    await db.commit()
    await _runtime_manor_invalidate_read_cache(
        entity_id,
        "list_documents",
        "search_documents",
        "list_document_folders",
    )
    folder_by_id[folder.id] = folder
    return json.dumps({
        "moved": True,
        "folder": _runtime_folder_summary(folder, folder_by_id=folder_by_id),
    }, default=str)


async def runtime_manor_delete_document_folder(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Delete a Knowledge folder tree via the Runtime Manor document boundary."""

    if not user_id:
        return json.dumps({"error": "User context is required"})

    from sqlalchemy import select

    from packages.core.models.document import Document, DocumentFolder, DocumentGroupMember

    raw_params = params or {}
    folder_id = raw_params.get("folder_id") or raw_params.get("id") or ""
    folders = list((await db.execute(
        select(DocumentFolder).where(DocumentFolder.entity_id == entity_id)
    )).scalars().all())
    folder_by_id = {folder.id: folder for folder in folders}
    folder = folder_by_id.get(folder_id)
    if not folder:
        return json.dumps({"error": "Folder not found"})
    if not await _runtime_user_can_manage_folder(
        db,
        entity_id=entity_id,
        user_id=user_id,
        folder=folder,
        capabilities={"delete"},
    ):
        return json.dumps({"error": "Folder not found or delete permission is required"})
    folder_ids = _runtime_folder_subtree_ids(folders, folder_id)
    for child in folders:
        if child.id in folder_ids and not await _runtime_user_can_manage_folder(
            db,
            entity_id=entity_id,
            user_id=user_id,
            folder=child,
            capabilities={"delete"},
        ):
            return json.dumps({"error": "A child folder is not deletable"})
    from packages.core.services.workspace_artifacts import contains_workspace_artifact_root
    if await contains_workspace_artifact_root(
        db, entity_id=entity_id, folder_ids=folder_ids,
    ):
        return json.dumps({"error": "Workspace folders cannot be deleted from Knowledge"})
    folder_id_list = list(folder_ids)
    documents = list((await db.execute(
        select(Document).where(
            Document.entity_id == entity_id,
            Document.folder_id.in_(folder_id_list),
        ).order_by(Document.id).with_for_update()
    )).scalars().all())
    from packages.core.models.permission import Capability
    from packages.core.services.document_access import effective_document_capabilities_for_user

    for document in documents:
        capabilities = await effective_document_capabilities_for_user(
            db, document=document, user_id=user_id,
        )
        if Capability.DELETE not in capabilities:
            return json.dumps({"error": "A document in this folder is not deletable"})
    doc_ids = [document.id for document in documents]
    if doc_ids:
        from packages.core.services.comment_service import delete_resource_comments

        await delete_resource_comments(db, entity_id, "document", doc_ids)
        await db.execute(
            DocumentGroupMember.__table__.delete()
            .where(DocumentGroupMember.document_id.in_(doc_ids))
        )
        await db.execute(
            Document.__table__.delete()
            .where(Document.entity_id == entity_id, Document.id.in_(doc_ids))
        )
    await db.execute(
        DocumentFolder.__table__.delete()
        .where(DocumentFolder.entity_id == entity_id, DocumentFolder.id.in_(folder_id_list))
    )
    await db.flush()
    await db.commit()
    await _runtime_manor_invalidate_read_cache(
        entity_id,
        "list_documents",
        "search_documents",
        "list_document_folders",
    )
    return json.dumps({
        "deleted": True,
        "deleted_folder_count": len(folder_ids),
        "deleted_document_count": len(doc_ids),
    }, default=str)


async def runtime_manor_move_documents_to_folder(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Move one or more Knowledge documents via the Runtime Manor document boundary."""

    if not user_id:
        return json.dumps({"error": "User context is required"})

    from packages.core.services.document_access import get_visible_document, list_visible_documents

    raw_params = params or {}
    workspace_scope = str(raw_params.get("workspace_id") or workspace_id or "").strip() or None

    # Contract: the move target is identified by 'folder_id' ONLY — a folder id
    # from list_document_folders, or the literal 'root'. Misnamed keys return a
    # corrective error instead of being silently ignored (which used to "move"
    # documents to root while reporting success).
    for wrong_key in (
        "target_folder_id",
        "destination_folder_id",
        "folder",
        "target_folder",
        "destination_folder",
        "destination",
        "folder_path",
        "folder_name",
        "parent_id",
    ):
        if wrong_key in raw_params and "folder_id" not in raw_params:
            return json.dumps({
                "error": (
                    f"Unsupported parameter '{wrong_key}': the move target is "
                    "identified by 'folder_id' (an id from "
                    "list_document_folders, or 'root')."
                )
            })
    if "folder_id" not in raw_params:
        return json.dumps({
            "error": (
                "folder_id required: pass a folder id from "
                "list_document_folders, or 'root' to move documents to the "
                "Knowledge root."
            )
        })

    folder_id: str | None = None
    folder_by_id: dict[str, Any] = {}
    target_folder_path: str | None = None
    workspace_binding = None
    target_text = str(raw_params.get("folder_id") or "").strip()
    if not target_text:
        return json.dumps({
            "error": (
                "folder_id must be a folder id from list_document_folders, "
                "or 'root' to move documents to the Knowledge root."
            )
        })
    if target_text != "root":
        from packages.core.services.knowledge_visibility import is_user_visible_folder_path

        _folders, folder_by_id = await _runtime_load_document_folders(db, entity_id)
        folder = folder_by_id.get(target_text)
        if not folder:
            # Not a known id. If the value matches a folder name/path, return
            # the correct id in the error so the caller can self-correct.
            normalized = target_text.strip("/")
            matches = [
                candidate
                for candidate in folder_by_id.values()
                if _runtime_folder_rel_path(candidate, folder_by_id) == normalized
                or candidate.name == normalized
            ]
            if matches:
                from packages.core.services.document_access import DocumentAccessContext

                access = await DocumentAccessContext.load(
                    db,
                    entity_id=entity_id,
                    user_id=user_id,
                    folder_ids={candidate.id for candidate in matches},
                )
                matches = [
                    candidate for candidate in matches
                    if await access.folder_path_readable(db, candidate.id)
                ]
            if matches:
                return json.dumps({
                    "error": (
                        f"'{target_text}' is not a folder id. Pass the id "
                        "from list_document_folders."
                    ),
                    "candidates": [
                        {
                            "id": candidate.id,
                            "path": _runtime_folder_rel_path(candidate, folder_by_id),
                        }
                        for candidate in matches[:10]
                    ],
                })
            return json.dumps({"error": f"Folder not found: '{target_text}'"})
        folder_id = folder.id
        target_folder_path = _runtime_folder_rel_path(folder, folder_by_id)
        if not is_user_visible_folder_path(target_folder_path):
            return json.dumps({"error": "Folder not found"})
        if not await _runtime_user_can_manage_folder(
            db,
            entity_id=entity_id,
            user_id=user_id,
            folder=folder,
            capabilities={"upload_to", "edit"},
        ):
            return json.dumps({"error": "Folder not found or is not writable"})
        from packages.core.services.workspace_artifacts import resolve_workspace_folder_binding
        workspace_binding = await resolve_workspace_folder_binding(
            db,
            entity_id=entity_id,
            folder_id=folder_id,
        )
        if workspace_binding:
            target_folder_path = workspace_binding.storage_dir

    # Contract: documents are identified by 'document_ids' (list; single-move
    # calls may pass 'document_id'). Misnamed keys get a corrective error.
    for wrong_key in ("doc_ids", "ids", "doc_id", "id"):
        if (
            wrong_key in raw_params
            and "document_ids" not in raw_params
            and "document_id" not in raw_params
        ):
            return json.dumps({
                "error": (
                    f"Unsupported parameter '{wrong_key}': identify documents "
                    "with 'document_ids' (list of ids from list_documents / "
                    "search_documents), or 'document_id' for a single move."
                )
            })
    raw_ids = raw_params.get("document_ids") or raw_params.get("document_id")
    document_ids: list[str] = []
    if raw_ids:
        if isinstance(raw_ids, str):
            document_ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
        elif isinstance(raw_ids, list):
            document_ids = [str(item).strip() for item in raw_ids if str(item).strip()]

    if not document_ids and raw_params.get("all_visible"):
        source_folder_id = raw_params.get("source_folder_id")
        if source_folder_id in ("", "root"):
            source_folder_id = "root"
        docs, _total = await list_visible_documents(
            db,
            entity_id,
            user_id=user_id,
            workspace_id=workspace_scope,
            actor_type="agent",
            folder_id=source_folder_id,
            limit=_runtime_bounded_int(raw_params.get("limit"), 200, 500, 1),
            offset=_runtime_bounded_int(raw_params.get("offset"), 0, 10_000, 0),
        )
        document_ids = [doc.id for doc in docs]

    if not document_ids:
        return json.dumps({"error": "document_ids required unless all_visible=true"})

    from packages.core.models.permission import Capability
    from packages.core.services.document_access import (
        effective_document_capabilities_for_user,
    )
    from packages.core.services.document_file_move import move_document_file_to_folder
    from packages.core.services.document_file_state import mark_document_file_missing

    moved: list[dict[str, Any]] = []
    missing: list[str] = []
    missing_files: list[str] = []
    filesystem_moved_count = 0
    for document_id in document_ids:
        doc = await get_visible_document(
            db,
            document_id,
            entity_id,
            user_id=user_id,
            workspace_id=workspace_scope,
            actor_type="agent",
        )
        if not doc:
            missing.append(document_id)
            continue
        if user_id:
            capabilities = await effective_document_capabilities_for_user(
                db,
                document=doc,
                user_id=user_id,
            )
            if Capability.EDIT not in capabilities:
                missing.append(document_id)
                continue
        fs_move = move_document_file_to_folder(
            doc,
            entity_id=entity_id,
            target_folder_path=target_folder_path,
        )
        if fs_move.reason == "fs_unavailable":
            return json.dumps({"error": "Document storage is temporarily unavailable"})
        if fs_move.reason == "missing_source":
            mark_document_file_missing(doc, source="manor_move", trash=False)
            missing_files.append(document_id)
            continue
        if fs_move.moved:
            filesystem_moved_count += 1
        doc.folder_id = folder_id
        if workspace_binding:
            from packages.core.services.document_metadata import merge_document_metadata
            doc.metadata_ = merge_document_metadata(
                doc.metadata_,
                origin={"workspace_id": workspace_binding.workspace_id},
            )
        moved.append(_runtime_doc_summary(doc, details=True))
    await db.flush()
    await db.commit()
    await _runtime_manor_invalidate_read_cache(
        entity_id,
        "list_documents",
        "search_documents",
        "list_document_folders",
    )
    return json.dumps({
        "moved_count": len(moved),
        "missing_ids": missing,
        "missing_file_ids": missing_files,
        "filesystem_moved_count": filesystem_moved_count,
        "folder_id": folder_id,
        "documents": moved[:50],
        "truncated": len(moved) > 50,
    }, default=str)


async def runtime_manor_start_workspace_draft(
    *,
    entity_id: str,
    user_id: str = "",
    params: Mapping[str, Any] | None = None,
    runtime_envelope: Any | None = None,
    active_user_message: str | None = None,
) -> str:
    """Start a workspace draft via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.workspace_drafts import runtime_start_workspace_draft_action

    return await runtime_start_workspace_draft_action(
        entity_id=entity_id,
        user_id=user_id or "",
        initial_brief=dict(params or {}).get("initial_brief"),
        runtime_envelope=runtime_envelope,
        active_user_message=active_user_message,
    )


async def runtime_manor_continue_workspace_draft(
    *,
    entity_id: str,
    user_id: str = "",
    params: Mapping[str, Any] | None = None,
    active_user_message: str | None = None,
) -> str:
    """Continue a workspace draft via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.workspace_drafts import (
        runtime_continue_workspace_draft_action,
    )

    values = dict(params or {})
    return await runtime_continue_workspace_draft_action(
        entity_id=entity_id,
        user_id=user_id or "",
        draft_id=str(values.get("draft_id") or ""),
        message=str(values.get("message") or ""),
        active_user_message=active_user_message,
    )


async def runtime_manor_apply_workspace_operation_patch(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str = "",
    params: Mapping[str, Any] | None = None,
    source_action: str,
    patch: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Stage a single workspace operation patch as a reviewable draft.

    The legacy ``manor`` workspace actions (update_workspace_rules,
    update_operating_model, add/remove_workspace_service, map/unmap agent,
    update_workspace_goals) used to apply their patch immediately. That was
    a second, unguarded door into workspace configuration: an agent that had
    just been handed a review card by the ``operation`` draft flow could
    reach the same change through here with no card at all (seen in the
    2026-09-07 E2E, where it also dropped an unrelated rule). Every path an
    agent can take to change workspace configuration now raises the same
    review card; the change applies only when a person approves it.
    """

    import packages.core.services.workspace_operation_service as operation_service
    from packages.core.ai.runtime.workspace_operation_actions import (
        _operation_review_payload,
    )

    target_workspace_id = str((params or {}).get("workspace_id") or workspace_id or "").strip()
    if not target_workspace_id:
        return {"error": "workspace_id is required"}
    try:
        draft = await operation_service.create_operation_draft(
            db,
            target_workspace_id,
            entity_id,
            user_id=user_id,
            source_event_id=f"manor_tool.{source_action}",
            initial_patches=[dict(patch)],
        )
    except ValueError as exc:
        await db.rollback()
        return {"error": f"failed to stage workspace operation: {exc}"}
    if draft is None:
        return {"error": "Workspace not found"}
    draft_data = operation_service.draft_to_dict(draft)
    payload = _operation_review_payload(
        draft_data,
        prompt="Apply these workspace runtime changes?",
        content={
            "patches": draft_data.get("patches") or [],
            "effect": (
                "These workspace-wide changes will affect future goals, "
                "services, rules, tools, skills, channels, or strategist "
                "behavior after approval."
            ),
        },
    )
    payload["draft"] = draft_data
    return payload


async def runtime_manor_list_agents(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    require_schedulable_scope: bool = False,
    params: Mapping[str, Any] | None = None,
) -> str:
    """List agents via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.agent_provisioning import (
        runtime_query_entity_agents_action,
    )
    from packages.core.services.workspace_access import readable_workspace_ids_for_user

    if not user_id and not workspace_id:
        return json.dumps({"ok": False, "error": "user or Workspace context is required"})
    readable_workspace_ids = (
        await readable_workspace_ids_for_user(
            db,
            entity_id=entity_id,
            user_id=user_id,
            role=None,
        )
        if user_id
        else {str(workspace_id)}
    )

    raw_params = dict(params or {})
    return await runtime_query_entity_agents_action(
        entity_id=entity_id,
        query=str(raw_params.get("query") or raw_params.get("search") or ""),
        statuses=_runtime_string_list(raw_params.get("statuses")),
        categories=_runtime_string_list(raw_params.get("categories")),
        sources=_runtime_string_list(raw_params.get("sources")),
        workspace_ids=_runtime_string_list(raw_params.get("workspace_ids")),
        owner_user_ids=_runtime_string_list(raw_params.get("owner_user_ids")),
        include_templates=_runtime_truthy(raw_params.get("include_templates")),
        created_after=str(raw_params.get("created_after") or ""),
        created_before=str(raw_params.get("created_before") or ""),
        updated_after=str(raw_params.get("updated_after") or ""),
        updated_before=str(raw_params.get("updated_before") or ""),
        deployment_count_min=raw_params.get("deployment_count_min"),
        deployment_count_max=raw_params.get("deployment_count_max"),
        require_schedulable_scope=require_schedulable_scope,
        schedulable_workspace_id=workspace_id,
        schedulable_user_id=user_id,
        viewer_user_id=user_id,
        readable_workspace_ids=readable_workspace_ids,
        limit=_runtime_bounded_int(raw_params.get("limit"), 50, 100, 1),
        offset=_runtime_bounded_int(raw_params.get("offset"), 0, 10_000, 0),
        db=db,
    )


async def runtime_manor_get_dashboard_summary(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> str:
    """Return the entity dashboard summary via the Runtime Manor boundary."""

    from packages.core.services.analytics_service import get_dashboard_stats
    from packages.core.services.workspace_access import (
        readable_workspace_ids_for_user,
        user_can_read_workspace_id,
    )

    if not user_id:
        return json.dumps({"error": "user context is required"})
    readable_workspace_ids = await readable_workspace_ids_for_user(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=None,
    )
    if workspace_id:
        if not await user_can_read_workspace_id(
            db,
            workspace_id=workspace_id,
            entity_id=entity_id,
            user_id=user_id,
            role=None,
        ):
            return json.dumps({"error": "Workspace not found"})
    elif readable_workspace_ids is not None:
        return json.dumps({
            "error": "workspace_id is required for a workspace-scoped dashboard",
        })

    summary = await get_dashboard_stats(db, entity_id, workspace_id=workspace_id)
    if readable_workspace_ids is not None:
        # These aggregates are entity-wide in analytics_service today. Do not
        # expose them from a restricted Workspace dashboard.
        for key in ("documents", "agents", "clients", "staff", "usage"):
            summary.pop(key, None)
    return json.dumps(summary, default=str)


async def runtime_manor_list_workspaces(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> str:
    """List workspaces via the Runtime Manor action boundary."""

    from packages.core.services.entity_service import list_workspaces

    if not user_id and not workspace_id:
        return json.dumps({"error": "user or Workspace context is required"})
    workspaces = await list_workspaces(db, entity_id)
    if user_id:
        from packages.core.services.workspace_access import user_readable_workspace_ids

        readable_ids = await user_readable_workspace_ids(
            db,
            entity_id=entity_id,
            user_id=user_id,
            workspace_ids={str(workspace.id) for workspace in workspaces},
        )
        workspaces = [
            workspace for workspace in workspaces if str(workspace.id) in readable_ids
        ]
    elif workspace_id:
        workspaces = [
            workspace
            for workspace in workspaces
            if str(workspace.id) == str(workspace_id)
        ]
    return json.dumps([
        {"id": w.id, "name": w.name, "category": w.category, "status": w.status}
        for w in workspaces
    ], default=str)


async def runtime_manor_get_workspace(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    runtime_workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get workspace details via the Runtime Manor action boundary."""

    from packages.core.services.workspace_service import get_workspace_full

    workspace_id = str((params or {}).get("workspace_id", "") or "")
    if not await _runtime_user_can_read_workspace(
        db,
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_workspace_id=runtime_workspace_id,
    ):
        return json.dumps({"error": "Workspace not found"})
    ws = await get_workspace_full(db, workspace_id, entity_id)
    if not ws:
        return json.dumps({"error": "Workspace not found"})
    return json.dumps(ws, default=str)


async def runtime_manor_update_workspace(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    runtime_workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Update workspace fields via the Runtime Manor workspace boundary."""

    from packages.core.services.entity_service import update_workspace

    update_params = dict(params or {})
    reviewed = sorted(set(update_params) & _WORKSPACE_REVIEWED_UPDATE_FIELDS)
    if reviewed:
        return json.dumps({
            "error": "Workspace runtime configuration requires an operation draft; nothing was updated.",
            "fields": reviewed,
            "hint": "Use manor(action='workspace', params={action:'operation', params:{action:'create_draft', patches:[{op,payload}]}}). "
                    "Use operating_model.update, budget_policy.update or heartbeat_policy.update as appropriate.",
        })
    workspace_id = update_params.pop("workspace_id", "")
    if user_id:
        from packages.core.services.workspace_access import user_can_manage_workspace

        if not await user_can_manage_workspace(
            db,
            workspace_id=workspace_id,
            user_id=user_id,
        ):
            return json.dumps({"error": "Workspace not found or manage permission is required"})
    elif not runtime_workspace_id or str(workspace_id) != str(runtime_workspace_id):
        return json.dumps({"error": "Workspace not found or manage permission is required"})
    update_params = _runtime_filter_params(update_params, _WORKSPACE_UPDATE_ALLOWED_FIELDS)
    ws = await update_workspace(
        db,
        workspace_id,
        entity_id,
        **update_params,
    )
    await db.commit()
    if not ws:
        return json.dumps({"error": "Workspace not found"})
    return json.dumps({"id": ws.id, "name": ws.name, "updated": True}, default=str)


async def runtime_manor_get_workspace_daily_summary(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str = "",
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get deterministic workspace daily summary via the Runtime boundary."""

    from packages.core.services.workspace_daily_summary_service import (
        get_workspace_daily_summary,
    )

    raw_params = params or {}
    target_workspace_id = raw_params.get("workspace_id") or workspace_id or ""
    if not target_workspace_id:
        return json.dumps({"error": "workspace_id is required"})
    if not await _runtime_user_can_read_workspace(
        db,
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=target_workspace_id,
        runtime_workspace_id=workspace_id,
    ):
        return json.dumps({"error": "Workspace not found"})
    summary = await get_workspace_daily_summary(
        db,
        entity_id,
        target_workspace_id,
        date=raw_params.get("date"),
        timezone_name=raw_params.get("timezone") or raw_params.get("tz") or "UTC",
        limit_per_section=_runtime_bounded_int(
            raw_params.get("limit_per_section"), 8, 25, 1,
        ),
    )
    return json.dumps(summary, default=str)


async def runtime_manor_get_operating_model(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    runtime_workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get a workspace operating model via the Runtime Manor boundary."""

    from packages.core.services.entity_service import get_workspace

    workspace_id = str((params or {}).get("workspace_id", "") or "")
    if not await _runtime_user_can_read_workspace(
        db,
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_workspace_id=runtime_workspace_id,
    ):
        return json.dumps({"error": "Workspace not found"})
    ws = await get_workspace(db, workspace_id, entity_id)
    if not ws:
        return json.dumps({"error": "Workspace not found"})
    return json.dumps({
        "workspace_id": ws.id,
        "operating_model": ws.operating_model,
    }, default=str)


async def runtime_manor_get_workspace_agents(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    runtime_workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get workspace agent-service mappings via the Runtime Manor boundary."""

    from packages.core.services.workspace_service import get_workspace_agent_mappings

    workspace_id = str((params or {}).get("workspace_id", "") or "")
    if not await _runtime_user_can_read_workspace(
        db,
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_workspace_id=runtime_workspace_id,
    ):
        return json.dumps({"error": "Workspace not found"})
    mappings = await get_workspace_agent_mappings(db, workspace_id, entity_id)
    return json.dumps(mappings, default=str)


async def runtime_manor_get_workspace_activity(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    runtime_workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get workspace activity via the Runtime Manor action boundary."""

    from packages.core.services.workspace_service import list_activity

    raw_params = params or {}
    workspace_id = str(raw_params.get("workspace_id", "") or "")
    if not await _runtime_user_can_read_workspace(
        db,
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_workspace_id=runtime_workspace_id,
    ):
        return json.dumps({"error": "Workspace not found"})
    activities = await list_activity(
        db,
        workspace_id,
        entity_id,
        limit=raw_params.get("limit", 20),
        event_type=raw_params.get("event_type"),
    )
    return json.dumps(activities, default=str)


async def runtime_manor_get_workspace_dashboard(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    runtime_workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get workspace dashboard stats via the Runtime Manor boundary."""

    from packages.core.services.workspace_dashboard_service import get_workspace_stats

    workspace_id = str((params or {}).get("workspace_id", "") or "")
    if not await _runtime_user_can_read_workspace(
        db,
        entity_id=entity_id,
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_workspace_id=runtime_workspace_id,
    ):
        return json.dumps({"error": "Workspace not found"})
    stats = await get_workspace_stats(db, entity_id, workspace_id)
    return json.dumps(stats, default=str)


async def runtime_manor_get_entity_info(db: Any, *, entity_id: str) -> str:
    """Get entity info via the Runtime Manor entity boundary."""

    from packages.core.services.entity_service import get_entity

    entity = await get_entity(db, entity_id)
    if not entity:
        return json.dumps({"error": "Entity not found"})
    return json.dumps({
        "id": entity.id,
        "name": entity.name,
        "slug": entity.slug,
    }, default=str)


async def runtime_manor_list_integrations(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    user_id: str = "",
    ready_action: bool = False,
) -> str:
    """List integration and MCP readiness through the Runtime Manor boundary."""

    from sqlalchemy import select

    from packages.core.models.mcp import MCPServer
    from packages.core.services.agent_permission_service import can_use_mcp_server
    from packages.core.services.agent_permission_service import (
        provider_requires_integration_account_registry,
    )
    from packages.core.services.integration_account_service import (
        try_load_runtime_integration_registry,
    )
    from packages.core.services.integration_service import (
        coming_soon_servers,
        get_integration_inventory,
    )
    from packages.core.services.provider_keys import canonical_provider_key

    raw_params = params or {}
    ready_only = (
        ready_action
        or _runtime_truthy(raw_params.get("ready_only"))
        or _runtime_truthy(raw_params.get("usable_only"))
    )
    include_infra = _runtime_truthy(raw_params.get("include_infra"))
    provider_filter = (
        raw_params.get("provider")
        or raw_params.get("server_key")
        or raw_params.get("integration")
    )
    provider_filter = str(provider_filter).strip().lower() if provider_filter else None

    inventory = await get_integration_inventory(
        db,
        entity_id,
        user_id=user_id or None,
    )
    configured_integrations = []
    for item in inventory.get("integrations", []):
        provider = str(item.get("provider") or "")
        if provider_filter and provider != provider_filter:
            continue
        if ready_only and not item.get("ready"):
            continue
        configured_integrations.append({
            "provider": provider,
            "type": item.get("type"),
            "status": item.get("status"),
            "ready": bool(item.get("ready")),
            "healthy": item.get("healthy"),
            "is_default": bool(item.get("is_default", False)),
            "has_credentials": bool(item.get("has_credentials", True)),
        })

    channels = []
    for ch in inventory.get("channels", []):
        key = str(ch.get("key") or "")
        if provider_filter and key != provider_filter and ch.get("required_provider") != provider_filter:
            continue
        if ready_only and not ch.get("ready"):
            continue
        channels.append({
            "key": key,
            "name": ch.get("name"),
            "ready": bool(ch.get("ready")),
            "required_provider": ch.get("required_provider"),
            "needs_integration": bool(ch.get("needs_integration", False)),
            "coming_soon": bool(ch.get("coming_soon", False)),
        })

    query = select(MCPServer).where(MCPServer.status == "active")
    if provider_filter:
        query = query.where(MCPServer.server_key == provider_filter)
    query = query.order_by(MCPServer.name).limit(
        _runtime_bounded_int(raw_params.get("limit"), 80, 200, 1)
    )
    server_rows = list((await db.execute(query)).scalars().all())
    coming_soon = coming_soon_servers()
    non_account_decisions = {}
    for server in server_rows:
        if (
            server.server_key not in coming_soon
            and not provider_requires_integration_account_registry(server.server_key)
        ):
            non_account_decisions[server.server_key] = await can_use_mcp_server(
                db,
                user_id=user_id or "",
                entity_id=entity_id,
                server_key=server.server_key,
                allow_env_fallback=False,
            )
    registry_result = await try_load_runtime_integration_registry(
        db,
        user_id=user_id or "",
        entity_id=entity_id,
        provider_keys=[provider_filter] if provider_filter else None,
    )
    integration_registry = registry_result.registry
    registry_unavailable_reason = (
        "Integration account registry could not be loaded; refusing to infer "
        "account availability. Retry the query."
    )
    mcp_servers = []
    for server in server_rows:
        if server.server_key == "nango" and not include_infra:
            continue
        if server.server_key in coming_soon:
            item = {
                "server_key": server.server_key,
                "name": server.name,
                "auth_type": server.auth_type,
                "ready": False,
                "agent_can_use": False,
                "scope": "none",
                "reason": "Coming soon",
                "coming_soon": True,
            }
        elif (
            integration_registry is None
            and provider_requires_integration_account_registry(server.server_key)
        ):
            item = {
                "server_key": server.server_key,
                "name": server.name,
                "auth_type": server.auth_type,
                "ready": False,
                "agent_can_use": False,
                "scope": "none",
                "reason": registry_unavailable_reason,
                "coming_soon": False,
                "default_account_id": None,
                "account_options": [],
                "registry_status": registry_result.status.value,
            }
        else:
            accounts = (
                list(integration_registry.accounts_for(server.server_key))
                if integration_registry is not None
                else []
            )
            binding = (
                integration_registry.integration(server.server_key)
                if integration_registry is not None
                else None
            )
            requires_explicit_account = bool(
                binding is not None and binding.requires_explicit_account
            )
            decision = non_account_decisions.get(server.server_key)
            if decision is None and not requires_explicit_account:
                decision = await can_use_mcp_server(
                    db,
                    user_id=user_id or "",
                    entity_id=entity_id,
                    server_key=server.server_key,
                    integration_registry=integration_registry,
                    allow_env_fallback=False,
                )
            if requires_explicit_account:
                scopes = {account.scope.value for account in accounts}
                ready = True
                scope = next(iter(scopes)) if len(scopes) == 1 else "mixed"
                reason = (
                    f"The {server.server_key} account registry is incomplete. "
                    "Select one exact known account; implicit default selection "
                    "remains blocked."
                )
                default_account_id = None
            else:
                ready = bool(decision.allowed)
                scope = decision.scope
                reason = decision.reason
                default_account_id = getattr(decision, "account_id", None)
            item = {
                "server_key": server.server_key,
                "name": server.name,
                "auth_type": server.auth_type,
                "ready": ready,
                "agent_can_use": ready,
                "scope": scope,
                "reason": reason,
                "coming_soon": False,
                "default_account_id": default_account_id,
                "account_options": [
                    account.public_option() for account in accounts
                ],
                "registry_status": registry_result.status.value,
            }
            if requires_explicit_account:
                item["requires_explicit_account"] = True
        if ready_only and not item["ready"]:
            continue
        mcp_servers.append(item)

    callable_provider_keys = {
        canonical_provider_key(str(item.get("server_key") or ""))
        for item in mcp_servers
        if item.get("ready")
    }
    callable_provider_keys.update(
        canonical_provider_key(str(item.get("required_provider") or ""))
        for item in channels
        if item.get("ready") and item.get("required_provider")
    )
    if ready_only:
        configured_integrations = [
            item
            for item in configured_integrations
            if canonical_provider_key(str(item.get("provider") or ""))
            in callable_provider_keys
        ]

    return json.dumps({
        "ready_only": ready_only,
        "user_id_provided": bool(user_id),
        "counts": {
            "configured_integrations": len(configured_integrations),
            "ready_configured_integrations": sum(1 for i in configured_integrations if i["ready"]),
            "mcp_servers": len(mcp_servers),
            "ready_mcp_servers": sum(1 for i in mcp_servers if i["ready"]),
            "channels": len(channels),
            "ready_channels": sum(1 for i in channels if i["ready"]),
        },
        "configured_integrations": configured_integrations,
        "mcp_servers": mcp_servers,
        "account_registry_status": registry_result.status.value,
        "account_registry_errors": list(registry_result.errors),
        "account_registry": [
            {
                "provider": integration.provider,
                "default_account_id": integration.default_account_id,
                **(
                    {"requires_explicit_account": True}
                    if integration.requires_explicit_account
                    else {}
                ),
                "account_count": len(integration.accounts),
                "account_options": [
                    account.public_option() for account in integration.accounts
                ],
            }
            for integration in (
                integration_registry.integrations
                if integration_registry is not None
                else ()
            )
            if integration.connected
            and (
                not ready_only
                or integration.provider in callable_provider_keys
            )
        ],
        "channels": channels,
        "note": (
            "MCP readiness and account_registry are scoped to the current "
            "user/entity and do not use shared env fallback. account_registry "
            "lists connected accounts; defaults are priority only. When "
            "requires_explicit_account is true, omission is blocked because "
            "the registry snapshot is incomplete. When "
            "ready_only is true, only providers proven ready by an MCP or "
            "registered channel call path are included."
        ),
    }, ensure_ascii=False, default=str)


async def runtime_manor_create_scheduled_job(
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    caller_agent_id: str = "",
    caller_agent_subscription_id: str | None = None,
    user_id: str = "",
    workspace_id: str = "",
    conversation_id: str = "",
    task_id: str = "",
) -> str:
    """Create a scheduled job via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.scheduling import runtime_create_scheduled_job_action

    raw_params = dict(params or {})
    return await runtime_create_scheduled_job_action(
        entity_id=entity_id,
        name=str(raw_params.get("name") or ""),
        schedule_kind=str(raw_params.get("schedule_kind") or "cron"),
        payload_message=str(raw_params.get("payload_message") or ""),
        cron_expr=str(raw_params.get("cron_expr") or ""),
        every_seconds=raw_params.get("every_seconds") or 0,
        run_at=str(raw_params.get("run_at") or ""),
        agent_id=str(raw_params.get("agent_id") or ""),
        caller_agent_id=caller_agent_id,
        caller_agent_subscription_id=caller_agent_subscription_id,
        timezone_str=str(raw_params.get("timezone") or "UTC"),
        workspace_id=(
            workspace_id
            or (str(raw_params.get("workspace_id") or "") if user_id else "")
            or None
        ),
        conversation_id=conversation_id or str(raw_params.get("conversation_id") or "") or None,
        user_id=user_id or None,
        deliver_to=raw_params.get("deliver_to"),
        # "here" is the runtime's conversation, never one named in params.
        origin_conversation_id=conversation_id or None,
        execution_target=raw_params.get("execution_target"),
        output_kind=str(raw_params.get("output_kind") or ""),
        file_kind=str(raw_params.get("file_kind") or ""),
        artifact_kind=str(raw_params.get("artifact_kind") or ""),
        requires_generated_file=raw_params.get("requires_generated_file"),
        requires_file_deliverable=raw_params.get("requires_file_deliverable"),
        max_turns=raw_params.get("max_turns"),
    )


async def runtime_manor_list_scheduled_jobs(
    db: Any = None,
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    runtime_kwargs: Mapping[str, Any] | None = None,
) -> str:
    """List scheduled jobs via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.scheduling import (
        runtime_query_scheduled_jobs_action,
    )

    raw_params = dict(params or {})
    return await runtime_query_scheduled_jobs_action(
        entity_id=entity_id,
        user_id=user_id,
        runtime_workspace_id=workspace_id,
        query=str(raw_params.get("query") or raw_params.get("search") or ""),
        workspace_id=str(raw_params.get("workspace_id") or ""),
        workspace_ids=_runtime_string_list(raw_params.get("workspace_ids")),
        enabled_only=_runtime_truthy(raw_params.get("enabled_only")),
        statuses=_runtime_string_list(raw_params.get("statuses")),
        agent_id=str(raw_params.get("agent_id") or ""),
        agent_ids=_runtime_string_list(raw_params.get("agent_ids")),
        schedule_kinds=_runtime_string_list(raw_params.get("schedule_kinds")),
        job_types=_runtime_string_list(raw_params.get("job_types")),
        execution_types=_runtime_string_list(raw_params.get("execution_types")),
        last_statuses=_runtime_string_list(raw_params.get("last_statuses")),
        created_after=str(raw_params.get("created_after") or ""),
        created_before=str(raw_params.get("created_before") or ""),
        updated_after=str(raw_params.get("updated_after") or ""),
        updated_before=str(raw_params.get("updated_before") or ""),
        last_run_after=str(raw_params.get("last_run_after") or ""),
        last_run_before=str(raw_params.get("last_run_before") or ""),
        next_run_after=str(raw_params.get("next_run_after") or ""),
        next_run_before=str(raw_params.get("next_run_before") or ""),
        consecutive_errors_min=raw_params.get("consecutive_errors_min"),
        consecutive_errors_max=raw_params.get("consecutive_errors_max"),
        limit=_runtime_bounded_int(raw_params.get("limit"), 50, 200, 1),
        offset=_runtime_bounded_int(raw_params.get("offset"), 0, 10_000, 0),
        db=db,
        runtime_kwargs=runtime_kwargs,
    )


async def runtime_manor_cancel_scheduled_job(
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    runtime_kwargs: Mapping[str, Any] | None = None,
) -> str:
    """Cancel a scheduled job via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.scheduling import runtime_cancel_scheduled_job_action

    return await runtime_cancel_scheduled_job_action(
        entity_id=entity_id,
        job_id=str(dict(params or {}).get("job_id") or ""),
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_kwargs=runtime_kwargs,
    )


async def runtime_manor_toggle_scheduled_job(
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    runtime_kwargs: Mapping[str, Any] | None = None,
) -> str:
    """Toggle a scheduled job via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.scheduling import runtime_toggle_scheduled_job_action

    raw_params = dict(params or {})
    enabled_value = raw_params.get("enabled", True)
    return await runtime_toggle_scheduled_job_action(
        entity_id=entity_id,
        job_id=str(raw_params.get("job_id") or ""),
        enabled=enabled_value if isinstance(enabled_value, bool) else _runtime_truthy(enabled_value),
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_kwargs=runtime_kwargs,
    )


async def runtime_manor_update_scheduled_job(
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    runtime_kwargs: Mapping[str, Any] | None = None,
) -> str:
    """Change a scheduled job via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.scheduling import runtime_update_scheduled_job_action

    raw_params = dict(params or {})
    return await runtime_update_scheduled_job_action(
        entity_id=entity_id,
        job_id=str(raw_params.get("job_id") or ""),
        changes=raw_params,
        user_id=user_id,
        workspace_id=workspace_id,
        runtime_kwargs=runtime_kwargs,
    )


async def runtime_manor_run_scheduled_job_now(
    *,
    entity_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    runtime_kwargs: dict[str, Any] | None = None,
) -> str:
    """Run a scheduled job immediately via the Runtime Manor action boundary."""

    from packages.core.ai.runtime.scheduling import runtime_run_scheduled_job_now_action

    return await runtime_run_scheduled_job_now_action(
        entity_id=entity_id,
        job_id=str(dict(params or {}).get("job_id") or ""),
        runtime_kwargs=runtime_kwargs,
        user_id=user_id,
        workspace_id=workspace_id,
    )


async def runtime_manor_list_notifications(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    user_id: str | None = None,
) -> str:
    """List notifications via the Runtime Manor communication boundary."""

    from packages.core.services.notification_service import list_notifications
    from packages.core.permissions import resolve_effective_user_role_name
    from packages.core.services.workspace_access import (
        readable_workspace_ids_for_user,
    )

    if not user_id:
        return json.dumps({"error": "user_id_required"})
    raw_params = _runtime_filter_params(params, _NOTIFICATION_LIST_ALLOWED_FIELDS)
    role = await resolve_effective_user_role_name(
        db,
        user_id=user_id,
        entity_id=entity_id,
    )
    readable_workspace_ids = await readable_workspace_ids_for_user(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=role,
    )
    if readable_workspace_ids is not None:
        raw_params["restricted_workspace_entity_ids"] = [entity_id]
        raw_params["readable_workspace_ids"] = sorted(readable_workspace_ids)
    notifs, total = await list_notifications(db, entity_id, user_id, **raw_params)
    return json.dumps({
        "total": total,
        "notifications": [
        {"id": n.id, "title": n.title, "read": n.read_at is not None}
        for n in notifs
        ],
    }, default=str)


async def runtime_chat_history_reader(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None,
    workspace_ids: Any = (),
    conversation_id: str | None = None,
    shared_run: bool = False,
) -> Any:
    """Who reads, narrowed by who else will see this turn's answer.

    The stored conversation decides as well as the tool context, so a shared
    conversation stays narrow even when the context carries no Workspace.
    """

    from packages.core.services.chat_history_access import ChatHistoryInvalid, ChatHistoryReader
    from packages.core.services.runtime_authorization import collaborator

    if not user_id:
        raise ChatHistoryInvalid("Chat records can only be read for a signed-in person.")
    if await collaborator.is_runtime_collaborator(user_id, entity_id):
        raise ChatHistoryInvalid("Chat records are not available to external collaborators.")
    workspace_id = await runtime_turn_audience(
        db, entity_id=entity_id, workspace_ids=workspace_ids, conversation_id=conversation_id, shared_run=shared_run,
    )
    return ChatHistoryReader(user_id=user_id, entity_id=entity_id, workspace_id=workspace_id)


async def runtime_turn_audience(
    db: Any,
    *,
    entity_id: str,
    workspace_ids: Any = (),
    conversation_id: str | None = None,
    shared_run: bool = False,
) -> str | None:
    """The one Workspace whose people see this turn's answer, or None for the speaker alone.

    Raises ChatHistoryInvalid when the audience is unclear, and
    ChatHistoryUnscopedRun for a Task or Workflow without a Workspace.
    """

    from sqlalchemy import select

    from packages.core.models.task import Conversation
    from packages.core.services.chat_history_access import ChatHistoryInvalid, ChatHistoryUnscopedRun
    from packages.core.services.conversation_records import CHANNEL_HISTORY_CHANNELS

    scopes = {str(value) for value in workspace_ids if value}
    if conversation_id:
        conversation = await db.scalar(select(Conversation).where(
            Conversation.id == conversation_id, Conversation.entity_id == entity_id,
        ))
        if conversation is not None:
            if (conversation.channel or "").lower() in CHANNEL_HISTORY_CHANNELS:
                raise ChatHistoryInvalid("Chat records cannot be read from an external channel.")
            if conversation.workspace_id:
                scopes.add(conversation.workspace_id)
            if conversation.thread_ref_kind == "task":
                shared_run = True
                if not conversation.workspace_id:
                    raise ChatHistoryUnscopedRun("Chat records in a Task or Workflow require a Workspace scope.")
    if len(scopes) > 1:
        raise ChatHistoryInvalid("This turn belongs to more than one Workspace, so chat records stay closed.")
    if shared_run and not scopes:
        raise ChatHistoryUnscopedRun("Chat records in a Task or Workflow require a Workspace scope.")
    return next(iter(scopes), None)


async def _runtime_chat_history_answer(
    db: Any,
    call: Any,
    *,
    entity_id: str,
    user_id: str | None,
    params: Mapping[str, Any] | None,
    workspace_ids: Any,
    conversation_id: str | None,
    shared_run: bool = False,
) -> str:
    from packages.core.services.chat_history_access import (
        ChatHistoryInvalid,
        ChatHistoryNotFound,
        ChatHistoryQueryTooBroad,
    )

    try:
        reader = await runtime_chat_history_reader(
            db, entity_id=entity_id, user_id=user_id, workspace_ids=workspace_ids, conversation_id=conversation_id,
            shared_run=shared_run,
        )
        return json.dumps(await call(reader, dict(params or {})), ensure_ascii=False, default=str)
    except (ChatHistoryInvalid, ChatHistoryNotFound, ChatHistoryQueryTooBroad) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


async def runtime_manor_list_conversations(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    workspace_ids: Any = (),
    conversation_id: str | None = None,
    shared_run: bool = False,
) -> str:
    """List the conversations this person may read, within this turn's audience."""

    from packages.core.services.chat_history_access import list_conversation_sources

    async def call(reader: Any, args: dict[str, Any]) -> dict[str, Any]:
        return await list_conversation_sources(
            db, reader, kind=args.get("kind"), workspace_id=args.get("workspace_id"), limit=args.get("limit"),
        )

    return await _runtime_chat_history_answer(
        db, call, entity_id=entity_id, user_id=user_id, params=params,
        workspace_ids=workspace_ids, conversation_id=conversation_id,
        shared_run=shared_run,
    )


async def runtime_manor_search_conversation_messages(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    workspace_ids: Any = (),
    conversation_id: str | None = None,
    shared_run: bool = False,
) -> str:
    """Search messages across the conversations this person may read."""

    from packages.core.services.chat_history_access import search_messages

    async def call(reader: Any, args: dict[str, Any]) -> dict[str, Any]:
        return await search_messages(
            db, reader, query=args.get("query") or "", kind=args.get("kind"),
            conversation_id=args.get("conversation_id"), workspace_id=args.get("workspace_id"),
            sender_user_id=args.get("sender_user_id"), after=args.get("after"), before=args.get("before"),
            cursor=args.get("cursor"), limit=args.get("limit"),
        )

    return await _runtime_chat_history_answer(
        db, call, entity_id=entity_id, user_id=user_id, params=params,
        workspace_ids=workspace_ids, conversation_id=conversation_id,
        shared_run=shared_run,
    )


async def runtime_manor_read_conversation_messages(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    workspace_ids: Any = (),
    conversation_id: str | None = None,
    shared_run: bool = False,
) -> str:
    """Read messages of one conversation this person may read."""

    from packages.core.services.chat_history_access import read_messages

    async def call(reader: Any, args: dict[str, Any]) -> dict[str, Any]:
        return await read_messages(
            db, reader, kind=args.get("kind") or "", conversation_id=args.get("conversation_id") or "",
            around_message_id=args.get("around_message_id"), before=args.get("before"),
            after=args.get("after"), limit=args.get("limit"),
        )

    return await _runtime_chat_history_answer(
        db, call, entity_id=entity_id, user_id=user_id, params=params,
        workspace_ids=workspace_ids, conversation_id=conversation_id,
        shared_run=shared_run,
    )


async def runtime_manor_read_memory(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    runtime_envelope: Any = None,
) -> str:
    """Read one memory layer file this turn may see."""
    from packages.core.memory.layer_prompt import speaker_is_collaborator
    from packages.core.memory.layers import (
        memory_scope_has_speaker_in_workspace, memory_turn_scope, read_memory_layer,
    )

    args = dict(params or {})
    scope = memory_turn_scope(runtime_envelope, user_id=user_id)
    if memory_scope_has_speaker_in_workspace(scope):
        scope = memory_turn_scope(runtime_envelope, user_id=user_id, collaborator=await speaker_is_collaborator(
            db, entity_id=entity_id, user_id=scope.speaker_id,
        ))
    result = await read_memory_layer(
        db, scope, entity_id=entity_id, layer=str(args.get("layer") or "").strip(),
        workspace_id=str(args.get("workspace_id") or "").strip() or None,
        user_id=str(args.get("user_id") or "").strip() or None,
    )
    return json.dumps(result, ensure_ascii=False)


async def runtime_manor_recall(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    runtime_envelope: Any = None,
    workspace_ids: Any = (),
    conversation_id: str | None = None,
    shared_run: bool = False,
) -> str:
    """Search memory, chat, Knowledge and decisions this turn may read, in one call."""
    from packages.core.memory.layer_prompt import speaker_is_collaborator
    from packages.core.memory.layers import memory_scope_has_speaker_in_workspace, memory_turn_scope
    from packages.core.services.chat_history_access import UNTRUSTED_NOTE
    from packages.core.services.recall import SOURCES, TOOL, recall, recall_scope

    args = dict(params or {})
    query = str(args.get("query") or "").strip()
    if not 2 <= len(query) <= 500:
        return json.dumps({"error": "query must be 2 to 500 characters"})
    named = args.get("sources")
    named = [named] if isinstance(named, str) else list(named or [])
    # A hit's source names one decision; either spelling selects the source.
    named = ["decisions" if s == "decision" else s for s in named]
    sources = [s for s in named if s in SOURCES] or None
    memory = memory_turn_scope(runtime_envelope, user_id=user_id)
    if memory_scope_has_speaker_in_workspace(memory):
        memory = memory_turn_scope(runtime_envelope, user_id=user_id, collaborator=await speaker_is_collaborator(
            db, entity_id=entity_id, user_id=memory.speaker_id,
        ))
    scope = await recall_scope(
        db, entity_id=entity_id, user_id=user_id, memory=memory,
        stated_workspace_id=next((str(w) for w in workspace_ids if w), None) or memory.workspace_id,
        workspace_ids=workspace_ids, conversation_id=conversation_id, shared_run=shared_run,
        person_in_chat=bool(memory.speaker_id), unscoped_run_keeps_sources=True,
    )
    if scope is None:
        return json.dumps({"error": "Records cannot be searched from this conversation."})
    try:
        limit = max(1, min(int(args.get("limit") or TOOL.per_source), TOOL.per_source))
    except (TypeError, ValueError):
        limit = TOOL.per_source
    result = await recall(
        db, scope, query, mode=TOOL, sources=sources, after=args.get("after"), before=args.get("before"),
        limit=limit,
    )
    skipped = list(result.skipped)
    if scope.chat_reader is None and "chat" not in scope.denied and (sources is None or "chat" in sources):
        skipped.append({"source": "chat", "reason": "closed in this conversation"})
    return json.dumps({
        "query": result.query, "terms": result.terms, "hits": [hit.as_dict() for hit in result.hits],
        "skipped": skipped, "note": UNTRUSTED_NOTE,
    }, ensure_ascii=False, default=str)


async def runtime_file_chat_mentions(
    db: Any,
    *,
    entity_id: str,
    user_id: str | None,
    file_name: str,
    after: Any = None,
    workspace_ids: Any = (),
    conversation_id: str | None = None,
    shared_run: bool = False,
) -> list[dict[str, Any]]:
    """Chat messages naming a file, for the turn that opened it; empty when chat stays closed."""

    from sqlalchemy import select

    from packages.core.models.user import UserMembership
    from packages.core.permissions import Permission, user_has_effective_permission
    from packages.core.services.chat_history_access import (
        ChatHistoryInvalid,
        ChatHistoryQueryTooBroad,
        file_mentions,
    )

    try:
        reader = await runtime_chat_history_reader(
            db, entity_id=entity_id, user_id=user_id, workspace_ids=workspace_ids, conversation_id=conversation_id,
            shared_run=shared_run,
        )
        role = await db.scalar(select(UserMembership.role).where(
            UserMembership.user_id == reader.user_id, UserMembership.entity_id == entity_id,
            UserMembership.status == "active",
        ))
        if not await user_has_effective_permission(db, reader.user_id, entity_id, role, Permission.CHAT_USE):
            return []
        return await file_mentions(db, reader, file_name=file_name, after=after)
    except (ChatHistoryInvalid, ChatHistoryQueryTooBroad):
        return []


async def runtime_manor_send_email(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    workspace_id: str = "",
    conversation_id: str | None = None,
) -> str:
    """Send an email via configured channels or platform SMTP."""

    import html

    from sqlalchemy import select

    from packages.core.models.channel import ChannelConfig

    raw_params = dict(params or {})
    to_addr = (
        raw_params.get("to")
        or raw_params.get("recipient")
        or raw_params.get("recipient_email")
        or raw_params.get("to_address")
    )
    subject = raw_params.get("subject") or raw_params.get("title") or ""
    content = (
        raw_params.get("content")
        or raw_params.get("body")
        or raw_params.get("text")
        or raw_params.get("message")
        or ""
    )
    html_content = raw_params.get("html_content") or raw_params.get("html")
    if not to_addr:
        return json.dumps({"error": "recipient email is required"})
    if not subject:
        return json.dumps({"error": "subject is required"})
    if not content and not html_content:
        return json.dumps({"error": "content/body is required"})

    # ``to_addr`` may be a single address or a list. Normalize once so BOTH
    # send paths (connected channel account + platform SMTP) fan out one
    # clean single-recipient message per address — a stringified list in the
    # To header is what Gmail refuses at RCPT with 555 5.5.2.
    from packages.core.services.email_service import _normalize_recipients

    recipients = _normalize_recipients(to_addr)
    if not recipients:
        return json.dumps({"error": "recipient email is required"})

    integration_account_id = str(
        raw_params.get("integration_account_id") or ""
    ).strip()
    channel_config_id = raw_params.get("channel_config_id")
    target_workspace_id = raw_params.get("workspace_id") or workspace_id
    if not html_content and content:
        html_content = "<p>" + html.escape(str(content)).replace("\n", "<br>") + "</p>"

    if integration_account_id:
        q = select(ChannelConfig).where(
            ChannelConfig.entity_id == entity_id,
            ChannelConfig.channel_type == "email",
            ChannelConfig.status == "active",
            ChannelConfig.config["integration_id"].astext == integration_account_id,
        )
        if target_workspace_id:
            q = q.where(
                (ChannelConfig.workspace_id == target_workspace_id)
                | (ChannelConfig.workspace_id.is_(None))
            )
        else:
            q = q.where(ChannelConfig.workspace_id.is_(None))
        selected_config = (await db.execute(q.limit(1))).scalar_one_or_none()
        if not selected_config:
            return json.dumps({
                "error": "selected_email_account_unavailable",
                "message": (
                    "The selected email account is not connected, active, or "
                    "available in this workspace."
                ),
                "integration_account_id": integration_account_id,
            })
        channel_config_id = selected_config.id
    elif not channel_config_id:
        q = select(ChannelConfig).where(
            ChannelConfig.entity_id == entity_id,
            ChannelConfig.channel_type == "email",
            ChannelConfig.status == "active",
        )
        if target_workspace_id:
            q = q.where(
                (ChannelConfig.workspace_id == target_workspace_id)
                | (ChannelConfig.workspace_id.is_(None))
            )
        else:
            q = q.where(ChannelConfig.workspace_id.is_(None))
        configs = list((await db.execute(
            q.order_by(ChannelConfig.workspace_id.desc().nullslast(), ChannelConfig.created_at.desc())
        )).scalars().all())
        if configs:
            channel_config_id = configs[0].id

    if channel_config_id:
        from packages.core.services.channel_service import send_message

        # Fan out per-recipient: one send_message call per address so each
        # message carries a single clean To (channel_service._send_email sets
        # ``msg["To"] = to`` with no fan-out of its own) and one refused
        # recipient can't take down the batch.
        delivered: list[str] = []
        failed: list[dict[str, str]] = []
        message_log_ids: list[str] = []
        for addr in recipients:
            log = await send_message(
                db,
                entity_id,
                channel_config_id=channel_config_id,
                to_address=addr,
                subject=str(subject),
                content=str(content or ""),
                html_content=str(html_content or ""),
                conversation_id=conversation_id,
            )
            # Each accepted external send has its own durable receipt.
            await db.commit()
            message_log_ids.append(log.id)
            if log.status == "sent":
                delivered.append(addr)
            else:
                failed.append({"to": addr, "error": log.error_message or "unknown error"})
        return json.dumps({
            "sent": len(delivered) > 0,
            "status": (
                "sent" if delivered and not failed
                else "partial" if delivered
                else "failed"
            ),
            "delivery": "channel_account",
            "channel_config_id": channel_config_id,
            "integration_account_id": integration_account_id or None,
            "to": recipients,
            "subject": subject,
            "total": len(recipients),
            "delivered": len(delivered),
            "failed": failed,
            "message_log_ids": message_log_ids,
        }, default=str)

    from packages.core.services.email_service import _render, send_bulk_email

    # Platform-SMTP fallback — same per-recipient fan-out. Wrap the body in
    # the branded template exactly like ``send_common_email`` did.
    await release_read_transaction(db)
    wrapped_html = _render("common", content=str(html_content or content))
    result = await send_bulk_email(recipients, str(subject), wrapped_html)
    return json.dumps({
        "sent": result["sent"] > 0,
        "status": (
            "sent" if result["sent"] and not result["failed"]
            else "partial" if result["sent"]
            else "failed"
        ),
        "delivery": "platform_smtp",
        "to": recipients,
        "subject": subject,
        "total": result["total"],
        "delivered": result["sent"],
        "failed": result["failed"],
    }, default=str)


async def runtime_manor_list_channel_bindings(
    db: Any, *, entity_id: str, user_id: str,
) -> str:
    """List channel bindings via the Runtime Manor communication boundary."""

    from packages.core.services.integration_service import list_channel_bindings

    rows = await list_channel_bindings(db, entity_id, user_id)
    return json.dumps(rows, default=str)


async def runtime_manor_bind_channel(
    db: Any,
    *,
    entity_id: str,
    user_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Bind a channel to an agent via the Runtime Manor boundary."""

    from packages.core.services.integration_service import upsert_channel_binding

    raw_params = params or {}
    cc_id = raw_params.get("channel_config_id")
    if not cc_id:
        return json.dumps({"error": "channel_config_id is required"})
    try:
        ch = await upsert_channel_binding(
            db,
            entity_id=entity_id,
            user_id=user_id,
            channel_config_id=cc_id,
            agent_id=raw_params.get("agent_id"),
        )
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    await db.commit()
    return json.dumps({
        "channel_id": ch.id,
        "channel_config_id": cc_id,
        "agent_id": ch.agent_id,
        "status": ch.status,
    })


async def runtime_manor_unbind_channel(
    db: Any,
    *,
    entity_id: str,
    user_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Remove a channel binding via the Runtime Manor boundary."""

    from packages.core.services.integration_service import delete_channel_binding

    ch_id = (params or {}).get("channel_id")
    if not ch_id:
        return json.dumps({"error": "channel_id is required"})
    removed = await delete_channel_binding(db, entity_id, user_id, ch_id)
    if not removed:
        return json.dumps({"error": "Channel binding not found"})
    await db.commit()
    return json.dumps({"channel_id": ch_id, "unbound": True})


async def runtime_manor_list_staff(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """List staff via the Runtime Manor team boundary."""

    from packages.core.services.people_service import list_staff

    raw_params = params or {}
    cache_params = {
        "department": raw_params.get("department"),
        "role": raw_params.get("role"),
        "kind": raw_params.get("kind"),
        "search": raw_params.get("search") or raw_params.get("query"),
        "email": raw_params.get("email"),
        "limit": _runtime_bounded_int(raw_params.get("limit"), 20, 50, 1),
        "offset": _runtime_bounded_int(raw_params.get("offset"), 0, 10_000, 0),
        "detail": "details" if _runtime_want_details(raw_params) else "summary",
    }
    cached = await _runtime_manor_get_cached_read(entity_id, "list_staff", cache_params)
    if cached is not None:
        return cached
    members_all = await list_staff(
        db,
        entity_id,
        department=cache_params["department"],
        role=cache_params["role"],
        kind=cache_params["kind"],
        search=cache_params["search"],
        email=cache_params["email"],
    )
    start = cache_params["offset"]
    end = start + cache_params["limit"]
    members = members_all[start:end]
    result = json.dumps({
        "total": len(members_all),
        "count": len(members),
        "limit": cache_params["limit"],
        "offset": cache_params["offset"],
        "next_offset": end if end < len(members_all) else None,
        "has_more": end < len(members_all),
        "assignment_hint": (
            "Use staff[].assignment_id as assignee_id for create_task/assign_task; "
            "staff_id and assignee_email are also accepted."
        ),
        "staff": [
            _runtime_staff_summary(
                s,
                details=cache_params["detail"] == "details",
                include_assignment=True,
            )
            for s in members
        ],
    }, default=str)
    await _runtime_manor_set_cached_read(entity_id, "list_staff", cache_params, result)
    return result


async def runtime_manor_get_staff(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get staff details via the Runtime Manor team boundary."""

    from packages.core.services.people_service import get_staff_member

    s = await get_staff_member(db, (params or {}).get("staff_id", ""), entity_id)
    if not s:
        return json.dumps({"error": "Staff member not found"})
    meta = s.meta or {}
    return json.dumps({
        "id": s.id,
        "name": s.name,
        "email": s.email,
        "phone": s.phone,
        "kind": getattr(s, "kind", None),
        "title": s.title,
        "role_id": s.role_id,
        "department_id": s.department_id,
        "skills": s.skills or [],
        "service_categories": getattr(s, "service_categories", None) or [],
        "company_name": getattr(s, "company_name", None),
        "tax_id": getattr(s, "tax_id", None),
        "billing_rate": float(s.billing_rate) if getattr(s, "billing_rate", None) is not None else None,
        "billing_currency": getattr(s, "billing_currency", None),
        "meta": meta,
        "status": s.status,
    }, default=str)


async def runtime_manor_list_roles(db: Any, *, entity_id: str) -> str:
    """List staff roles via the Runtime Manor team boundary."""

    from sqlalchemy import func, select

    from packages.core.models.staff import Staff
    from packages.core.services.staff_service import list_roles

    cache_params = {"compact": True}
    cached = await _runtime_manor_get_cached_read(entity_id, "list_roles", cache_params)
    if cached is not None:
        return cached
    roles = await list_roles(db, entity_id)
    out = []
    for r in roles:
        cnt = (await db.execute(
            select(func.count())
            .select_from(Staff)
            .where(Staff.role_id == r.id, Staff.deleted_at.is_(None))
        )).scalar() or 0
        out.append({
            "id": r.id,
            "name": r.name,
            "permissions": list(r.permissions or []),
            "is_default": bool(r.is_default),
            "staff_count": int(cnt),
        })
    result = json.dumps({"total": len(out), "roles": out}, default=str)
    await _runtime_manor_set_cached_read(entity_id, "list_roles", cache_params, result)
    return result


async def runtime_manor_list_clients(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """List clients via the Runtime Manor CRM boundary."""

    from packages.core.services.people_service import list_clients

    raw_params = params or {}
    clients, total = await list_clients(
        db,
        entity_id,
        search=raw_params.get("search"),
        status=raw_params.get("status"),
        limit=int(raw_params.get("limit", 100)),
        offset=int(raw_params.get("offset", 0)),
    )
    return json.dumps({
        "total": total,
        "items": [
            {
                "id": c.id,
                "name": c.name,
                "email": c.email,
                "phone": c.phone,
                "status": c.status,
            }
            for c in clients
        ],
    }, default=str)


async def runtime_manor_get_client(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get client details via the Runtime Manor CRM boundary."""

    from packages.core.services.people_service import get_client

    c = await get_client(db, (params or {}).get("client_id", ""), entity_id)
    if not c:
        return json.dumps({"error": "Client not found"})
    return json.dumps({
        "id": c.id,
        "name": c.name,
        "email": c.email,
        "phone": c.phone,
        "address": c.address,
        "metadata": c.meta or {},
        "status": c.status,
    }, default=str)


async def runtime_manor_create_client(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Create a client via the Runtime Manor CRM boundary."""

    from packages.core.services.people_service import create_client

    create_params = dict(params or {})
    if "metadata" in create_params:
        create_params["meta"] = create_params.pop("metadata")
    create_params = _runtime_filter_params(create_params, _CLIENT_FIELDS)
    c = await create_client(db, entity_id, **create_params)
    await db.commit()
    return json.dumps({"id": c.id, "name": c.name, "created": True}, default=str)


async def runtime_manor_update_client(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Update a client via the Runtime Manor CRM boundary."""

    from packages.core.services.people_service import update_client

    update_params = dict(params or {})
    if "metadata" in update_params:
        update_params["meta"] = update_params.pop("metadata")
    client_id = update_params.pop("client_id", "")
    update_params = _runtime_filter_params(update_params, _CLIENT_FIELDS)
    c = await update_client(
        db,
        client_id,
        entity_id,
        **update_params,
    )
    await db.commit()
    if not c:
        return json.dumps({"error": "Client not found"})
    return json.dumps({"id": c.id, "updated": True}, default=str)


async def runtime_manor_delete_client(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Delete a client via the Runtime Manor CRM boundary."""

    from packages.core.services.people_service import delete_client

    ok = await delete_client(db, (params or {}).get("client_id", ""), entity_id)
    await db.commit()
    return json.dumps({"deleted": bool(ok)}, default=str)


async def runtime_manor_list_orders(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """List orders via the Runtime Manor commerce boundary."""

    from packages.core.services.order_service import list_orders

    raw_params = params or {}
    orders = await list_orders(
        db,
        entity_id,
        status=raw_params.get("status"),
        limit=int(raw_params.get("limit", 100)),
        offset=int(raw_params.get("offset", 0)),
    )
    return json.dumps([
        {
            "id": o.id,
            "order_number": getattr(o, "order_number", None),
            "status": o.status,
            "total": float(o.total) if getattr(o, "total", None) is not None else None,
        }
        for o in orders
    ], default=str)


async def runtime_manor_get_order(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Get order details via the Runtime Manor commerce boundary."""

    from packages.core.services.order_service import get_order

    o = await get_order(db, entity_id, (params or {}).get("order_id", ""))
    if not o:
        return json.dumps({"error": "Order not found"})
    return json.dumps({
        "id": o.id,
        "order_number": getattr(o, "order_number", None),
        "status": o.status,
        "total": float(o.total) if getattr(o, "total", None) is not None else None,
        "client_id": getattr(o, "client_id", None),
        "notes": getattr(o, "notes", None),
    }, default=str)


async def runtime_manor_create_order(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
    user_id: str | None = None,
) -> str:
    """Create an order via the Runtime Manor commerce boundary."""

    from packages.core.services.order_service import create_order

    create_params = _runtime_filter_params(params, _ORDER_CREATE_ALLOWED_FIELDS)
    o = await create_order(db, entity_id, user_id or "system", **create_params)
    await db.commit()
    return json.dumps({
        "id": o.id,
        "order_number": getattr(o, "order_number", None),
        "created": True,
    }, default=str)


async def runtime_manor_update_order(
    db: Any,
    *,
    entity_id: str,
    params: Mapping[str, Any] | None = None,
) -> str:
    """Update an order via the Runtime Manor commerce boundary."""

    from packages.core.services.order_service import update_order

    update_params = dict(params or {})
    order_id = update_params.pop("order_id", "")
    update_params = _runtime_filter_params(update_params, _ORDER_UPDATE_ALLOWED_FIELDS)
    o = await update_order(
        db,
        entity_id,
        order_id,
        **update_params,
    )
    await db.commit()
    if not o:
        return json.dumps({"error": "Order not found"})
    return json.dumps({"id": o.id, "updated": True}, default=str)
