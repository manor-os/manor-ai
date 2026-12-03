"""Workspace change history and Blueprint releases (DevOps block B).

Developer surfaces only (MCP and REST); no App or settings entry. Every route
needs the ``workspace_devops`` feature (404 without it) and Workspace
management rights.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.deps import get_current_user
from packages.core.database import get_db
from packages.core.models.user import User
from packages.core.services import workspace_change_revert as reverts
from packages.core.services import workspace_change_service as changes

router = APIRouter(prefix="/api/v1/workspaces", tags=["workspaces"])


async def _require_devops(db: AsyncSession, user: User) -> None:
    from packages.core.services import feature_flags

    if not await feature_flags.is_enabled(
        db, feature_flags.WORKSPACE_DEVOPS_FLAG, entity_id=user.entity_id, user_id=user.id,
    ):
        raise HTTPException(404, "Not Found")


async def _managed_workspace(db: AsyncSession, workspace_id: str, user: User):
    from apps.api.routers.workspaces import _require_workspace_manage

    await _require_devops(db, user)
    return await _require_workspace_manage(db, workspace_id, user, lock=False)


@router.get("/{workspace_id}/changes")
async def list_workspace_changes(
    workspace_id: str,
    since: Optional[datetime] = Query(None, description="Changes at or after this time."),
    until: Optional[datetime] = Query(None, description="Changes before this time."),
    target_kind: Optional[str] = Query(None, max_length=30),
    target_id: Optional[str] = Query(None, max_length=26),
    source: Optional[str] = Query(None, max_length=20),
    cursor: Optional[str] = Query(None, max_length=80),
    limit: int = Query(50, ge=1, le=changes.MAX_LIMIT),
    include_content: bool = Query(False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """What changed in this Workspace's configuration, newest first."""
    workspace = await _managed_workspace(db, workspace_id, user)
    try:
        return await changes.list_changes(db, workspace=workspace, user_id=user.id, role=user.role,
                                          filters=changes.ChangeFilters(
                                              since=since, until=until, target_kind=target_kind,
                                              target_id=target_id, source=source, cursor=cursor,
                                              limit=limit, include_content=include_content))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/{workspace_id}/changes/{change_id}")
