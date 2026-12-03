"""Stopping media generation that nobody is waiting for any more."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from packages.core.models.media_job import MediaJob, MediaJobStatus

RUN_CANCELLED_MESSAGE = "Stopped: the run that asked for it was cancelled."
WORKSPACE_DELETED_MESSAGE = "Stopped: the workspace that asked for it was deleted."


async def stop_open_media_jobs_for_run(db: AsyncSession, *, entity_id: str, run_id: str) -> int:
    """Mark a cancelled Workflow run's unfinished media jobs failed, so workers never start them.

    Workers skip a job already in a final state, so a queued job is never sent to its provider;
    one already sent is no longer waited on (the provider may still finish and bill it). Idempotent.
    """
    if not run_id:
        return 0
    return await _fail_open_media_jobs(
        db,
        entity_id=entity_id,
        scope=MediaJob.params["workflow_run_id"].astext == run_id,
        message=RUN_CANCELLED_MESSAGE,
    )


async def stop_open_media_jobs_for_workspace(db: AsyncSession, *, entity_id: str, workspace_id: str) -> int:
    """Mark a deleted workspace's unfinished media jobs failed. Rows are kept for usage reconciliation."""
    if not workspace_id:
        return 0
    return await _fail_open_media_jobs(
        db,
        entity_id=entity_id,
        scope=MediaJob.params["workspace_id"].astext == workspace_id,
        message=WORKSPACE_DELETED_MESSAGE,
    )


async def _fail_open_media_jobs(
    db: AsyncSession, *, entity_id: str, scope: ColumnElement[bool], message: str,
) -> int:
    result = await db.execute(
        update(MediaJob)
        .where(
            MediaJob.entity_id == entity_id,
            scope,
            MediaJob.status.in_((MediaJobStatus.PENDING.value, MediaJobStatus.PROCESSING.value)),
        )
        .values(
            status=MediaJobStatus.FAILED.value,
            error=message,
            completed_at=datetime.now(timezone.utc),
        )
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)
