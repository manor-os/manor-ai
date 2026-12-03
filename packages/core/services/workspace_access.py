"""Workspace visibility helpers.

Runtime resolution decides which tools/context are bound to a workspace; these
helpers decide whether the acting user can see that workspace in the first
place.
"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from packages.core.models.base import generate_ulid
from packages.core.models.staff import Staff, StaffRole
from packages.core.models.user import User, UserMembership
from packages.core.models.workspace import Workspace, WorkspaceStaff
from packages.core.permissions import Permission, has_permission, user_staff_role_assignment


WORKSPACE_ACCESS_MODE_KEY = "access_mode"
WORKSPACE_ACCESS_MODE_ENTITY_VISIBLE = "entity_visible"
WORKSPACE_ACCESS_MODE_MEMBERS_ONLY = "members_only"
WORKSPACE_ACCESS_MODES = {
    WORKSPACE_ACCESS_MODE_ENTITY_VISIBLE,
    WORKSPACE_ACCESS_MODE_MEMBERS_ONLY,
}
# Match workspace_access_mode's str.strip(); SQL trim defaults to ASCII spaces.
_ACCESS_MODE_STRIP_CHARS = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
ENTITY_ADMIN_ROLES = {"owner", "admin"}
ENTITY_WORKSPACE_READ_ROLES = {"owner", "admin", "member", "viewer"}
WORKSPACE_ARTIFACT_WRITE_ROLES = {"owner", "editor", "contributor"}
# Workspace-level roles that may read but never create/modify workspace content.
WORKSPACE_READONLY_ROLES = {"viewer"}


async def set_link_columns(db: AsyncSession, row: UserMembership | WorkspaceStaff, **values: Any) -> None:
    """Write bookkeeping columns (Staff link, primary flag) without touching updated_at.

    A grant's issuer fingerprint hashes the issuer's membership and seat,
    updated_at included, so a deactivate/reactivate cycle still voids it. A
    link backfill is not an authority change and must not void every grant
    the person issued. Authority columns (role, status, expiry, deletion) are
    assigned normally by callers and still bump updated_at.
    """
    changed = {key: value for key, value in values.items() if getattr(row, key) != value}
    if not changed:
        return
    model = type(row)
    if row.id is None or row not in db or row in db.new:
        for key, value in changed.items():
            setattr(row, key, value)
        return
    # Naming updated_at in SET keeps TimestampMixin's onupdate from firing.
    await db.execute(
        update(model)
        .where(model.id == row.id)
        .values(**changed, updated_at=model.updated_at)
        .execution_options(synchronize_session=False)
    )
    for key, value in changed.items():
        set_committed_value(row, key, value)


def workspace_access_mode(workspace: Workspace) -> str:
    settings = dict(getattr(workspace, "settings", None) or {})
    mode = str(settings.get(WORKSPACE_ACCESS_MODE_KEY) or "").strip()
    if mode in WORKSPACE_ACCESS_MODES:
        return mode
    return WORKSPACE_ACCESS_MODE_MEMBERS_ONLY


async def _live_workspace(db: AsyncSession, workspace_id: str) -> tuple[str, Any] | None:
    """A live Workspace's entity and stored access mode, or None when deleted or unknown.

    Read, artifact-write and administration checks all start from it; within
    one admitted request it is read once (``admitted_request_memo``).
    """
    from packages.core.services.actor_authorization import admitted_request_memo

    memo = admitted_request_memo(db)
    memo_key = ("live_workspace", workspace_id)
    if memo is not None and memo_key in memo:
        return memo[memo_key]
    row = (
        await db.execute(
            select(Workspace.entity_id, Workspace.settings[WORKSPACE_ACCESS_MODE_KEY])
            .where(Workspace.id == workspace_id, Workspace.deleted_at.is_(None))
            .limit(1)
        )
    ).first()
    live = (str(row[0]), row[1]) if row is not None else None
    if memo is not None:
        memo[memo_key] = live
    return live


async def workspace_in_entity(db: AsyncSession, *, workspace_id: str, entity_id: str) -> bool:
    """Whether a live Workspace belongs to this company."""
    found = (
        await db.execute(
            select(Workspace.id)
            .where(
                Workspace.id == workspace_id,
                Workspace.entity_id == entity_id,
                Workspace.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return found is not None


def settings_with_default_workspace_access(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    next_settings = dict(settings or {})
    next_settings.setdefault(WORKSPACE_ACCESS_MODE_KEY, WORKSPACE_ACCESS_MODE_MEMBERS_ONLY)
    return next_settings


def workspace_resource_not_soft_deleted(
    workspace_id_column,
    *,
    entity_id: str,
):
    """Keep workspace-less/legacy rows, but hide rows owned by trashed workspaces."""

    return ~exists().where(
        Workspace.id == workspace_id_column,
        Workspace.entity_id == entity_id,
        Workspace.deleted_at.is_not(None),
    )


async def lock_workspace_access_boundary(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
) -> Workspace | None:
    """Serialize Workspace lifecycle, access, and JSON-settings mutations."""

    return (
        await db.execute(
            select(Workspace)
            .where(
                Workspace.id == workspace_id,
                Workspace.entity_id == entity_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def lock_workspace_recipient_authorization(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
    user_id: str,
    user_lock: str = "share",
) -> None:
    """Freeze every persisted input to one Workspace read decision.

    Delivery holds these shared row locks through the provider call. Any
    Staff/role/membership/user revocation therefore commits either before the
    authorization check or after the send, never between them. Lock order is
    stable (StaffRole -> Staff -> membership -> User -> WorkspaceStaff) and
    starts after the caller has locked the Workspace row.

    ``user_lock="update"`` takes the User row exclusively in its usual slot,
    for a caller that writes the user's derived access later in the same
    transaction (a share lock upgraded later could deadlock).
    """
    if user_lock not in ("share", "update"):
        raise ValueError(f"unknown user_lock: {user_lock!r}")

    statements = (
        select(StaffRole.id)
        .where(StaffRole.entity_id == entity_id)
        .order_by(StaffRole.id)
        .with_for_update(read=True),
        select(Staff.id)
        .where(
            Staff.entity_id == entity_id,
            Staff.user_id == user_id,
        )
        .order_by(Staff.id)
        .with_for_update(read=True),
        select(UserMembership.id)
        .where(
            UserMembership.entity_id == entity_id,
            UserMembership.user_id == user_id,
        )
        .order_by(UserMembership.id)
        .with_for_update(read=True),
        select(User.id)
        .where(User.id == user_id)
        .with_for_update(read=user_lock == "share"),
        select(WorkspaceStaff.id)
        .where(
            WorkspaceStaff.workspace_id == workspace_id,
            WorkspaceStaff.user_id == user_id,
        )
        .order_by(WorkspaceStaff.id)
        .with_for_update(read=True),
    )
    for statement in statements:
        await db.execute(statement)


def is_entity_admin_role(role: str | None) -> bool:
    return str(role or "").strip().lower() in ENTITY_ADMIN_ROLES


def is_entity_owner_role(role: str | None) -> bool:
    return str(role or "").strip().lower() == "owner"


async def user_can_read_all_workspaces(
    db: AsyncSession,
    *,
    entity_id: str,
    user_id: str | None,
    role: str | None,
    can_read_all_workspaces: bool | None = None,
) -> bool:
    """Resolve the explicit tenant-wide Workspace visibility override."""
    if can_read_all_workspaces is not None:
        return can_read_all_workspaces
    resolved_role = str(role or "").strip().lower() or None
    if user_id:
        has_staff_record, _, assigned_role, permissions = await user_staff_role_assignment(
            db,
            user_id,
            entity_id,
        )
        if has_staff_record:
            return Permission.WORKSPACES_READ_ALL.value in {
                str(permission) for permission in permissions
            }
        resolved_role = str(assigned_role or resolved_role or "").strip().lower() or None
    return bool(
        resolved_role
        and has_permission(resolved_role, Permission.WORKSPACES_READ_ALL)
    )


async def resolve_workspace_read_access(
    db: AsyncSession,
    *,
    entity_id: str,
    user_id: str | None,
    role: str | None,
    can_read_entity_workspaces: bool | None = None,
) -> tuple[str | None, bool]:
    """Resolve entity-visible Workspace access from StaffRole when present."""
    resolved_role = str(role or "").strip().lower() or None
    if can_read_entity_workspaces is not None:
        return resolved_role, can_read_entity_workspaces
    if user_id:
        has_staff_record, _, assigned_role, permissions = await user_staff_role_assignment(
            db,
            user_id,
            entity_id,
        )
        if has_staff_record:
            permission_keys = {str(permission) for permission in permissions}
            return (
                str(assigned_role or "").strip().lower() or None,
                Permission.WORKSPACES_READ.value in permission_keys,
            )
    return resolved_role, resolved_role in ENTITY_WORKSPACE_READ_ROLES


def _expires_after_now(expires_at: datetime | None) -> bool:
    if expires_at is None:
        return True
    now = datetime.now(UTC)
    if expires_at.tzinfo is None:
        return expires_at > now.replace(tzinfo=None)
    return expires_at > now


async def get_active_workspace_membership(
    db: AsyncSession,
    *,
    workspace_id: str,
    user_id: str | None,
) -> WorkspaceStaff | None:
    if not user_id:
        return None
    rows = (
        await db.execute(
            select(WorkspaceStaff)
            .where(
                WorkspaceStaff.workspace_id == workspace_id,
                WorkspaceStaff.user_id == user_id,
                WorkspaceStaff.status == "active",
            )
            .order_by(
                WorkspaceStaff.updated_at.desc(),
                WorkspaceStaff.created_at.desc(),
            )
        )
    ).scalars().all()
    # The database now enforces one user membership per Workspace. Scanning is
    # retained for rolling upgrades; newest wins deterministically.
    for row in rows:
        if _expires_after_now(row.expires_at):
            return row
    return None


async def user_workspace_role(
    db: AsyncSession,
    *,
    workspace_id: str,
    user_id: str | None,
) -> str | None:
    row = await get_active_workspace_membership(
        db,
        workspace_id=workspace_id,
        user_id=user_id,
    )
    return row.role if row else None


async def user_can_write_workspace_artifacts(
    db: AsyncSession,
    *,
    workspace_id: str,
    user_id: str | None,
    entity_role: str | None = None,
) -> bool:
    live = await _live_workspace(db, workspace_id)
    if live is None:
        return False
    entity_id = live[0]
    resolved_role, _ = await resolve_workspace_read_access(
        db,
        entity_id=str(entity_id),
        user_id=user_id,
        role=entity_role,
    )
    if is_entity_admin_role(resolved_role) and await user_can_read_all_workspaces(
        db,
        entity_id=str(entity_id),
        user_id=user_id,
        role=resolved_role,
    ):
        return True
    role = await user_workspace_role(
        db,
        workspace_id=workspace_id,
        user_id=user_id,
    )
    return str(role or "").strip().lower() in WORKSPACE_ARTIFACT_WRITE_ROLES


async def user_can_manage_workspace(
    db: AsyncSession,
    *,
    workspace_id: str,
    user_id: str | None,
    entity_role: str | None = None,
) -> bool:
    """Return whether a user may administer a Workspace itself.

    Workspace administration is narrower than writing workspace artifacts:
    only an active workspace ``owner`` (or an entity owner/admin) may rename
    or otherwise change Workspace-level settings.  The existence check keeps
    this helper fail-closed for deleted or unknown ids even for entity admins.
    """
    live = await _live_workspace(db, workspace_id)
    if live is None:
        return False
    entity_id = live[0]
    resolved_role, _ = await resolve_workspace_read_access(
        db,
        entity_id=str(entity_id),
        user_id=user_id,
        role=entity_role,
    )
    if is_entity_admin_role(resolved_role) and await user_can_read_all_workspaces(
        db,
        entity_id=str(entity_id),
        user_id=user_id,
        role=resolved_role,
    ):
        return True
    membership = (
        await db.execute(
            select(WorkspaceStaff.role, WorkspaceStaff.expires_at)
            .where(
                WorkspaceStaff.workspace_id == workspace_id,
                WorkspaceStaff.user_id == user_id,
                WorkspaceStaff.status == "active",
            )
            .order_by(
                WorkspaceStaff.updated_at.desc(),
                WorkspaceStaff.created_at.desc(),
            )
            .limit(1)
        )
    ).one_or_none()
    return bool(
        membership
        and _expires_after_now(membership.expires_at)
        and str(membership.role or "").strip().lower() == "owner"
    )


async def manageable_workspace_ids_for_user(
    db: AsyncSession,
    *,
    workspaces: list[Workspace],
    entity_id: str,
    user_id: str | None,
    entity_role: str | None = None,
    include_deleted: bool = False,
    lifecycle: bool = False,
) -> set[str]:
    """Return manageable ids for an already-scoped Workspace batch.

    ``lifecycle`` asks about deletion and recovery, which belong to the
    customer: an owner seat derived from external collaboration does not count.

    This preserves :func:`user_can_manage_workspace` semantics while avoiding
    a role-resolution and membership query for every row in list responses.
    Lifecycle recovery may explicitly include deleted rows to check retained
    ownership; ordinary management must continue to exclude them.
    """
    workspace_ids = {
        str(workspace.id)
        for workspace in workspaces
        if workspace.entity_id == entity_id and (include_deleted or workspace.deleted_at is None)
    }
    if not workspace_ids or not user_id:
        return set()
    resolved_role, _ = await resolve_workspace_read_access(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=entity_role,
    )
    if is_entity_admin_role(resolved_role) and await user_can_read_all_workspaces(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=resolved_role,
    ):
        return workspace_ids

    return await owned_workspace_ids_for_user(
        db, workspace_ids=workspace_ids, user_id=user_id, lifecycle=lifecycle,
    )


async def owned_workspace_ids_for_user(
    db: AsyncSession,
    *,
    workspace_ids: set[str],
    user_id: str | None,
    lifecycle: bool = False,
) -> set[str]:
    """Return active owner memberships within the caller's authorized scope.

    With ``lifecycle`` (delete / restore), owner seats derived from an
    external collaboration grant are ignored: the provider co-works in the
    customer's Workspace but never decides whether it exists.
    """
    if not workspace_ids or not user_id:
        return set()
    conditions = [
        WorkspaceStaff.workspace_id.in_(workspace_ids),
        WorkspaceStaff.user_id == user_id,
        WorkspaceStaff.status == "active",
    ]
    if lifecycle:
        conditions.append(WorkspaceStaff.collaboration_id.is_(None))
    rows = list((await db.execute(
        select(
            WorkspaceStaff.workspace_id,
            WorkspaceStaff.role,
            WorkspaceStaff.expires_at,
        )
        .where(*conditions)
        .order_by(WorkspaceStaff.workspace_id.asc(), WorkspaceStaff.created_at.asc())
    )).all())
    resolved_memberships: dict[str, tuple[str | None, datetime | None]] = {}
    for row in rows:
        workspace_id = str(row.workspace_id)
        if workspace_id in resolved_memberships:
            continue
        if _expires_after_now(row.expires_at):
            resolved_memberships[workspace_id] = (row.role, row.expires_at)
    return {
        workspace_id
        for workspace_id, (role, _expires_at) in resolved_memberships.items()
        if str(role or "").strip().lower() == "owner"
    }


async def user_can_control_workspace_run(
    db: AsyncSession,
    *,
    run: Any,
    user_id: str | None,
    entity_role: str | None = None,
) -> bool:
    """Return whether a user may mutate an existing Workflow Run."""
    workspace_id = str(getattr(run, "workspace_id", "") or "")
    entity_id = str(getattr(run, "entity_id", "") or "")
    if not workspace_id or not entity_id:
        return False
    if user_id and str(getattr(run, "started_by", "") or "") == str(user_id):
        return await user_can_read_workspace_id(
            db,
            workspace_id=workspace_id,
            entity_id=entity_id,
            user_id=user_id,
            role=entity_role,
        )
    return await user_can_write_workspace_artifacts(
        db,
        workspace_id=workspace_id,
        user_id=user_id,
        entity_role=entity_role,
    )


async def user_can_read_workspace(
    db: AsyncSession,
    *,
    workspace: Workspace,
    user: User,
) -> bool:
    return await user_can_read_workspace_by_identity(
        db,
        workspace=workspace,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
    )


async def user_can_read_workspace_by_identity(
    db: AsyncSession,
    *,
    workspace: Workspace,
    entity_id: str,
    user_id: str | None,
    role: str | None = None,
    can_read_entity_workspaces: bool | None = None,
    can_read_all_workspaces: bool | None = None,
) -> bool:
    if (
        not workspace
        or workspace.entity_id != entity_id
        or workspace.deleted_at is not None
    ):
        return False
    resolved_role, can_read_entity_workspaces = await resolve_workspace_read_access(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=role,
        can_read_entity_workspaces=can_read_entity_workspaces,
    )
    if await user_can_read_all_workspaces(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=resolved_role,
        can_read_all_workspaces=can_read_all_workspaces,
    ):
        return True
    if await get_active_workspace_membership(
        db,
        workspace_id=workspace.id,
        user_id=user_id,
    ):
        return True
    return (
        workspace_access_mode(workspace) == WORKSPACE_ACCESS_MODE_ENTITY_VISIBLE
        and can_read_entity_workspaces
    )


async def user_can_read_workspace_id(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
    user_id: str | None,
    role: str | None = None,
    can_read_entity_workspaces: bool | None = None,
    can_read_all_workspaces: bool | None = None,
) -> bool:
    live = await _live_workspace(db, workspace_id)
    if live is None or live[0] != entity_id:
        return False
    return await user_can_read_workspace_by_identity(
        db,
        workspace=SimpleNamespace(
            id=workspace_id, entity_id=entity_id, deleted_at=None,
            settings={WORKSPACE_ACCESS_MODE_KEY: live[1]},
        ),
        entity_id=entity_id,
        user_id=user_id,
        role=role,
        can_read_entity_workspaces=can_read_entity_workspaces,
        can_read_all_workspaces=can_read_all_workspaces,
    )


async def user_readable_workspace_ids(
    db: AsyncSession,
    *,
    entity_id: str,
    user_id: str | None,
    role: str | None = None,
    workspace_ids: set[str] | None = None,
    can_read_entity_workspaces: bool | None = None,
    can_read_all_workspaces: bool | None = None,
) -> set[str]:
    """Resolve readable Workspace ids in one query for list authorization."""
    resolved_role, can_read_entity_workspaces = await resolve_workspace_read_access(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=role,
        can_read_entity_workspaces=can_read_entity_workspaces,
    )
    query = select(Workspace.id).where(
        Workspace.entity_id == entity_id,
        Workspace.deleted_at.is_(None),
    )
    if workspace_ids is not None:
        if not workspace_ids:
            return set()
        query = query.where(Workspace.id.in_(workspace_ids))
    read_all = await user_can_read_all_workspaces(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=resolved_role,
        can_read_all_workspaces=can_read_all_workspaces,
    )
    if not read_all:
        active_membership = exists(
            select(WorkspaceStaff.id).where(
                WorkspaceStaff.workspace_id == Workspace.id,
                WorkspaceStaff.user_id == user_id,
                WorkspaceStaff.status == "active",
                or_(
                    WorkspaceStaff.expires_at.is_(None),
                    WorkspaceStaff.expires_at > datetime.now(UTC),
                ),
            )
        )
        entity_visible = and_(
            func.btrim(
                Workspace.settings[WORKSPACE_ACCESS_MODE_KEY].astext,
                _ACCESS_MODE_STRIP_CHARS,
            ) == WORKSPACE_ACCESS_MODE_ENTITY_VISIBLE,
            can_read_entity_workspaces,
        )
        query = query.where(or_(active_membership, entity_visible))
    return {str(workspace_id) for workspace_id in (await db.execute(query)).scalars()}


async def user_writable_workspace_ids(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_ids: set[str],
    user_id: str | None,
    role: str | None = None,
) -> set[str]:
    """Resolve writable Workspace ids once for a batch of Workflow Runs."""
    if not workspace_ids:
        return set()
    resolved_role, _ = await resolve_workspace_read_access(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=role,
    )
    if is_entity_admin_role(resolved_role) and await user_can_read_all_workspaces(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=resolved_role,
    ):
        query = select(Workspace.id).where(
            Workspace.id.in_(workspace_ids),
            Workspace.entity_id == entity_id,
            Workspace.deleted_at.is_(None),
        )
        return {str(workspace_id) for workspace_id in (await db.execute(query)).scalars()}
    if not user_id:
        return set()
    query = (
        select(WorkspaceStaff.workspace_id)
        .join(Workspace, Workspace.id == WorkspaceStaff.workspace_id)
        .where(
            WorkspaceStaff.workspace_id.in_(workspace_ids),
            WorkspaceStaff.user_id == user_id,
            WorkspaceStaff.status == "active",
            WorkspaceStaff.role.in_(WORKSPACE_ARTIFACT_WRITE_ROLES),
            Workspace.entity_id == entity_id,
            Workspace.deleted_at.is_(None),
            or_(
                WorkspaceStaff.expires_at.is_(None),
                WorkspaceStaff.expires_at > datetime.now(UTC),
            ),
        )
        .distinct()
    )
    return {str(workspace_id) for workspace_id in (await db.execute(query)).scalars()}


async def filter_workspaces_for_user(
    db: AsyncSession,
    *,
    workspaces: list[Workspace],
    user: User,
) -> list[Workspace]:
    resolved_role, can_read_entity_workspaces = await resolve_workspace_read_access(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        role=user.role,
    )
    can_read_all_workspaces = await user_can_read_all_workspaces(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        role=resolved_role,
    )
    visible: list[Workspace] = []
    for workspace in workspaces:
        if await user_can_read_workspace_by_identity(
            db,
            workspace=workspace,
            entity_id=user.entity_id,
            user_id=user.id,
            role=resolved_role,
            can_read_entity_workspaces=can_read_entity_workspaces,
            can_read_all_workspaces=can_read_all_workspaces,
        ):
            visible.append(workspace)
    return visible


async def user_can_write_workspace_id(
    db: AsyncSession,
    *,
    workspace_id: str,
    entity_id: str,
    user_id: str | None,
    role: str | None = None,
) -> bool:
    """Whether the user may create or modify content inside this workspace.

    Distinct from reading: an ``entity_visible`` workspace is readable by the
    whole organization, but only actual members may write to it. Membership
    roles in :data:`WORKSPACE_READONLY_ROLES` (``viewer``) are read-only.
    Entity owner/admin keep the firm-wide override.
    """
    workspace = (
        await db.execute(
            select(Workspace.id)
            .where(
                Workspace.id == workspace_id,
                Workspace.entity_id == entity_id,
                Workspace.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if not workspace:
        return False
    resolved_role, _ = await resolve_workspace_read_access(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=role,
    )
    if is_entity_admin_role(resolved_role) and await user_can_read_all_workspaces(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=resolved_role,
    ):
        return True
    membership = await get_active_workspace_membership(
        db, workspace_id=workspace_id, user_id=user_id
    )
    if not membership:
        return False
    return str(membership.role or "").strip().lower() in WORKSPACE_ARTIFACT_WRITE_ROLES


async def readable_workspace_ids_for_user(
    db: AsyncSession,
    *,
    entity_id: str,
    user_id: str | None,
    role: str | None,
) -> set[str] | None:
    """Workspace ids this user may read, or ``None`` for an unrestricted caller.

    Returns ``None`` only for a role with the explicit tenant-wide read
    permission so callers can skip filtering entirely.
    Otherwise returns the set of readable workspace ids: the user's active,
    non-expired memberships plus every ``entity_visible`` workspace (when the
    role is allowed entity-wide read). The set may be empty — that is distinct
    from ``None`` and means "no workspaces are readable" (the caller should
    then surface only entity-level, workspace-less rows).

    Used to scope entity-wide list endpoints (tasks/goals/plans) so a
    ``members_only`` workspace's rows don't leak to non-members through the
    no-``workspace_id`` default.
    """
    resolved_role, can_read_entity_workspaces = await resolve_workspace_read_access(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=role,
    )
    if await user_can_read_all_workspaces(
        db,
        entity_id=entity_id,
        user_id=user_id,
        role=resolved_role,
    ):
        return None

    readable: set[str] = set()
    if user_id:
        member_rows = (
            await db.execute(
                select(WorkspaceStaff.workspace_id, WorkspaceStaff.expires_at)
                .join(Workspace, Workspace.id == WorkspaceStaff.workspace_id)
                .where(
                    WorkspaceStaff.user_id == user_id,
                    WorkspaceStaff.status == "active",
                    Workspace.entity_id == entity_id,
                    Workspace.deleted_at.is_(None),
                )
            )
        ).all()
        for ws_id, expires_at in member_rows:
            if ws_id and _expires_after_now(expires_at):
                readable.add(ws_id)

    if can_read_entity_workspaces:
        visible_rows = (
            await db.execute(
                select(Workspace.id, Workspace.settings).where(
                    Workspace.entity_id == entity_id,
                    Workspace.deleted_at.is_(None),
                )
            )
        ).all()
        for ws_id, settings in visible_rows:
            if workspace_access_mode(
                Workspace(settings=settings or {})
            ) == WORKSPACE_ACCESS_MODE_ENTITY_VISIBLE:
                readable.add(ws_id)

    return readable


async def ensure_workspace_owner_membership(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str,
    user_id: str | None,
    added_by: str | None = None,
) -> WorkspaceStaff | None:
    """Make a user the workspace owner for newly created workspaces.

    Workspace creation can happen from several services, not only the REST
    create endpoint. This keeps those paths from creating a members-only
    workspace that the creator cannot manage.
    """
    if not user_id:
        return None

    user = (
        await db.execute(
            select(User).where(
                User.id == user_id,
                User.status == "active",
                User.deleted_at.is_(None),
                or_(
                    exists().where(
                        UserMembership.user_id == User.id,
                        UserMembership.entity_id == entity_id,
                        UserMembership.status == "active",
                        UserMembership.deleted_at.is_(None),
                    ),
                    and_(
                        User.entity_id == entity_id,
                        ~exists().where(
                            UserMembership.user_id == User.id,
                            UserMembership.entity_id == entity_id,
                        ),
                    ),
                ),
            ).limit(1)
        )
    ).scalar_one_or_none()
    if not user:
        return None

    staff = (
        await db.execute(
            select(Staff).where(
                Staff.entity_id == entity_id,
                Staff.user_id == user_id,
                Staff.deleted_at.is_(None),
            ).limit(1)
        )
    ).scalar_one_or_none()
    membership = (
        await db.execute(
            select(WorkspaceStaff)
            .where(
                WorkspaceStaff.workspace_id == workspace_id,
                or_(
                    WorkspaceStaff.user_id == user_id,
                    WorkspaceStaff.staff_id == staff.id if staff else False,
                ),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if membership is None:
        membership = WorkspaceStaff(
            id=generate_ulid(),
            workspace_id=workspace_id,
            staff_id=staff.id if staff else None,
            user_id=user_id,
            role="owner",
            added_by=added_by or user_id,
            added_at=datetime.now(UTC),
            status="active",
        )
        db.add(membership)
    else:
        membership.role = "owner"
        membership.status = "active"
        # The creator's seat is customer-managed, never collaboration-derived.
        membership.collaboration_id = None
        await set_link_columns(
            db,
            membership,
            staff_id=membership.staff_id or (staff.id if staff else None),
            user_id=membership.user_id or user_id,
            added_by=membership.added_by or added_by or user_id,
            added_at=membership.added_at or datetime.now(UTC),
        )
    await db.flush()
    return membership
