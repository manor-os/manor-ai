"""Which Workspace a media generation job belongs to.

A job made inside a Workspace records it (``params.workspace_id``); one a
Workflow run made also names the run (``params.workflow_run_id``, or the
``run_id`` a list filters by), whose Workspace stands in for older jobs that
did not record their own. A job outside any Workspace (a personal chat)
belongs to none. Readers of a Workspace's jobs check this, and the external
collaborator boundary admits a job only through its Workspace.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_, select

from packages.core.models.media_job import MediaJob
from packages.core.models.workflow import WorkflowRun


async def workflow_run_workspace_id(db: Any, *, run_id: str | None, entity_id: str) -> str | None:
    if not run_id:
        return None
    return await db.scalar(
        select(WorkflowRun.workspace_id).where(WorkflowRun.id == str(run_id), WorkflowRun.entity_id == entity_id)
    )


async def media_job_workspace_id(db: Any, job: Any) -> str | None:
    params = job.params if isinstance(getattr(job, "params", None), dict) else {}
    workspace_id = str(params.get("workspace_id") or "").strip()
    if workspace_id:
        return workspace_id
    for key in ("workflow_run_id", "run_id"):
        found = await workflow_run_workspace_id(db, run_id=params.get(key), entity_id=job.entity_id)
        if found:
            return found
    return None


async def media_job_by_id(db: Any, *, job_id: str | None, entity_id: str) -> MediaJob | None:
    if not job_id:
        return None
    return await db.scalar(select(MediaJob).where(MediaJob.id == job_id, MediaJob.entity_id == entity_id))


async def media_job_list_workspace_ids(
    db: Any, *, entity_id: str, workspace_id: str | None, run_id: str | None, lineage_root: str | None,
) -> set[str]:
    """The Workspaces a job list's filters name; empty for a list outside any Workspace."""
    targets: set[str | None] = {workspace_id}
    if run_id:
        targets.add(await workflow_run_workspace_id(db, run_id=run_id, entity_id=entity_id))
    if lineage_root:
        root = await db.scalar(select(MediaJob).where(
            MediaJob.entity_id == entity_id,
            or_(MediaJob.id == lineage_root, MediaJob.params["lineage_root"].astext == lineage_root),
        ).order_by(MediaJob.created_at.asc()).limit(1))
        targets.add(await media_job_workspace_id(db, root) if root is not None else None)
    return {target for target in targets if target}
