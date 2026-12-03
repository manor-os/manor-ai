"""Builds of a Workspace's independent code server: a repository in, an image out.

A build takes its code from a GitHub repository (resolved to one commit
first; a public one is read without an account, a private one with the
requester's GitHub connection), or from one of the Workspace's own code
projects. It runs on a build machine of the pool
``WORKSPACE_SERVER_BUILD_POOL`` (sandbox-service/sandbox/builder.py), never on
the machines that run customers' services: a fresh container with no network
that reaches only registries and package hosts. The record here
(``WorkspaceServerBuild``) follows it and keeps the image it made, or why not.

An independent server is a Workspace's own service (level 2), so it comes with
the Pro plan and above and stays within the company's rules, like the rest.

``request_build`` checks and records (the caller commits, then ``enqueue``s);
``run_build`` does the work in a worker. The source is streamed to the build
machine as it is read (``WORKSPACE_SERVER_SOURCE_MAX_MB``, default 200 MB),
never held whole.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.config import get_settings
from packages.core.models.workspace_runtime import WorkspaceServerBuild

logger = logging.getLogger(__name__)

CHUNK_BYTES = 256 * 1024
LOG_TAIL_CHARS = 64 * 1024
POLL_SECONDS = 2.0
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
_REF = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_DOCKERFILE = re.compile(r"^[A-Za-z0-9._/-]{1,300}$")
FINISHED = ("succeeded", "failed")


class ServerBuildError(Exception):
    """A build Manor will not start; ``code`` says why."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def unavailable_reason() -> str | None:
    if not get_settings().WORKSPACE_SERVER_BUILD_POOL:
        return "Independent servers are not turned on here yet."
    return None


def parse_source(raw: Any) -> dict[str, str]:
    """``{"kind": "github", "repo": "owner/name", "ref"?, "path"?}`` or ``{"kind": "project", "project_id"}``.

    ``path`` builds one folder of the repository, as if it were the whole source.
    """
    if not isinstance(raw, dict):
        raise ServerBuildError("bad_source", "Say where the code is: a GitHub repository or a code project.")
    kind = raw.get("kind")
    if kind == "github":
        repo = str(raw.get("repo") or "").strip().removeprefix("https://github.com/").removesuffix(".git")
        if not _REPO.match(repo):
            raise ServerBuildError("bad_source", "The repository must be owner/name, as on GitHub.")
        ref = str(raw.get("ref") or "").strip()
        if ref and (not _REF.match(ref) or ".." in ref):
            raise ServerBuildError("bad_source", "The branch, tag or commit is not a usable name.")
        path = str(raw.get("path") or "").strip().strip("/")
        if path and (not _DOCKERFILE.match(path) or ".." in path.split("/")):
            raise ServerBuildError("bad_source", "The folder must stay inside the repository.")
        return {"kind": "github", "repo": repo, **({"ref": ref} if ref else {}), **({"path": path} if path else {})}
    if kind == "project":
        project_id = str(raw.get("project_id") or "").strip()
        if not project_id:
            raise ServerBuildError("bad_source", "Name the code project to build.")
        return {"kind": "project", "project_id": project_id}
    raise ServerBuildError("bad_source", "The source must be a GitHub repository or a code project.")


async def _github_token(db: AsyncSession, *, entity_id: str, user_id: str | None) -> str:
    from packages.core.ai.runtime.dynamic_mcp import runtime_resolve_mcp_bearer_token
    from packages.core.database import async_session
    from packages.core.services.agent_permission_service import can_use_integration

    if not user_id:
        raise ServerBuildError("github_not_connected", "A build from GitHub needs the person who asks for it.")
    decision = await can_use_integration(db, provider="github", entity_id=entity_id, user_id=user_id,
                                         allow_env_fallback=False)
    if not decision.allowed:
        raise ServerBuildError("github_not_connected", "Connect GitHub first: the build reads the repository with "
                               "your connection.")
    token = await runtime_resolve_mcp_bearer_token(
        server_key="github", user_id=user_id, entity_id=entity_id, scope=decision.scope,
        integration_account_id=decision.account_id, allow_env_fallback=False, session_factory=async_session,
    )
    if not token:
        raise ServerBuildError("github_not_connected", "Your GitHub connection could not be used. Reconnect it.")
    return token


