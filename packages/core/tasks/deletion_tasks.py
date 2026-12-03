"""Background tasks that hard-delete soft-deleted resources after the
grace window elapses.

Workflow:
  1. User clicks "Delete workspace" → API marks ``Workspace.deleted_at``.
  2. Workspace stays in the trash for ``WORKSPACE_PURGE_GRACE_DAYS``
     days (env-configurable, default 30).
  3. ``ops.purge_soft_deleted_workspaces`` runs nightly. For each row
     past the cutoff, it calls ``entity_service.purge_workspace`` which
     cascades through all workspace-scoped tables.
  4. After purge, the row is gone — restore is no longer possible.

User-account purge follows the same pattern but lives alongside this
file (``ops.purge_soft_deleted_users``) so all "soft → hard" sweeps
share the same scheduler entry point.
"""
from __future__ import annotations

import logging

from packages.core.celery_app import celery_app
from packages.core.tasks._runtime import run_in_worker as _run_async

logger = logging.getLogger(__name__)


@celery_app.task(name="ops.purge_soft_deleted_workspaces")
def purge_soft_deleted_workspaces():
    """Nightly: hard-delete workspaces whose grace window has expired."""
    _run_async(_async_purge_workspaces())


@celery_app.task(name="ops.purge_soft_deleted_users")
def purge_soft_deleted_users():
    """Nightly: hard-delete user accounts whose grace window has
    expired. Also handles cascade for users who were sole admins of
    their entity (entity gets purged with them)."""
    _run_async(_async_purge_users())


async def _async_purge_workspaces():
    from packages.core.database import create_worker_session
    from packages.core.services.entity_service import (
        list_workspaces_due_for_purge, purge_workspace,
    )
    from packages.core.services.workspace_artifact_purge import (
        drain_all_workspace_artifact_purge_jobs,
    )

    purged = 0
    failed = 0
    async with create_worker_session()() as db:
        try:
            from packages.core.services import workspace_database

            if await workspace_database.get_any_runtime(db):
                orphans = await workspace_database.sweep_orphans(db)
                if orphans:
                    logger.info("Removed %d Workspace databases whose Workspace never came to exist", len(orphans))
                from packages.core.services import workspace_service_runner

                await workspace_database.sweep_rehearsal_copies(db)
                pruned = await workspace_service_runner.prune_logs(db)
                await db.commit()
                if pruned:
                    logger.info("Removed %d Workspace service log lines past their keeping time", pruned)
        except Exception:  # noqa: BLE001 - never blocks the purge that follows
            logger.warning("Sweep of leftover Workspace databases failed", exc_info=True)
        candidates = [
            (workspace.id, workspace.entity_id, workspace.deleted_at)
            for workspace in await list_workspaces_due_for_purge(db)
        ]
        for workspace_id, entity_id, deleted_at in candidates:
            try:
                ok = await purge_workspace(
                    db,
                    workspace_id,
                    expected_deleted_at=deleted_at,
                )
                if ok:
                    await db.commit()
                    purged += 1
                    logger.info(
                        "ops.purge_workspaces: purged workspace=%s entity=%s "
                        "deleted_at=%s",
                        workspace_id, entity_id, deleted_at,
                    )
                else:
                    await db.rollback()
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logger.exception(
                    "ops.purge_workspaces: workspace=%s purge failed: %s",
                    workspace_id, exc,
                )
                # Don't poison the loop — let the next workspace try.
                await db.rollback()
                continue

        artifact_cleaned, artifact_failed = (
            await drain_all_workspace_artifact_purge_jobs(db)
        )

    if purged or failed or artifact_cleaned or artifact_failed:
        logger.info(
            "ops.purge_workspaces: done — purged=%d failed=%d "
            "artifact_cleaned=%d artifact_failed=%d",
            purged,
            failed,
            artifact_cleaned,
            artifact_failed,
        )


async def _async_purge_users():
    from packages.core.database import create_worker_session
    from packages.core.services.user_lifecycle import (
        list_users_due_for_purge, purge_user,
    )

    purged = 0
    failed = 0
    async with create_worker_session()() as db:
        candidates = [
            (user.id, user.entity_id, user.deleted_at)
            for user in await list_users_due_for_purge(db)
        ]
        for user_id, entity_id, deleted_at in candidates:
            try:
                ok = await purge_user(db, user_id, expected_deleted_at=deleted_at)
                if ok:
                    await db.commit()
                    purged += 1
                    logger.info(
                        "ops.purge_users: purged user=%s entity=%s "
                        "deleted_at=%s",
                        user_id, entity_id, deleted_at,
                    )
                else:
                    await db.rollback()
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logger.exception(
                    "ops.purge_users: user=%s purge failed: %s",
                    user_id, exc,
                )
                await db.rollback()
                continue

    if purged or failed:
        logger.info(
            "ops.purge_users: done — purged=%d failed=%d", purged, failed,
        )
