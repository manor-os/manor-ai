"""A Workspace server build, run in a worker (services/workspace_server_builds.py)."""

from packages.core.celery_app import celery_app
from packages.core.tasks._runtime import run_in_worker


@celery_app.task(name="workspace.server_build", soft_time_limit=1800, time_limit=1900)
def run_server_build_task(build_id: str) -> str:
    from packages.core.services.workspace_server_builds import run_build

    return run_in_worker(run_build(build_id))


@celery_app.task(name="workspace.server_release", soft_time_limit=1800, time_limit=1900)
def run_server_release_task(build_id: str) -> None:
    """A ready build's release: a Blueprint's server after its install, or once the account it waits for connects."""
    from packages.core.services.workspace_server_builds import _release_when_built

    from packages.core.database import async_session

    return run_in_worker(_release_when_built(async_session, build_id))




@celery_app.task(name="workspace.repository_deploy", soft_time_limit=3600, time_limit=3700)
def run_repository_deploy_task(deploy_id: str) -> str:
    """One commit of a linked repository deployed to its Workspace (services/workspace_repository.py)."""
    from packages.core.services.workspace_repository import run_deploy

    return run_in_worker(run_deploy(deploy_id))