async def _publicly_readable(repo: str) -> bool:
    """Whether GitHub gives this repository to anyone; a private one needs the requester's connection."""
    from packages.core.services import github_public

    try:
        await github_public.refs(repo)
    except github_public.GitHubReadError as exc:
        if exc.code == "not_readable":
            return False
        raise ServerBuildError("source_unreachable", exc.message) from None
    return True


async def request_build(
    db: AsyncSession, *, entity_id: str, workspace_id: str, user_id: str | None, source: Any,
    dockerfile: str = "Dockerfile", release: dict[str, Any] | None = None,
) -> WorkspaceServerBuild:
    """Check a build may start and record it (queued). The caller commits, then calls ``enqueue``.

    ``release`` (release settings) makes it a deploy: once the build succeeds it
    is released with them, rehearsal first, as a release from the page would be.
    """
    from packages.core.services.company_rules import CompanyRuleError, require_level

    reason = unavailable_reason()
    if reason:
        raise ServerBuildError("servers_unavailable", reason)
    try:
        await require_level(db, entity_id=entity_id, level=2, workspace_id=workspace_id)
    except CompanyRuleError as exc:
        raise ServerBuildError(exc.code, exc.message) from None
    parsed = parse_source(source)
    plan = None
    if release is not None:
        from packages.core.services.workspace_server_runner import ServerError, parse_settings

        if not isinstance(release, dict):
            raise ServerBuildError("bad_settings", "release must be the release settings (an object).")
        try:
            parse_settings(release)  # refused now, not after a build
        except ServerError as exc:
            raise ServerBuildError(exc.code, exc.message) from None
        plan = {"settings": dict(release), "auto": True}
    dockerfile = (dockerfile or "Dockerfile").strip()
    if not _DOCKERFILE.match(dockerfile) or ".." in dockerfile:
        raise ServerBuildError("bad_dockerfile", "The Dockerfile path must stay inside the source.")
    if parsed["kind"] == "github":
        if not await _publicly_readable(parsed["repo"]):
            await _github_token(db, entity_id=entity_id, user_id=user_id)  # fail now, not in the worker
    else:
        from packages.core.ai.runtime.code_projects import load_project

        project = await load_project(db, entity_id, parsed["project_id"])
        if project is None or project.workspace_id != workspace_id:
            raise ServerBuildError("bad_source", "That code project is not one of this Workspace's.")
        parsed["name"] = project.name
    row = WorkspaceServerBuild(entity_id=entity_id, workspace_id=workspace_id, source=parsed,
                               dockerfile=dockerfile, status="queued", requested_by=user_id, release_plan=plan)
    db.add(row)
    await db.flush()
    return row


def enqueue(build_id: str) -> None:
    from packages.core.tasks.workspace_server_tasks import run_server_build_task

    run_server_build_task.delay(build_id)


async def list_builds(db: AsyncSession, workspace_id: str, *, limit: int = 20) -> list[WorkspaceServerBuild]:
    return list((await db.execute(
        select(WorkspaceServerBuild).where(WorkspaceServerBuild.workspace_id == workspace_id)
        .order_by(WorkspaceServerBuild.created_at.desc()).limit(limit)
    )).scalars())


def view(row: WorkspaceServerBuild, *, with_log: bool = False) -> dict[str, Any]:
    shown = {
        "build_id": row.id, "status": row.status, "source": row.source, "dockerfile": row.dockerfile,
        "image": row.image, "error": row.error, "error_code": row.error_code, "refused": row.refused or [],
        "generated_dockerfile": row.generated_dockerfile, "requested_by": row.requested_by,
        "release_plan": row.release_plan,
        "created_at": row.created_at, "started_at": row.started_at, "finished_at": row.finished_at,
    }
    if with_log:
        shown["log_tail"] = row.log_tail or ""
    return shown


# ── the build, in a worker ─────────────────────────────────────────────


def _tag(row: WorkspaceServerBuild) -> str:
    repo = get_settings().WORKSPACE_SERVER_IMAGE_REPO.strip("/").lower() or "manor-servers"
    return f"{repo}/{row.entity_id.lower()}/{row.workspace_id.lower()}:{row.id.lower()}"


def source_max_bytes() -> int:
    return max(1, get_settings().WORKSPACE_SERVER_SOURCE_MAX_MB) * 1024 * 1024