async def get_workspace_change(
    workspace_id: str, change_id: str,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """One change with its before and after values."""
    workspace = await _managed_workspace(db, workspace_id, user)
    try:
        return await changes.get_change(db, workspace=workspace, user_id=user.id, role=user.role,
                                        change_id=change_id)
    except changes.ChangeNotFound as exc:
        raise HTTPException(404, "This change is not in the Workspace's history") from exc


class RevertRequest(BaseModel):
    dry_run: bool = True
    fingerprint: Optional[str] = Field(None, max_length=120)


_CHANGED_SINCE = "This item changed after you looked at it. Look at it again before undoing."
_PREPARING = "This changed while Manor was preparing the undo. Try again."
_REFUSED = "The change was refused."


def _bearer(request: Request) -> str:
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _plain(detail: Any) -> str:
    """A route's refusal in plain words: its message, or the messages of a
    request-validation list joined, never its codes or field paths."""
    if isinstance(detail, dict):
        inner = detail.get("message") or detail.get("detail")
        return _plain(inner) if inner else _REFUSED
    if isinstance(detail, list):
        texts = [str(item.get("msg")).strip() for item in detail if isinstance(item, dict) and item.get("msg")]
        return ". ".join(text.rstrip(".") for text in texts) or _REFUSED
    if isinstance(detail, str) and detail:
        return detail
    return _REFUSED


def _inner_refusal(status: int, detail: Any) -> tuple[int, str, str]:
    """(status, code, message) for a route an undo called that refused."""
    if status == 401:
        return 401, "signed_out", "Your sign-in ended while undoing; sign in again."
    if isinstance(detail, dict) and str(detail.get("code") or "").endswith("edited_elsewhere"):
        return 409, "revert_conflict", _CHANGED_SINCE
    if status == 404:
        return 409, "target_gone", "This item is no longer there."
    return status, "revert_refused", _plain(detail)


async def _plan(db: AsyncSession, workspace, change_id: str, user: User) -> reverts.RevertPlan:
    try:
        return await reverts.plan_revert(db, workspace=workspace, change_id=change_id,
                                         user_id=user.id, role=user.role)
    except changes.ChangeNotFound as exc:
        raise HTTPException(404, "This change is not in the Workspace's history") from exc
    except reverts.RevertRefused as exc:
        raise HTTPException(exc.status, exc.detail) from exc


async def _release(db: AsyncSession) -> None:
    """Hold no transaction while the routes an undo calls run their own."""
    from packages.core.database_runtime import release_read_transaction

    if not await release_read_transaction(db):
        await db.rollback()  # planning wrote nothing; drop what a read flushed


@router.post("/{workspace_id}/changes/{change_id}/revert")
async def revert_workspace_change(
    workspace_id: str, change_id: str, request: Request,
    req: Optional[RevertRequest] = None,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Undo one change. Workspace settings come back as an operation draft to
    review and apply; a Blueprint update through the Blueprint undo (or a
    preview of its earlier release). Nothing is written without its own
    review or route checks."""
    req = req or RevertRequest()
    workspace = await _managed_workspace(db, workspace_id, user)
    plan = await _plan(db, workspace, change_id, user)

    if plan.kind == "use_upgrade":
        return {"kind": "use_upgrade", "target_version": plan.target_version, "message": plan.message}

    if plan.kind == "draft":
        return await _stage_undo_draft(db, workspace_id, change_id, plan, user)

    if req.dry_run or not req.fingerprint:
        return {"kind": "direct", "preview": plan.preview, "fingerprint": plan.fingerprint,
                "non_revertible": plan.non_revertible, "message": plan.message}
    if req.fingerprint != plan.fingerprint:
        raise HTTPException(409, {"code": "revert_conflict", "message": _CHANGED_SINCE})
    return await _undo_through_routes(db, request, plan)


async def _stage_undo_draft(db: AsyncSession, workspace_id: str, change_id: str,
                            plan: reverts.RevertPlan, user: User) -> dict[str, Any]:
    from apps.api.routers.workspaces import _require_workspace_operation_manage
    from packages.core.change_log import CHANGE_REVERT_EVENT_PREFIX
    from packages.core.services.workspace_operation_service import (
        create_operation_draft, operation_draft_review_fingerprint, operation_patches_require_lifecycle_lock,
    )

    # Same checks and lock order as staging the draft by hand; then plan again
    # under the Workspace lock, so nothing changes between the check and the draft.
    locked = operation_patches_require_lifecycle_lock(plan.patches)
    workspace = await _require_workspace_operation_manage(db, workspace_id, user, patches=plan.patches)
    plan = await _plan(db, workspace, change_id, user)
    if plan.kind != "draft":
        raise HTTPException(409, {"code": "revert_conflict", "message": _CHANGED_SINCE})
    if operation_patches_require_lifecycle_lock(plan.patches) and not locked:
        # Taking the company-wide lock now would come after the Workspace lock.
        raise HTTPException(409, {"code": "revert_conflict", "message": _PREPARING})
    source_event_id = f"{CHANGE_REVERT_EVENT_PREFIX}{plan.change_id}"
    draft = await _open_undo_draft(db, workspace, source_event_id, plan.patches, user.id)
    if draft is None:
        try:
            draft = await create_operation_draft(
                db, workspace.id, workspace.entity_id, user_id=user.id,
                source_event_id=source_event_id, initial_patches=plan.patches,
            )
        except ValueError as exc:
            raise HTTPException(422, {"code": "non_revertible",
                                      "message": "This change can't be undone as one reviewed change."}) from exc
    if draft is None:
        raise HTTPException(404, "Workspace not found")
    result = {
        "kind": "draft", "draft_id": draft.id, "diff": draft.diff, "validation": draft.validation,
        "review_fingerprint": operation_draft_review_fingerprint(draft),
        "revertible_keys": plan.revertible_keys, "non_revertible": plan.non_revertible,
        "message": plan.message,
    }
    await db.commit()
    return result


async def _open_undo_draft(db: AsyncSession, workspace, source_event_id: str, patches: list[dict],
                           user_id: str):
    """The undo draft this person staged earlier for this change, while it is
    still open, current and unchanged: asking again returns it instead of a
    second one. Someone else's draft is never handed over (its "staged by"
    would name them)."""
    from sqlalchemy import select

    from packages.core.constants.workspace_operations import WorkspaceOperationDraftStatus
    from packages.core.models.workspace import WorkspaceOperationDraft

    drafts = (await db.execute(select(WorkspaceOperationDraft).where(
        WorkspaceOperationDraft.workspace_id == workspace.id,
        WorkspaceOperationDraft.entity_id == workspace.entity_id,
        WorkspaceOperationDraft.source_event_id == source_event_id,
        WorkspaceOperationDraft.created_by_user_id == user_id,
        WorkspaceOperationDraft.status == WorkspaceOperationDraftStatus.OPEN,
        WorkspaceOperationDraft.base_revision == int(workspace.operation_revision or 0),
    ).order_by(WorkspaceOperationDraft.created_at.desc()))).scalars().all()
    return next((draft for draft in drafts if draft.patches == patches), None)


async def _still_latest_update(db: AsyncSession, plan: reverts.RevertPlan) -> None:
    """The one-step Blueprint undo takes whatever update is latest when it
    runs: refuse unless that is still the update this undo was planned for.
    (A newer update landing between this read and the undo's own is not caught.)"""
    from packages.core.blueprints.reconfigure import _state
    from packages.core.models.workspace import Workspace

    workspace = await db.get(Workspace, plan.target_id)
    state = await _state(db, workspace) if workspace is not None else None
    point = state.restore_point if state is not None and isinstance(state.restore_point, dict) else {}
    await _release(db)
    if point.get("upgrade_id") != plan.upgrade_id:
        raise HTTPException(409, {"code": "revert_conflict", "message": (
            "A different Blueprint update is now the latest one. Look at the history again before undoing.")})


async def _undo_through_routes(db: AsyncSession, request: Request, plan: reverts.RevertPlan) -> dict[str, Any]:
    from apps.api.mcp.manor_api import ManorApi, ManorApiError
    from apps.api.mcp.registry import route
    from packages.core.change_origin import reverting_change

    calls = [(call.method, route(call.template, call.args), call.body, call.keys) for call in plan.calls]
    await _release(db)
    if plan.upgrade_id:
        await _still_latest_update(db, plan)
    # The caller's own token: the routes see the same person, collaborator
    # scope, support session and origin as this request.
    api = ManorApi(request.app, claims=request.state.auth_claims, bearer=_bearer(request))
    marking = (reverting_change(plan.change_id, target_kind=plan.target_kind, target_id=plan.target_id)
               if plan.marks_undo else nullcontext())
    undone: list[str] = []
    with marking:
        for method, path, body, keys in calls:
            try:
                await api.request(method, path, json_body=body)
            except ManorApiError as exc:
                status, code, message = _inner_refusal(exc.status_code, exc.detail)
                detail: dict[str, Any] = {"code": code, "message": message}
                if undone:
                    done = [{"key": key, "label": reverts.label(key)} for key in dict.fromkeys(undone)]
                    detail["message"] = (
                        f"Part of this change was undone ({', '.join(item['label'] for item in done)}) "
                        f"before Manor had to stop: {message.rstrip('.')}. Undo it again once that is "
                        "sorted out; it picks up where it stopped.")
                    detail["undone"] = done
                raise HTTPException(status, detail) from exc
            undone.extend(keys)
    return {"kind": "direct", "applied": True, "change_id": await reverts.latest_revert_row(
        db, change_id=plan.change_id, target_kind=plan.target_kind, target_id=plan.target_id)}


_DRIFT_NOT_ALLOWED = ("Part of this Workspace is private to someone else, so Manor can't compare all of it "
                      "with its release. Ask its owner, or a company admin, to check drift.")


@router.get("/{workspace_id}/drift")
async def get_workspace_drift(
    workspace_id: str, deep: bool = Query(False),
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Whether this Workspace still matches the Blueprint release it
    installed, and who changed what since. ``deep`` always compares, as
    costly as an upgrade preview; otherwise the release fence answers when
    nothing has moved."""
    import asyncio

    from apps.api.routers.workspaces import (
        BLUEPRINT_PREVIEW_WAIT_SECONDS, _blueprint_payloads_for, _blueprint_preview_gate,
        _reconfiguration_payload, _require_workspace_manage,
    )
    from packages.core.blueprints.freshness import installed_blueprint_record
    from packages.core.blueprints.installer import InstallError
    from packages.core.blueprints.reconfigure import plan
    from packages.core.blueprints.registry import installed_release_version
    from packages.core.blueprints.upgrade import BlueprintUpgradeAccessDeniedError
    from packages.core.database_runtime import DatabaseBusyError, release_read_transaction

    workspace = await _managed_workspace(db, workspace_id, user)

    async def plan_installed():
        # As costly as an upgrade preview: the same one-at-a-time gate, waited
        # for without a transaction, and the manage check read again after.
        await release_read_transaction(db)
        gate = _blueprint_preview_gate()
        try:
            async with asyncio.timeout(BLUEPRINT_PREVIEW_WAIT_SECONDS):
                await gate.acquire()
        except TimeoutError as exc:
            raise DatabaseBusyError("Drift checks are busy on this server") from exc
        try:
            ws = await _require_workspace_manage(db, workspace_id, user, lock=False)
            installed = installed_release_version(installed_blueprint_record(ws.settings))
            if not installed:
                return None
            try:
                source, payload, _usable, _personal, _values, version, source_id = await _reconfiguration_payload(
                    db, workspace=ws, variable_values={}, target_version=installed,
                )
                planned = await plan(db, workspace=ws, payload=payload, source_payload=source,
                                     current_version=version, source_blueprint_id=source_id, actor=user)
            except BlueprintUpgradeAccessDeniedError as exc:
                # What this reader may see still answers; only the comparison can't.
                raise changes.DriftBaselineUnavailable(_DRIFT_NOT_ALLOWED) from exc
            except (HTTPException, InstallError, ValueError):
                # That exact release can't be found or filled in for this Workspace.
                return None
            await release_read_transaction(db)
            return planned
        finally:
            gate.release()

    resolved = (await _blueprint_payloads_for(db, [workspace], digests=True)).get(workspace.id)
    return await changes.workspace_drift(
        db, workspace=workspace, user_id=user.id, role=user.role, deep=deep,
        plan_installed=plan_installed, package_ref=resolved[2] if resolved else None,
    )


@router.get("/{workspace_id}/blueprint/releases")
async def list_workspace_releases(
    workspace_id: str,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """The Blueprint releases this Workspace can move to, which one it runs,
    and its upgrade history."""
    from apps.api.routers.workspaces import _blueprint_payloads_for

    workspace = await _managed_workspace(db, workspace_id, user)
    # Resolved like the upgrade preview (digests are enough for the id). What
    # it does not resolve (a delivery no longer delivered, another team's
    # package, a raw install) lists no releases, whatever the settings name:
    # the Workspace's own upgrade history is still listed.
    resolved = (await _blueprint_payloads_for(db, [workspace], digests=True)).get(workspace.id)
    return await changes.release_history(db, workspace=workspace, package_ref=resolved[2] if resolved else None)
