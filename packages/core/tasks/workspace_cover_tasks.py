"""Background cover of a new Workspace (see services/workspace_cover)."""
import logging

from packages.core.celery_app import celery_app
from packages.core.tasks._runtime import run_in_worker

logger = logging.getLogger(__name__)

# A failed generation is tried once more after this long; then the page keeps its colour band.
RETRY_SECONDS = 120


@celery_app.task(name="workspace.generate_cover", bind=True, max_retries=1, soft_time_limit=300, time_limit=330)
def generate_workspace_cover_task(self, workspace_id: str):
    from packages.core.services.workspace_cover import generate_workspace_cover

    try:
        result = run_in_worker(generate_workspace_cover(workspace_id))
    except Exception as exc:  # noqa: BLE001 - a cover never fails anything else
        logger.warning("cover generation raised for Workspace %s", workspace_id, exc_info=True)
        result = {"status": "failed", "reason": repr(exc)}
    if result.get("status") == "failed":
        if self.request.retries < self.max_retries:
            raise self.retry(countdown=RETRY_SECONDS)
        # Seen by operators only: the Workspace opens on its colour band.
        logger.warning("Workspace %s keeps its colour band: %s", workspace_id, result.get("reason"))
    return {"workspace_id": workspace_id, **result}