def _too_large(what: str) -> ServerBuildError:
    return ServerBuildError("source_too_large", f"{what} is larger than {get_settings().WORKSPACE_SERVER_SOURCE_MAX_MB} MB.")


async def _within_limit(chunks: AsyncIterator[bytes], what: str) -> AsyncIterator[bytes]:
    """Pass the chunks on, stopping the transfer once they pass the size limit."""
    limit, total = source_max_bytes(), 0
    async for chunk in chunks:
        total += len(chunk)
        if total > limit:
            raise _too_large(what)
        yield chunk


@dataclass
class PreparedSource:
    """Where the code will be read from, ready to stream; ``source`` names the exact commit or project."""

    source: dict[str, Any]
    token: str = ""  # GitHub: the requester's connection, for a private repository; none for a public one
    archive_path: str = ""  # a code project, packed

    @contextlib.asynccontextmanager
    async def open(self):
        """The source as .tar.gz chunks, read as they are sent: never held whole."""
        if self.source["kind"] == "github" and not self.archive_path and not self.token:
            from packages.core.services import github_public

            try:
                async with github_public.archive(self.source["repo"], self.source["sha"]) as chunks:
                    # A folder is taken from the whole archive (``_download`` bounds it); the folder is checked after.
                    yield chunks if self.source.get("path") else _within_limit(chunks, "The repository")
            except github_public.GitHubReadError as exc:
                raise ServerBuildError("source_unreachable", exc.message) from None
            return
        if self.source["kind"] == "github" and not self.archive_path:
            import httpx

            repo, sha = self.source["repo"], self.source["sha"]
            async with httpx.AsyncClient(base_url="https://api.github.com", headers=_github_headers(self.token),
                                         timeout=120, follow_redirects=True) as http:
                async with http.stream("GET", f"/repos/{repo}/tarball/{sha}") as response:
                    if response.status_code != 200:
                        raise ServerBuildError("source_unreachable", f"GitHub did not send {repo} at {sha[:12]}.")
                    chunks = response.aiter_bytes(CHUNK_BYTES)
                    yield chunks if self.source.get("path") else _within_limit(chunks, "The repository")
            return
        yield _within_limit(_file_chunks(self.archive_path), "The code project" if self.source["kind"] == "project"
                            else "The folder")

    def cleanup(self) -> None:
        if self.archive_path:
            with contextlib.suppress(OSError):
                os.unlink(self.archive_path)


def _github_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "manor-server-build"}


async def _file_chunks(path: str) -> AsyncIterator[bytes]:
    with open(path, "rb") as source:
        while chunk := await asyncio.to_thread(source.read, CHUNK_BYTES):
            yield chunk


async def _github_commit(db: AsyncSession, row: WorkspaceServerBuild) -> tuple[str, str]:
    """The GitHub token to read with (none for a public repository) and the commit the ref names now."""
    import httpx

    from packages.core.services import github_public

    repo, ref = row.source["repo"], row.source.get("ref") or ""
    try:
        return "", github_public.commit_for(await github_public.refs(repo), ref)
    except github_public.GitHubReadError as exc:
        if exc.code != "not_readable":
            raise ServerBuildError("source_unreachable", exc.message) from None
    token = await _github_token(db, entity_id=row.entity_id, user_id=row.requested_by)
    repo, ref = row.source["repo"], row.source.get("ref") or "HEAD"
    async with httpx.AsyncClient(base_url="https://api.github.com", headers=_github_headers(token), timeout=60,
                                 follow_redirects=True) as http:
        commit = await http.get(f"/repos/{repo}/commits/{ref}")
    if commit.status_code in (401, 403, 404, 422):
        raise ServerBuildError("source_unreachable",
                               f"GitHub did not give {repo} at {ref} to your connection ({commit.status_code}).")
    commit.raise_for_status()
    return token, commit.json()["sha"]


def _project_archive(entity_root: str, root_path: str) -> str:
    """The code project packed as a .tar.gz in a temporary file (its path); the caller removes it."""
    from packages.core.ai.runtime.code_projects import project_files

    handle, path = tempfile.mkstemp(prefix="manor-server-source-", suffix=".tar.gz")
    os.close(handle)
    total = 0
    try:
        with tarfile.open(path, mode="w:gz") as tar:
            for relative, absolute in project_files(os.path.join(entity_root, root_path)):
                total += os.path.getsize(absolute)
                if total > source_max_bytes():
                    raise _too_large("The code project")
                tar.add(absolute, arcname=relative, recursive=False)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


async def _download(chunks: AsyncIterator[bytes]) -> str:
    """A whole repository's archive saved to a temporary file (its path), to take one folder from; the caller
    removes it. The folder is what must stay within the source limit; the archive may be up to
    ``WORKSPACE_REPOSITORY_ARCHIVE_MAX_MB``."""
    settings = get_settings()
    cap_mb = max(settings.WORKSPACE_SERVER_SOURCE_MAX_MB, settings.WORKSPACE_REPOSITORY_ARCHIVE_MAX_MB)
    handle, path = tempfile.mkstemp(prefix="manor-server-download-", suffix=".tar.gz")
    total = 0
    try:
        with os.fdopen(handle, "wb") as out:
            async for chunk in chunks:
                total += len(chunk)
                if total > cap_mb * 1024 * 1024:
                    raise ServerBuildError("source_too_large", f"The repository is larger than {cap_mb} MB.")
                await asyncio.to_thread(out.write, chunk)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def _folder_archive(archive_path: str, folder: str) -> str:
    """One folder of a GitHub archive (one top folder, then the files) packed on its own; its path."""
    handle, path = tempfile.mkstemp(prefix="manor-server-source-", suffix=".tar.gz")
    os.close(handle)
    found = False
    try:
        with tarfile.open(archive_path, "r:gz") as source, tarfile.open(path, "w:gz") as out:
            for member in source:
                _top, _, inner = member.name.partition("/")
                if inner != folder and not inner.startswith(folder + "/"):
                    continue
                relative = inner[len(folder):].lstrip("/")
                if not relative:
                    continue
                found = True
                member.name = relative
                out.addfile(member, source.extractfile(member) if member.isfile() else None)
        if not found:
            raise ServerBuildError("source_unreachable", f"The repository has no folder {folder}.")
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


async def _prepare_source(db: AsyncSession, row: WorkspaceServerBuild) -> PreparedSource:
    if row.source["kind"] == "github":
        token, sha = await _github_commit(db, row)
        prepared = PreparedSource(source={**row.source, "sha": sha}, token=token)
        folder = row.source.get("path") or ""
        if not folder:
            return prepared
        async with prepared.open() as chunks:
            whole = await _download(chunks)
        try:
            prepared.archive_path = await asyncio.to_thread(_folder_archive, whole, folder)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(whole)
        return prepared
    from packages.core.ai.runtime.code_projects import load_project
    from packages.core.ai.runtime.file_actions import runtime_entity_file_root

    project = await load_project(db, row.entity_id, row.source["project_id"])
    entity_root = runtime_entity_file_root(row.entity_id)
    if project is None or entity_root is None:
        raise ServerBuildError("source_unreachable", "The code project is gone or its files cannot be read.")
    path = await asyncio.to_thread(_project_archive, entity_root, project.root_path)
    return PreparedSource(source=row.source, archive_path=path)


async def _builder_url(db: AsyncSession) -> str:
    from packages.core.models.runtime_run import SandboxRunner, SandboxRunnerStatus
    from packages.core.services.sandbox_queue_service import normalize_runner_pool

    pool = normalize_runner_pool(get_settings().WORKSPACE_SERVER_BUILD_POOL)
    runner = (await db.execute(
        select(SandboxRunner).where(SandboxRunner.pool == pool,
                                    SandboxRunner.status == SandboxRunnerStatus.HEALTHY.value)
        .order_by(SandboxRunner.active_count).limit(1)
    )).scalar_one_or_none()
    if runner is None:
        raise ServerBuildError("no_builder", "No build machine is available right now. Try again shortly.")
    return runner.base_url


async def _save(session_factory, build_id: str, **changes) -> None:
    async with session_factory() as db:
        row = await db.get(WorkspaceServerBuild, build_id)
        if row is not None:
            for key, value in changes.items():
                setattr(row, key, value)
            await db.commit()


async def run_build(build_id: str, *, session_factory=None) -> str:
    """Fetch the source, build it on a build machine, keep the outcome. Returns the final status."""
    from packages.core.services.sandbox_sdk.exceptions import SandboxError, SandboxRunnerOutdatedError
    from packages.core.services.sandbox_session_service import sandbox_runner_client

    if session_factory is None:
        from packages.core.database import async_session as session_factory
    async with session_factory() as db:
        row = await db.get(WorkspaceServerBuild, build_id)
        if row is None or row.status in FINISHED:
            return row.status if row else "missing"
        row.status, row.started_at = "fetching", datetime.now(timezone.utc)
        await db.commit()
        try:
            base_url = await _builder_url(db)
            prepared = await _prepare_source(db, row)
        except ServerBuildError as exc:
            await _fail(session_factory, build_id, exc.code, exc.message)
            return "failed"
        tag, dockerfile = _tag(row), row.dockerfile

    deadline = asyncio.get_running_loop().time() + get_settings().WORKSPACE_SERVER_BUILD_TIMEOUT_SECONDS
    try:
        await _save(session_factory, build_id, source=prepared.source)
        async with sandbox_runner_client(base_url, timeout=300) as client:
            async with prepared.open() as chunks:
                await client.put_build_source(build_id, chunks)
            await _save(session_factory, build_id, status="building")
            await client.start_build(build_id, tag=tag, dockerfile=dockerfile)
            while True:
                state = await client.get_build(build_id)
                if state["status"] in FINISHED or asyncio.get_running_loop().time() > deadline:
                    break
                if state["status"] == "pushing":
                    await _save(session_factory, build_id, status="pushing")
                await asyncio.sleep(POLL_SECONDS)
    except ServerBuildError as exc:
        await _fail(session_factory, build_id, exc.code, exc.message)
        return "failed"
    except SandboxRunnerOutdatedError:
        await _fail(session_factory, build_id, "builder_outdated",
                    "The build machines here cannot build images yet. Ask the Manor operator to set them up.")
        return "failed"
    except SandboxError as exc:
        code = getattr(exc, "code", "") or ""
        if code == "source_too_large":
            await _fail(session_factory, build_id, code, "The source is larger than the build machine takes.")
            return "failed"
        gone = getattr(exc, "status_code", None) == 404
        await _fail(session_factory, build_id, "builder_lost" if gone else "builder_failed",
                    "The build machine restarted during the build. Build again." if gone
                    else f"The build machine did not take the build: {str(exc)[:300]}")
        return "failed"
    finally:
        prepared.cleanup()
    if state["status"] not in FINISHED:
        await _fail(session_factory, build_id, "build_timeout", "The build took too long and was stopped waiting.")
        return "failed"
    await _save(
        session_factory, build_id, status=state["status"], image=state.get("image"),
        error=state.get("error"), error_code=state.get("error_code"), refused=state.get("refused") or None,
        log_tail=(state.get("log_tail") or "")[-LOG_TAIL_CHARS:],
        generated_dockerfile=state.get("generated_dockerfile"), finished_at=datetime.now(timezone.utc),
    )
    if state["status"] == "succeeded":
        await _release_when_built(session_factory, build_id)
    return state["status"]


def _deploy_note(source: dict[str, Any]) -> str:
    """What a deployed version is called: the commit or project it was built from."""
    if source.get("kind") == "github":
        at = (source.get("sha") or "")[:7] or source.get("ref") or ""
        return f"{source.get('repo', '')}@{at}".rstrip("@") or "deployed"
    return source.get("name") or "deployed"


async def _release_when_built(session_factory, build_id: str) -> None:
    """Release a build that is ready with its plan's settings, and keep what came of it.

    A deploy (just built) and a Blueprint's server (installed, or its missing
    account just connected) both come here. A Blueprint's server also says the
    outcome in the Workspace chat, since the people who installed it never
    opened the server page.
    """
    from packages.core.services import workspace_server_runner as server

    async with session_factory() as db:
        row = await db.get(WorkspaceServerBuild, build_id)
        plan = dict(row.release_plan or {}) if row is not None else {}
        if row is None or row.status != "succeeded" or not plan.get("auto") or "released" in (plan.get("outcome") or {}):
            return
        entity_id, workspace_id, user_id = row.entity_id, row.workspace_id, row.requested_by
        from_blueprint = (row.source or {}).get("kind") == "blueprint"
        note = (row.source or {}).get("note") if from_blueprint else _deploy_note(row.source or {})
    try:
        record = await server.release(session_factory, entity_id=entity_id, workspace_id=workspace_id,
                                      build_id=build_id, raw_settings={}, user_id=user_id, note=note)
        outcome: dict[str, Any] = {"released": record.version}
    except server.ServerError as exc:
        outcome = {"error": exc.code, "message": exc.message[:1000]}
        if exc.provider:
            outcome["provider"] = exc.provider
        if exc.rehearsal:
            outcome["rehearsal_id"] = exc.rehearsal.get("id")
    except Exception as exc:  # noqa: BLE001 - the build stays succeeded; the release says why it did not happen
        logger.warning("[server-build] release after build %s failed", build_id, exc_info=True)
        outcome = {"error": "release_failed", "message": f"The release could not run: {type(exc).__name__}"}
    await _save(session_factory, build_id, release_plan={**plan, "outcome": outcome})
    if from_blueprint:
        try:
            await _tell_workspace(session_factory, entity_id=entity_id, workspace_id=workspace_id,
                                  user_id=user_id, outcome=outcome)
        except Exception:  # noqa: BLE001 - the release stands; only its notice is missing
            logger.warning("[server-build] notice for build %s not posted", build_id, exc_info=True)


async def _tell_workspace(session_factory, *, entity_id: str, workspace_id: str, user_id: str | None,
                          outcome: dict[str, Any]) -> None:
    """One event row in the Workspace chat: live (with its address), waiting for an account, or not live and why."""
    from packages.core.i18n import t
    from packages.core.models.user import User
    from packages.core.services import workspace_server_runner as server
    from packages.core.services.workspace_language import workspace_language
    from packages.core.workspace_chat.service import post_message

    async with session_factory() as db:
        user = await db.get(User, user_id) if user_id else None
        locale = await workspace_language(workspace_id, db=db) or getattr(user, "locale", None) or "en"
        url = None
        if "released" in outcome:
            entry = server.entry_payload(await server.entry_site(db, workspace_id))
            url = entry["url"] if entry else None
            body = (t("workspace_server.notice_live_at", locale=locale, url=entry["url"]) if entry
                    else t("workspace_server.notice_live", locale=locale))
        elif outcome.get("error") == "account_missing":
            body = t("workspace_server.notice_waiting_account", locale=locale, provider=outcome.get("provider") or "")
        elif outcome.get("error") == "credits_exhausted":
            body = t("workspace_server.notice_waiting_credits", locale=locale)
        else:
            body = t("workspace_server.notice_not_live", locale=locale, reason=outcome.get("message") or "")
        await post_message(db, entity_id=entity_id, workspace_id=workspace_id, body=body, message_kind="system",
                           author_kind="system", refs=[{"type": "workspace_server", "id": workspace_id}],
                           meta={"workspace_server_outcome": outcome, **({"workspace_server_url": url} if url else {})})
        await db.commit()


def release_after_commit(db: AsyncSession, build_id: str) -> None:
    """Queue a ready build's release once the caller's transaction commits; nothing if it rolls back."""
    from sqlalchemy import event

    def queue(_session) -> None:
        from packages.core.tasks.workspace_server_tasks import run_server_release_task

        run_server_release_task.delay(build_id)

    event.listen(db.sync_session, "after_commit", queue, once=True)


async def release_waiting_for(db: AsyncSession, *, entity_id: str, provider: str) -> list[str]:
    """Builds of this company waiting for a ``provider`` account: queue their release after the caller commits."""
    from packages.core.services.provider_keys import canonical_provider_key

    provider = canonical_provider_key(provider)
    rows = (await db.execute(select(WorkspaceServerBuild).where(
        WorkspaceServerBuild.entity_id == entity_id, WorkspaceServerBuild.status == "succeeded",
        WorkspaceServerBuild.release_plan["outcome"]["error"].as_string() == "account_missing",
        WorkspaceServerBuild.release_plan["outcome"]["provider"].as_string() == provider,
    ))).scalars().all()
    waiting = [row.id for row in rows if (row.release_plan or {}).get("auto")]
    for build_id in waiting:
        release_after_commit(db, build_id)
    return waiting




async def _fail(session_factory, build_id: str, code: str, message: str) -> None:
    await _save(session_factory, build_id, status="failed", error=message, error_code=code,
                finished_at=datetime.now(timezone.utc))
