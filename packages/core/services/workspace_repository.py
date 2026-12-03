"""A Workspace deployed from a GitHub repository: every new commit on its branch is deployed.

Link a repository with nothing but its address (``link``). GitHub tells
Manor about each push through the link's webhook (``receive_signal``,
signed with the link's own secret); the pushed commit on the linked branch
is deployed (``run_deploy``), with the rights of the person who linked it.
Nothing polls GitHub. Pushes that arrive during a deploy are not lost: once
it ends, the newest one is deployed.

1. read the commit and find what it holds (``detect``): the Workspace's
   Blueprint (a source tree with ``manor.json``, a ``blueprint.json`` or a
   ``.manor`` package) and code the build machine can turn into a server (a
   Dockerfile, or a plainly recognisable Node or Python app);
2. a server is built from that commit and released, rehearsed on a copy of
   the data first (``workspace_server_builds``, the same as a deploy from
   the server page);
3. the Blueprint becomes the next release of the Workspace's own package and
   the Workspace takes it with the default choices, rehearsed first (the same
   routes a deploy from CI uses). When the commit also built the server, the
   Blueprint carries that server, so it never puts an older one back.

Whatever step fails, the Workspace keeps what it had, and the deploy says
which step stopped and why. Going back to an earlier deploy (``rollback``)
switches to its server version and Blueprint release, without building.

A public repository is read without any GitHub account (``github_public``).
A private one is read with a person's GitHub connection: the person asking
when they inspect, link or deploy by hand, and the person who linked it for
the deploys a push starts. Its token is fetched for that read and never kept;
when there is none (or it cannot read the repository) the step stops and says
to reconnect GitHub, and the Workspace keeps what it had.

Linking adds the push webhook on GitHub with the linking person's connection
(``ensure_hook``) and unlinking removes it. When Manor cannot add it (no
connection, no admin rights on the repository, an address GitHub cannot
reach), the link says why and shows the address and secret for a person to
add. Without the webhook a link still deploys on request (``deploy_now``),
never on a timer.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import posixpath
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.config import get_settings
from packages.core.models.workspace_runtime import WorkspaceRepository, WorkspaceRepositoryDeploy
from packages.core.services import github_public

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running")
STALE_AFTER = timedelta(hours=2)
_BLUEPRINT_DEPTH = 3
_SERVER_SETTINGS = ("manor-server.json", "manor/manor-server.json", "manor/server.json")
_CODE_FILES = ("package.json", "requirements.txt", "pyproject.toml", "go.mod", "Cargo.toml", "Gemfile", "pom.xml",
               "composer.json", "Procfile")
_CODE_EXTENSIONS = (".py", ".js", ".mjs", ".ts", ".go", ".rb", ".java", ".php", ".rs", ".cs", ".kt")


class RepositoryError(Exception):
    """A link or deploy Manor will not do; ``code`` says why."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── reading a commit ───────────────────────────────────────────────────


class Snapshot:
    """One commit's files, from GitHub's archive, read from a temporary file."""

    def __init__(self, path: str):
        self.path = path
        self._tar = tarfile.open(path, "r:gz")
        self.files: dict[str, tarfile.TarInfo] = {}
        for member in self._tar.getmembers():
            _top, _, inner = member.name.partition("/")
            if inner and member.isfile():
                self.files[inner] = member

    def read(self, name: str) -> bytes:
        handle = self._tar.extractfile(self.files[name])
        return handle.read() if handle else b""

    def close(self) -> None:
        self._tar.close()
        with contextlib.suppress(OSError):
            os.unlink(self.path)


def _keep_folder(path: str, folder: str) -> str:
    """Only ``folder``'s files of a GitHub archive, in a new archive (same layout); its path. Refuses past the limit."""
    limit = max(1, get_settings().WORKSPACE_SERVER_SOURCE_MAX_MB) * 1024 * 1024
    handle, kept = tempfile.mkstemp(prefix="manor-repository-", suffix=".tar.gz")
    os.close(handle)
    total = 0
    try:
        with tarfile.open(path, "r|gz") as source, tarfile.open(kept, "w:gz") as out:
            for member in source:
                inner = member.name.partition("/")[2]
                if not member.isfile() or _within(folder, inner) is None:
                    continue
                total += member.size
                if total > limit:
                    raise RepositoryError("source_too_large", f"The folder {folder} is larger than "
                                          f"{get_settings().WORKSPACE_SERVER_SOURCE_MAX_MB} MB.")
                out.addfile(member, source.extractfile(member))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(kept)
        raise
    return kept


@contextlib.asynccontextmanager
async def snapshot(repo: str, sha: str, folder: str = "", token: str = ""):
    """The commit's files (``Snapshot``), downloaded once and removed afterwards.

    For a folder of a larger repository, the whole archive may be up to
    ``WORKSPACE_REPOSITORY_ARCHIVE_MAX_MB``; only the folder is kept, and it is
    what must stay within the source limit.
    """
    settings = get_settings()
    cap_mb = max(settings.WORKSPACE_SERVER_SOURCE_MAX_MB, settings.WORKSPACE_REPOSITORY_ARCHIVE_MAX_MB) if folder \
        else settings.WORKSPACE_SERVER_SOURCE_MAX_MB
    limit = max(1, cap_mb) * 1024 * 1024
    handle, path = tempfile.mkstemp(prefix="manor-repository-", suffix=".tar.gz")
    try:
        with os.fdopen(handle, "wb") as out:
            total = 0
            async with github_public.archive(repo, sha, token) as chunks:
                async for chunk in chunks:
                    total += len(chunk)
                    if total > limit:
                        raise RepositoryError("source_too_large", f"The repository is larger than {cap_mb} MB.")
                    await asyncio.to_thread(out.write, chunk)
        if folder:
            whole, path = path, await asyncio.to_thread(_keep_folder, path, folder)
            with contextlib.suppress(OSError):
                os.unlink(whole)
        files = await asyncio.to_thread(Snapshot, path)
    except github_public.GitHubReadError as exc:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise RepositoryError(exc.code, exc.message) from None
    except tarfile.TarError:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise RepositoryError("bad_archive", "GitHub's archive of the commit could not be read.") from None
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    try:
        yield files
    finally:
        files.close()


def _within(folder: str, name: str) -> str | None:
    """``name`` relative to ``folder``, or None when it is outside."""
    if not folder:
        return name
    return name[len(folder) + 1:] if name.startswith(folder + "/") else None


def _json(files: Snapshot, name: str) -> Any:
    try:
        return json.loads(files.read(name))
    except (ValueError, UnicodeDecodeError, KeyError):
        return None


def detect(files: Snapshot, folder: str = "") -> dict[str, Any]:
    """What a commit holds for a Workspace in ``folder``: its Blueprint, code that builds a server, the settings.

    ``{"blueprint": {"kind": "source" | "json" | "package", "path"} | None,
    "server": {"how": "dockerfile" | "node" | "python", "settings_path"?} | None,
    "code_without_server": bool}``. Paths are from the repository's root.
    """
    from packages.core.blueprints.source_tree import FORMAT, ROOT

    inside = {relative: name for name in files.files if (relative := _within(folder, name)) is not None}
    if folder and not inside:
        raise RepositoryError("no_such_folder", f"The repository has no folder {folder}.")

    def depth(relative: str) -> int:
        return relative.count("/") + 1

    blueprint = None
    trees = sorted((r for r in inside if posixpath.basename(r) == ROOT and depth(r) <= _BLUEPRINT_DEPTH
                    and (_json(files, inside[r]) or {}).get("format") == FORMAT), key=lambda r: (depth(r), r))
    if trees:
        blueprint = {"kind": "source", "path": inside[trees[0]]}
    else:
        payloads = sorted((r for r in inside if posixpath.basename(r) == "blueprint.json" and depth(r) <= 2
                           and isinstance(_json(files, inside[r]), dict)), key=lambda r: (depth(r), r))
        packages = sorted((r for r in inside if r.endswith(".manor") and depth(r) <= 2), key=lambda r: (depth(r), r))
        if payloads:
            blueprint = {"kind": "json", "path": inside[payloads[0]]}
        elif packages:
            blueprint = {"kind": "package", "path": inside[packages[0]]}

    server = None
    if "Dockerfile" in inside:
        server = {"how": "dockerfile"}
    elif "package.json" in inside and "start" in ((_json(files, inside["package.json"]) or {}).get("scripts") or {}):
        server = {"how": "node"}
    elif "requirements.txt" in inside and "Procfile" in inside and any(
        line.startswith("web:") for line in files.read(inside["Procfile"]).decode("utf-8", "replace").splitlines()
    ):
        server = {"how": "python"}
    if server is not None:
        settings = next((inside[r] for r in _SERVER_SETTINGS if r in inside), None)
        if settings:
            server["settings_path"] = settings
        server["fingerprint"] = _code_fingerprint(files, inside, blueprint)
    # Files the Blueprint carries (a Skill's scripts) are not the Workspace's server code.
    carried = (posixpath.dirname(blueprint["path"]) + "/") if blueprint and blueprint["kind"] == "source" else None
    code = server is None and any(
        (posixpath.basename(r) in _CODE_FILES or posixpath.splitext(r)[1] in _CODE_EXTENSIONS)
        and not (carried and (inside[r] + "/").startswith(carried) and carried != "/")
        for r in inside)
    return {"blueprint": blueprint, "server": server, "code_without_server": code}


def _code_fingerprint(files: Snapshot, inside: dict[str, str], blueprint: dict[str, Any] | None) -> str:
    """What the server is built from: every file in the folder except the Blueprint's own. Same digest, same server."""
    import hashlib

    carried = posixpath.dirname(blueprint["path"]) + "/" if blueprint and blueprint["kind"] == "source" else None
    skip = {blueprint["path"]} if blueprint and blueprint["kind"] != "source" else set()
    digest = hashlib.sha256()
    for relative in sorted(inside):
        name = inside[relative]
        if name in skip or (carried and carried != "/" and name.startswith(carried)):
            continue
        digest.update(relative.encode() + b"\0" + hashlib.sha256(files.read(name)).digest())
    return digest.hexdigest()


async def _unchanged_server(db: AsyncSession, workspace_id: str, fingerprint: str) -> int | None:
    """The server version in use, when it was built from exactly this code by an earlier deploy."""
    from packages.core.models.workspace_runtime import WorkspaceServer

    in_use = await db.scalar(select(WorkspaceServer.version).where(WorkspaceServer.workspace_id == workspace_id))
    if in_use is None:
        return None
    rows = (await db.execute(select(WorkspaceRepositoryDeploy).where(
        WorkspaceRepositoryDeploy.workspace_id == workspace_id, WorkspaceRepositoryDeploy.status == "deployed",
        WorkspaceRepositoryDeploy.server_version == in_use,
    ))).scalars().all()
    same = any(((row.found or {}).get("server") or {}).get("fingerprint") == fingerprint for row in rows)
    return in_use if same else None


def blueprint_file(files: Snapshot, found: dict[str, Any]) -> bytes:
    """The Blueprint the commit holds, as a file the release route takes (a .manor package or its JSON)."""
    kind, path = found["kind"], found["path"]
    if kind != "source":
        return files.read(path)
    folder = posixpath.dirname(path)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name in sorted(files.files):
            relative = _within(folder, name)
            if relative is None:
                continue
            data = files.read(name)
            info = tarfile.TarInfo(relative)
            info.size, info.mtime = len(data), 0
            archive.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def with_server(data: bytes, recipe: dict[str, Any]) -> bytes:
    """The Blueprint file carrying ``recipe`` as its server: the one this commit just built and released."""
    from packages.core.blueprints.package import is_package, pack, unpack
    from packages.core.services.workspace_server_runner import hosted_recipe

    if is_package(data):
        payload, assets = unpack(data)
    else:
        payload, assets = json.loads(data.decode("utf-8")), []
    declared = (payload.get("recipe") or {}).get("server") or {}
    hosted = isinstance(declared, dict) and declared.get("mode") == "author_hosted"
    payload.setdefault("recipe", {})["server"] = hosted_recipe(recipe) if hosted else recipe
    return pack(payload, assets) if is_package(data) else json.dumps(payload, ensure_ascii=False).encode("utf-8")


def server_settings(files: Snapshot, found: dict[str, Any]) -> dict[str, Any]:
    path = found.get("settings_path")
    if not path:
        return {}
    settings = _json(files, path)
    if not isinstance(settings, dict):
        raise RepositoryError("bad_settings", f"{path} is not a JSON object of release settings.")
    return settings


# ── linking ────────────────────────────────────────────────────────────


TokenFor = Callable[[], Awaitable[str]]


def connection(db: AsyncSession, *, entity_id: str, user_id: str | None, linked: bool = False) -> TokenFor:
    """How to get ``user_id``'s GitHub token, asked for only when a repository turns out to be private."""

    async def token() -> str:
        from packages.core.services.workspace_server_builds import ServerBuildError, _github_token

        try:
            return await _github_token(db, entity_id=entity_id, user_id=user_id)
        except ServerBuildError:
            raise RepositoryError("github_not_connected", (
                "This repository is private, and the GitHub connection of the person who linked it is missing or "
                "no longer works. They should reconnect GitHub (Settings > Integrations), then deploy again."
            ) if linked else (
                "This repository is private or does not exist. Connect a GitHub account that can read it "
                "(Settings > Integrations), then try again."
            )) from None

    return token


async def _read_refs(repo: str, token_for: TokenFor | None) -> tuple[github_public.Refs, str]:
    """The repository's refs, and the token they needed ("" for a public repository)."""
    try:
        return await github_public.refs(repo), ""
    except github_public.GitHubReadError as exc:
        if exc.code != "not_readable" or token_for is None:
            raise
    token = await token_for()
    return await github_public.refs(repo, token), token


async def resolve(url: str, *, branch: str | None = None, path: str | None = None,
                  token_for: TokenFor | None = None) -> tuple[dict[str, Any], str]:
    """Where a pasted address points: ``({"repo", "branch", "default_branch", "path", "sha", "private"}, token)``.

    ``branch`` is "" when the address names none (the default branch is then
    followed, even if it is renamed). A branch or folder given apart wins over
    the address's. ``token`` is what reading it needed ("" when public); it
    stays with the caller and is never returned to anyone.
    """
    try:
        repo, rest = github_public.parse_link(url)
        found, token = await _read_refs(repo, token_for)
        ref, folder = github_public.split_ref(found, rest)
        if github_public.is_sha(ref):
            raise github_public.GitHubReadError("bad_link", "Link a branch, not one commit: new commits are "
                                                "deployed as they are pushed to it.")
        if ref and ref not in found.branches:
            raise github_public.GitHubReadError("bad_link", f"{ref} is a tag. Link a branch: new commits are "
                                                "deployed as they are pushed to it.")
        if branch is not None:
            ref = branch.strip()
        if path is not None:
            folder = path.strip().strip("/")
        if ".." in folder.split("/"):
            raise github_public.GitHubReadError("bad_link", "The folder must stay inside the repository.")
        sha = github_public.commit_for(found, ref)
    except github_public.GitHubReadError as exc:
        raise RepositoryError(exc.code, exc.message) from None
    return ({"repo": repo, "branch": ref, "default_branch": found.default_branch, "path": folder, "sha": sha,
             "private": bool(token)}, token)


async def inspect(url: str, *, branch: str | None = None, path: str | None = None,
                  token_for: TokenFor | None = None) -> dict[str, Any]:
    """What linking this address would deploy now, read from its newest commit; nothing is saved."""
    where, token = await resolve(url, branch=branch, path=path, token_for=token_for)
    async with snapshot(where["repo"], where["sha"], where["path"], token) as files:
        found = await asyncio.to_thread(detect, files, where["path"])
    return {**where, "found": found,
            "commit": await github_public.commit_details(where["repo"], where["sha"], token)}


async def repository(db: AsyncSession, workspace_id: str) -> WorkspaceRepository | None:
    return (await db.execute(select(WorkspaceRepository).where(WorkspaceRepository.workspace_id == workspace_id))
            ).scalar_one_or_none()


async def _active(db: AsyncSession, workspace_id: str) -> WorkspaceRepositoryDeploy | None:
    """The deploy running (or about to) for this Workspace. One a stopped worker left behind is closed instead."""
    row = (await db.execute(select(WorkspaceRepositoryDeploy).where(
        WorkspaceRepositoryDeploy.workspace_id == workspace_id, WorkspaceRepositoryDeploy.status.in_(ACTIVE),
    ).order_by(WorkspaceRepositoryDeploy.created_at.desc()).limit(1))).scalar_one_or_none()
    if row is not None and row.created_at < _now() - STALE_AFTER:
        row.status, row.error_code, row.finished_at = "failed", "interrupted", _now()
        row.error = "The deploy was interrupted (Manor restarted while it ran). Deploy again."
        return None
    return row


def _new_deploy(row: WorkspaceRepository, *, sha: str, trigger: str, user_id: str | None,
                steps: list[str] | None = None) -> WorkspaceRepositoryDeploy:
    return WorkspaceRepositoryDeploy(
        entity_id=row.entity_id, workspace_id=row.workspace_id, repo=row.repo, branch=row.branch, path=row.path,
        sha=sha, trigger=trigger, status="queued", requested_by=user_id,
        steps=[{"key": key, "status": "pending"} for key in (steps or ["read"])],
    )


async def link(db: AsyncSession, *, entity_id: str, workspace_id: str, user_id: str, url: str,
               branch: str | None = None, path: str | None = None) -> tuple[WorkspaceRepository, WorkspaceRepositoryDeploy]:
    """Link (or relink) the Workspace to a repository and deploy its newest commit. The caller commits, then
    ``enqueue``s the deploy. A private repository is read with ``user_id``'s GitHub connection, now and for
    every deploy after."""
    where, _token = await resolve(url, branch=branch, path=path,
                                  token_for=connection(db, entity_id=entity_id, user_id=user_id))
    if await _active(db, workspace_id) is not None:
        raise RepositoryError("deploy_running", "A deploy is still running. Link again once it has finished.")
    row = await repository(db, workspace_id)
    if row is None:
        row = WorkspaceRepository(entity_id=entity_id, workspace_id=workspace_id, repo=where["repo"],
                                  linked_by=user_id)
        db.add(row)
    if row.hook_id and row.repo.lower() != where["repo"].lower():
        await _remove_hook(db, row, user_id=user_id)  # it moves to another repository
    row.repo, row.branch, row.path, row.linked_by = where["repo"], where["branch"], where["path"], user_id
    row.auto, row.last_seen_sha = True, where["sha"]
    deploy = _new_deploy(row, sha=where["sha"], trigger="link", user_id=user_id)
    db.add(deploy)
    await db.flush()
    await ensure_hook(db, row, user_id=user_id, again=True)
    return row, deploy


async def unlink(db: AsyncSession, workspace_id: str, *, user_id: str | None = None) -> dict[str, Any] | None:
    """Stop deploying from the repository; None when it was not linked. What it deployed stays; so does the
    list of deploys. The webhook Manor added on GitHub is removed: ``hook_left`` names the repository when it
    could not be (its signals are then refused, and a person removes it in GitHub)."""
    row = await repository(db, workspace_id)
    if row is None:
        return None
    left = row.repo if row.hook_id and not await _remove_hook(db, row, user_id=user_id) else None
    await db.delete(row)
    return {"hook_left": left}


async def deploy_now(db: AsyncSession, *, workspace_id: str, user_id: str,
                     sha: str | None = None) -> WorkspaceRepositoryDeploy:
    """Deploy the branch's newest commit now (or one earlier commit again). The caller commits, then enqueues."""
    row = await repository(db, workspace_id)
    if row is None:
        raise RepositoryError("not_linked", "This Workspace is not linked to a repository.")
    if await _active(db, workspace_id) is not None:
        raise RepositoryError("deploy_running", "A deploy is already running.")
    if sha:
        if not github_public.is_sha(sha):
            raise RepositoryError("bad_commit", "Name the commit by its full id.")
    else:
        try:
            refs, _token = await _read_refs(row.repo, connection(db, entity_id=row.entity_id, user_id=user_id))
            sha = github_public.commit_for(refs, row.branch)
        except github_public.GitHubReadError as exc:
            raise RepositoryError(exc.code, exc.message) from None
        row.last_seen_sha = sha
    deploy = _new_deploy(row, sha=sha, trigger="manual", user_id=user_id)
    db.add(deploy)
    await db.flush()
    if row.auto:
        await ensure_hook(db, row, user_id=user_id)  # e.g. GitHub was connected since the link
    return deploy


async def rollback(db: AsyncSession, *, workspace_id: str, user_id: str, deploy_id: str) -> WorkspaceRepositoryDeploy:
    """Go back to what an earlier deploy put in place: its server version and its Blueprint release. No build."""
    target = await db.get(WorkspaceRepositoryDeploy, deploy_id)
    if target is None or target.workspace_id != workspace_id or target.status != "deployed":
        raise RepositoryError("not_found", "That deploy did not finish, so there is nothing to go back to.")
    if target.server_version is None and not target.blueprint_version:
        raise RepositoryError("nothing_to_restore", "That deploy changed nothing that can be put back.")
    if await _active(db, workspace_id) is not None:
        raise RepositoryError("deploy_running", "A deploy is still running.")
    steps = [key for key, value in (("switch", target.server_version), ("update", target.blueprint_version))
             if value]
    deploy = WorkspaceRepositoryDeploy(
        entity_id=target.entity_id, workspace_id=workspace_id, repo=target.repo, branch=target.branch,
        path=target.path, sha=target.sha, trigger="rollback", status="queued", requested_by=user_id,
        commit=target.commit, found=target.found, server_version=target.server_version,
        blueprint_version=target.blueprint_version, steps=[{"key": key, "status": "pending"} for key in steps],
    )
    db.add(deploy)
    await db.flush()
    return deploy


async def set_auto(db: AsyncSession, workspace_id: str, auto: bool, *, user_id: str | None = None) -> WorkspaceRepository:
    """Turn deploying each push on or off. Turning it on adds the webhook on GitHub when it is still missing."""
    row = await repository(db, workspace_id)
    if row is None:
        raise RepositoryError("not_linked", "This Workspace is not linked to a repository.")
    row.auto = auto
    if auto:
        await ensure_hook(db, row, user_id=user_id)
    return row


# ── the webhook on GitHub ──────────────────────────────────────────────


def _public_address(url: str) -> bool:
    """Whether GitHub can send to ``url``: https, on a name the internet resolves."""
    import ipaddress
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or host == "localhost" or host.endswith((".localhost", ".local", ".test")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host


async def github_connected(db: AsyncSession, *, entity_id: str, user_id: str) -> bool:
    """Whether this person has a GitHub connection Manor may use (to read a private repository, to add the webhook)."""
    from packages.core.services.agent_permission_service import can_use_integration

    decision = await can_use_integration(db, provider="github", entity_id=entity_id, user_id=user_id,
                                         allow_env_fallback=False)
    return bool(decision.allowed)


async def _hook_tokens(db: AsyncSession, row: WorkspaceRepository, user_id: str | None):
    """GitHub tokens that may manage the link's webhook: the acting person's, then the linker's."""
    from packages.core.services.workspace_server_builds import ServerBuildError, _github_token

    for person in dict.fromkeys(filter(None, (user_id, row.linked_by))):
        try:
            yield await _github_token(db, entity_id=row.entity_id, user_id=person)
        except ServerBuildError:
            continue


async def ensure_hook(db: AsyncSession, row: WorkspaceRepository, *, user_id: str | None, again: bool = False) -> None:
    """Add the push webhook on GitHub for this link, with a GitHub connection that may manage the repository.

    Never fails the caller: when Manor cannot add it, ``hook_problem`` says why and the page shows the address
    and secret for a person to add. A webhook already added is left alone unless ``again``.
    """
    if row.hook_id and not again:
        return
    url, problem = hook_url(row.workspace_id), "github_not_connected"
    if not _public_address(url):
        row.hook_id, row.hook_problem = None, "address_not_public"
        return
    async for token in _hook_tokens(db, row, user_id):
        try:
            row.hook_id = await github_public.ensure_push_hook(row.repo, token, url=url, secret=hook_secret(row))
            row.hook_problem = None
            return
        except github_public.GitHubReadError as exc:
            problem = exc.code
            # GitHub's own words, so the reason on the page can be traced to what it refused.
            logger.warning("[repository] webhook not added workspace=%s repo=%s code=%s: %s",
                           row.workspace_id, row.repo, exc.code, exc.message)
    row.hook_id, row.hook_problem = None, problem


async def _remove_hook(db: AsyncSession, row: WorkspaceRepository, *, user_id: str | None) -> bool:
    """Take the link's webhook off GitHub; False when no connection could."""
    async for token in _hook_tokens(db, row, user_id):
        if await github_public.delete_hook(row.repo, token, str(row.hook_id)):
            row.hook_id = None
            return True
    return False


def enqueue(deploy_id: str) -> None:
    from packages.core.tasks.workspace_server_tasks import run_repository_deploy_task

    run_repository_deploy_task.delay(deploy_id)


# ── deploying, in a worker ─────────────────────────────────────────────


class _Failed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _Run:
    """One deploy's record, saved as each step moves."""

    def __init__(self, session_factory, deploy_id: str):
        self.session_factory = session_factory
        self.deploy_id = deploy_id

    async def save(self, **changes: Any) -> None:
        async with self.session_factory() as db:
            row = await db.get(WorkspaceRepositoryDeploy, self.deploy_id)
            if row is None:
                return
            for key, value in changes.items():
                setattr(row, key, value)
            await db.commit()
            where = (row.entity_id, row.workspace_id, row.status)
        await announce(where[0], where[1], self.deploy_id, where[2])

    async def step(self, key: str, status: str, detail: str | None = None, *, add: list[str] | None = None) -> None:
        async with self.session_factory() as db:
            row = await db.get(WorkspaceRepositoryDeploy, self.deploy_id)
            if row is None:
                return
            steps = [dict(item) for item in row.steps or []]
            for name in add or []:
                if not any(item["key"] == name for item in steps):
                    steps.append({"key": name, "status": "pending"})
            for item in steps:
                if item["key"] == key:
                    item["status"] = status
                    if detail:
                        item["detail"] = detail[:500]
                    else:
                        item.pop("detail", None)
            row.steps = steps
            await db.commit()
            where = (row.entity_id, row.workspace_id, row.status)
        await announce(where[0], where[1], self.deploy_id, where[2])


def _http_failure(exc: Exception) -> _Failed:
    """A route's refusal, in the words it gave."""
    status = getattr(exc, "status_code", 0)
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        message = str(detail.get("message") or detail.get("code") or "")
        rehearsal = detail.get("rehearsal") or {}
        failed = next((step for step in rehearsal.get("steps") or [] if not step.get("passed", True)), None)
        if failed:
            message = f"{message} ({failed.get('name') or failed.get('step')}: {str(failed.get('detail') or '')[:300]})"
        return _Failed(str(detail.get("code") or f"http_{status}"), message or f"Refused ({status}).")
    return _Failed(f"http_{status}", str(detail or exc)[:1000])


async def _user(db: AsyncSession, user_id: str):
    from packages.core.models.user import User

    user = await db.get(User, user_id)
    if user is None or getattr(user, "deleted_at", None) is not None:
        raise _Failed("person_gone", "The person this deploys as can no longer sign in. Link the repository again.")
    return user


async def _installed_version(db: AsyncSession, workspace_id: str) -> str | None:
    from packages.core.blueprints.freshness import BLUEPRINT_VERSION_KEY, installed_blueprint_record
    from packages.core.models.workspace import Workspace

    ws = await db.get(Workspace, workspace_id, populate_existing=True)
    return installed_blueprint_record(ws.settings).get(BLUEPRINT_VERSION_KEY) if ws else None


async def _publish_and_update(run: _Run, *, workspace_id: str, user_id: str, data: bytes, notes: str) -> str:
    """The Blueprint file as the next release of the Workspace's package, then the Workspace updated to it."""
    from fastapi import HTTPException, UploadFile

    from apps.api.routers.workspaces import publish_workspace_package_release

    await run.step("publish", "running")
    try:
        async with run.session_factory() as db:
            user = await _user(db, user_id)
            released = await publish_workspace_package_release(
                workspace_id, file=UploadFile(io.BytesIO(data), filename="blueprint"),
                release_notes=notes or None, dry_run=False, adopt=True, user=user, db=db)
    except HTTPException as exc:
        failure = _http_failure(exc)
        await run.step("publish", "failed", failure.message)
        raise failure from None
    version = str(released["version"])
    await run.save(blueprint_version=version)
    await run.step("publish", "done", f"v{version}" if released.get("published") else f"v{version}, unchanged")
    await _update_to(run, workspace_id=workspace_id, user_id=user_id, version=version)
    return version


async def _update_to(run: _Run, *, workspace_id: str, user_id: str, version: str) -> None:
    from fastapi import HTTPException

    from apps.api.routers.workspaces import BlueprintRecommendedUpgradeRequest, apply_recommended_blueprint_upgrade

    await run.step("update", "running")
    async with run.session_factory() as db:
        if await _installed_version(db, workspace_id) == version:
            await run.step("update", "skipped", f"Already on v{version}")
            return
    try:
        async with run.session_factory() as db:
            user = await _user(db, user_id)
            result = await apply_recommended_blueprint_upgrade(
                workspace_id, BlueprintRecommendedUpgradeRequest(target_version=version), user=user, db=db)
    except HTTPException as exc:
        failure = _http_failure(exc)
        await run.step("update", "failed", failure.message)
        raise failure from None
    updated = len((result or {}).get("updated") or [])
    kept = len((result or {}).get("kept_yours") or [])
    await run.step("update", "done", f"{updated} updated, {kept} of the Workspace's own edits kept")


async def _build_server(run: _Run, *, entity_id: str, workspace_id: str, user_id: str, repo: str, sha: str,
                        folder: str, settings: dict[str, Any]) -> int:
    """Build the commit's server and release it (rehearsed first); the version now in use."""
    from packages.core.models.workspace_runtime import WorkspaceServerBuild
    from packages.core.services import workspace_server_builds as builds

    await run.step("build", "running")
    try:
        async with run.session_factory() as db:
            row = await builds.request_build(
                db, entity_id=entity_id, workspace_id=workspace_id, user_id=user_id,
                source={"kind": "github", "repo": repo, "ref": sha, **({"path": folder} if folder else {})},
                release=settings)
            build_id = row.id
            await db.commit()
    except builds.ServerBuildError as exc:
        await run.step("build", "failed", exc.message)
        raise _Failed(exc.code, exc.message) from None
    await run.save(build_id=build_id)
    await builds.run_build(build_id, session_factory=run.session_factory)
    async with run.session_factory() as db:
        built = await db.get(WorkspaceServerBuild, build_id)
        status, error, plan = built.status, built.error, dict(built.release_plan or {})
    if status != "succeeded":
        await run.step("build", "failed", error)
        raise _Failed("build_failed", error or "The build did not succeed.")
    await run.step("build", "done")
    outcome = plan.get("outcome") or {}
    if "released" not in outcome:
        message = outcome.get("message") or "The new server was not released."
        await run.step("server", "failed", message)
        raise _Failed(outcome.get("error") or "release_failed", message)
    version = int(outcome["released"])
    await run.save(server_version=version)
    await run.step("server", "done", f"v{version}")
    return version


async def _settings_in_use(run: _Run, workspace_id: str, wanted: dict[str, Any]) -> dict[str, Any] | None:
    """The release settings of the version in use, limited to those the commit's settings file names."""
    from packages.core.models.workspace_runtime import WorkspaceServer, WorkspaceServerRelease
    from packages.core.services.workspace_server_runner import ServerError, parse_settings

    async with run.session_factory() as db:
        live = await db.scalar(select(WorkspaceServerRelease.settings).join(
            WorkspaceServer, (WorkspaceServer.workspace_id == WorkspaceServerRelease.workspace_id)
            & (WorkspaceServer.version == WorkspaceServerRelease.version),
        ).where(WorkspaceServerRelease.workspace_id == workspace_id))
    if live is None:
        return None
    try:
        checked = parse_settings({**live, **wanted})
    except ServerError:
        return None
    # Unchanged when what the file asks for is what already runs.
    return wanted if checked == parse_settings(live) else None


async def _deploy_commit(run: _Run, deploy: dict[str, Any]) -> None:
    from packages.core.services import workspace_server_runner as server

    repo, sha, folder, user_id = deploy["repo"], deploy["sha"], deploy["path"], deploy["user_id"]
    await run.step("read", "running")
    commit = deploy.get("commit") or {}
    token = ""
    try:
        try:
            async with snapshot(repo, sha, folder) as files:
                found = await asyncio.to_thread(detect, files, folder)
                blueprint = blueprint_file(files, found["blueprint"]) if found["blueprint"] else None
                settings = server_settings(files, found["server"]) if found["server"] else {}
        except RepositoryError as exc:
            if exc.code != "not_readable":
                raise
            # Private: read with the GitHub connection of the person this deploys as.
            async with run.session_factory() as db:
                token = await connection(db, entity_id=deploy["entity_id"], user_id=user_id, linked=True)()
            async with snapshot(repo, sha, folder, token) as files:
                found = await asyncio.to_thread(detect, files, folder)
                blueprint = blueprint_file(files, found["blueprint"]) if found["blueprint"] else None
                settings = server_settings(files, found["server"]) if found["server"] else {}
        found["private"] = bool(token)
        commit = commit or await github_public.commit_details(repo, sha, token)
    except RepositoryError as exc:
        if exc.code == "not_readable" and token:
            exc = RepositoryError("github_not_connected", (
                f"The GitHub account connected by the person who linked this repository cannot read {repo}. "
                "Reconnect GitHub with an account that has access, then deploy again."))
        await run.save(commit=commit or None)
        await run.step("read", "failed", exc.message)
        raise _Failed(exc.code, exc.message) from None
    steps = [*(["build", "server"] if found["server"] else []), *(["publish", "update"] if blueprint else [])]
    await run.save(commit=commit or None, found=found)
    if not steps:
        message = ("This commit has no Workspace configuration (manor.json, blueprint.json or a .manor package) "
                   "and no code that builds a server.")
        if found["code_without_server"]:
            message = ("This commit has code but no Dockerfile, and no Workspace configuration. Add a Dockerfile "
                       "to build it as the Workspace's server.")
        await run.step("read", "failed", message)
        raise _Failed("nothing_to_deploy", message)
    await run.step("read", "done", add=steps)
    if found["server"]:
        async with run.session_factory() as db:
            kept = await _unchanged_server(db, deploy["workspace_id"], found["server"]["fingerprint"])
        if kept is not None and settings == (await _settings_in_use(run, deploy["workspace_id"], settings)):
            await run.save(server_version=kept)
            await run.step("build", "skipped", "The server's code has not changed")
            await run.step("server", "skipped", f"v{kept} stays")
        else:
            await _build_server(run, entity_id=deploy["entity_id"], workspace_id=deploy["workspace_id"],
                                user_id=user_id, repo=repo, sha=sha, folder=folder, settings=settings)
    if blueprint is not None:
        if found["server"]:
            async with run.session_factory() as db:
                recipe = await server.current_recipe(db, deploy["workspace_id"])
            if recipe is not None:
                blueprint = with_server(blueprint, recipe)
        notes = (commit.get("message") or "").strip().splitlines()[0][:300] if commit.get("message") else ""
        await _publish_and_update(run, workspace_id=deploy["workspace_id"], user_id=user_id, data=blueprint,
                                  notes=f"{notes} ({sha[:7]})" if notes else sha[:7])


async def _restore(run: _Run, deploy: dict[str, Any]) -> None:
    from packages.core.services import workspace_server_runner as server

    if deploy["server_version"] is not None:
        await run.step("switch", "running")
        try:
            await server.switch_to(run.session_factory, entity_id=deploy["entity_id"],
                                   workspace_id=deploy["workspace_id"], version=deploy["server_version"])
        except server.ServerError as exc:
            await run.step("switch", "failed", exc.message)
            raise _Failed(exc.code, exc.message) from None
        await run.step("switch", "done", f"v{deploy['server_version']}")
    if deploy["blueprint_version"]:
        await _update_to(run, workspace_id=deploy["workspace_id"], user_id=deploy["user_id"],
                         version=deploy["blueprint_version"])


async def run_deploy(deploy_id: str, *, session_factory=None) -> str:
    """Do one deploy, step by step; the Workspace keeps what it had if any step fails. Returns the final status."""
    if session_factory is None:
        from packages.core.database import async_session as session_factory
    async with session_factory() as db:
        row = await db.get(WorkspaceRepositoryDeploy, deploy_id)
        if row is None or row.status not in ACTIVE:
            return row.status if row else "missing"
        link_row = await repository(db, row.workspace_id)
        user_id = row.requested_by or (link_row.linked_by if link_row else None)
        deploy = {"repo": row.repo, "sha": row.sha, "path": row.path, "entity_id": row.entity_id,
                  "workspace_id": row.workspace_id, "user_id": user_id, "trigger": row.trigger,
                  "server_version": row.server_version, "blueprint_version": row.blueprint_version,
                  "commit": row.commit or {}}
        row.status, row.started_at, row.requested_by = "running", _now(), user_id
        await db.commit()
    run = _Run(session_factory, deploy_id)
    try:
        if not user_id:
            raise _Failed("person_gone", "Nobody to deploy as. Link the repository again.")
        if deploy["trigger"] == "rollback":
            await _restore(run, deploy)
        else:
            await _deploy_commit(run, deploy)
    except _Failed as exc:
        await run.save(status="failed", error=exc.message[:4000], error_code=exc.code[:60], finished_at=_now())
        status = "failed"
    except Exception as exc:  # noqa: BLE001 - the deploy says it stopped; nothing else in the Workspace changes
        logger.warning("[repository] deploy %s failed", deploy_id, exc_info=True)
        await run.save(status="failed", error=f"The deploy stopped unexpectedly: {type(exc).__name__}.",
                       error_code="deploy_crashed", finished_at=_now())
        status = "failed"
    else:
        await run.save(status="deployed", error=None, error_code=None, finished_at=_now())
        status = "deployed"
    try:
        await _follow_up(session_factory, deploy["workspace_id"], deploy["sha"])
    except Exception:  # noqa: BLE001 - the next push still deploys it
        logger.warning("[repository] follow-up after deploy %s failed", deploy_id, exc_info=True)
    return status


# ── GitHub's push signal ───────────────────────────────────────────────


def hook_secret(row: WorkspaceRepository) -> str:
    """The secret GitHub signs this link's push signals with. Derived, never stored; unlinking ends it."""
    import hashlib
    import hmac

    key = get_settings().JWT_SECRET_KEY.encode()
    return hmac.new(key, f"workspace-repository-hook:{row.id}:{row.workspace_id}".encode(), hashlib.sha256).hexdigest()[:40]


def hook_url(workspace_id: str) -> str:
    return f"{get_settings().APP_URL.rstrip('/')}/api/v1/workspaces/{workspace_id}/repository/hook"


def _signed(row: WorkspaceRepository, body: bytes, signature: str) -> bool:
    import hashlib
    import hmac

    expected = "sha256=" + hmac.new(hook_secret(row).encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (signature or "").strip())


async def receive_signal(db: AsyncSession, *, workspace_id: str, event: str, signature: str,
                         body: bytes) -> tuple[dict[str, Any], str | None]:
    """A webhook delivery from GitHub: ``({"accepted": bool, "reason"}, deploy_id to enqueue after commit)``.

    Only a delivery signed with the link's secret counts. A push to the linked
    branch (its default branch when none is named) records the commit and
    deploys it; during a running deploy it waits, and the newest such commit
    is deployed when that one ends. Anything else is answered and ignored.
    """
    row = await repository(db, workspace_id)
    if row is None or not _signed(row, body, signature):
        raise RepositoryError("bad_signature", "This signal is not signed with the repository link's secret.")
    row.last_signal_at = _now()
    if event == "ping":
        return {"accepted": True, "reason": "connected"}, None
    if event != "push":
        return {"accepted": False, "reason": f"{event} is not a push"}, None
    try:
        push = json.loads(body)
    except ValueError:
        return {"accepted": False, "reason": "unreadable payload"}, None
    repo = str(((push.get("repository") or {}).get("full_name")) or "")
    branch = row.branch or str((push.get("repository") or {}).get("default_branch") or "")
    sha = str(push.get("after") or "")
    if repo.lower() != row.repo.lower():
        return {"accepted": False, "reason": f"{repo} is not the linked repository"}, None
    if push.get("ref") != f"refs/heads/{branch}":
        return {"accepted": False, "reason": f"{push.get('ref')} is not the linked branch"}, None
    if push.get("deleted") or not github_public.is_sha(sha) or set(sha) == {"0"}:
        return {"accepted": False, "reason": "no commit to deploy"}, None
    if not row.auto:
        return {"accepted": False, "reason": "deploying new commits is turned off"}, None
    row.last_seen_sha = sha
    if await _active(db, workspace_id) is not None:
        return {"accepted": True, "reason": "deploys once the running deploy ends"}, None
    deploy = _new_deploy(row, sha=sha, trigger="push", user_id=None)
    deploy.commit = _pushed_commit(push)
    db.add(deploy)
    await db.flush()
    return {"accepted": True, "reason": "deploying", "deploy_id": deploy.id}, deploy.id


def _pushed_commit(push: dict[str, Any]) -> dict[str, Any] | None:
    head = push.get("head_commit") or {}
    if not head:
        return None
    return {"message": str(head.get("message") or "")[:2000],
            "author": str((head.get("author") or {}).get("name") or "")[:200], "committed_at": head.get("timestamp")}


async def _follow_up(session_factory, workspace_id: str, deployed_sha: str) -> str | None:
    """After a deploy ends: the newest pushed commit that arrived meanwhile, queued; its id."""
    async with session_factory() as db:
        row = await repository(db, workspace_id)
        if row is None or not row.auto or not row.last_seen_sha or row.last_seen_sha == deployed_sha:
            return None
        if await _active(db, workspace_id) is not None:
            return None
        known = await db.scalar(select(WorkspaceRepositoryDeploy.id).where(
            WorkspaceRepositoryDeploy.workspace_id == workspace_id, WorkspaceRepositoryDeploy.sha == row.last_seen_sha))
        if known:
            return None
        deploy = _new_deploy(row, sha=row.last_seen_sha, trigger="push", user_id=None)
        db.add(deploy)
        await db.commit()
        deploy_id = deploy.id
    await announce(row.entity_id, workspace_id, deploy_id, "queued")
    enqueue(deploy_id)
    return deploy_id


async def announce(entity_id: str, workspace_id: str, deploy_id: str, status: str) -> None:
    """Tell open pages of this Workspace that a deploy moved; they read it again. Best effort."""
    from packages.core.services.realtime import _broadcast_workspace

    await _broadcast_workspace(entity_id, workspace_id, "workspace_repository_deploy",
                               {"workspace_id": workspace_id, "deploy_id": deploy_id, "status": status})


# ── what the page shows ────────────────────────────────────────────────


def deploy_view(row: WorkspaceRepositoryDeploy) -> dict[str, Any]:
    return {
        "deploy_id": row.id, "repo": row.repo, "branch": row.branch, "path": row.path, "sha": row.sha,
        "trigger": row.trigger, "status": row.status, "commit": row.commit or {}, "found": row.found,
        "steps": row.steps or [], "error": row.error, "error_code": row.error_code, "build_id": row.build_id,
        "server_version": row.server_version, "blueprint_version": row.blueprint_version,
        "requested_by": row.requested_by, "created_at": row.created_at, "started_at": row.started_at,
        "finished_at": row.finished_at,
    }


async def state(db: AsyncSession, workspace_id: str, *, limit: int = 20, with_secret: bool = False) -> dict[str, Any]:
    """The linked repository (or None) with where GitHub sends its push signal (and, for its managers, the
    secret), its recent deploys newest first, and which one is in use."""
    row = await repository(db, workspace_id)
    deploys = (await db.execute(select(WorkspaceRepositoryDeploy).where(
        WorkspaceRepositoryDeploy.workspace_id == workspace_id,
    ).order_by(WorkspaceRepositoryDeploy.created_at.desc()).limit(limit))).scalars().all()
    in_use: Optional[str] = next((deploy.id for deploy in deploys if deploy.status == "deployed"), None)
    linked = None
    if row is not None:
        linked = {
            "repo": row.repo, "branch": row.branch, "path": row.path, "auto": row.auto,
            "url": f"https://github.com/{row.repo}" + (f"/tree/{row.branch or 'HEAD'}/{row.path}" if row.path
                                                       else f"/tree/{row.branch}" if row.branch else ""),
            "linked_by": row.linked_by, "last_seen_sha": row.last_seen_sha, "last_signal_at": row.last_signal_at,
            # ``managed``: Manor added the webhook on GitHub. Otherwise ``problem`` says why not, and a person
            # adds it once in the repository's GitHub settings (Webhooks) with this address and secret.
            "hook": {"url": hook_url(workspace_id), "content_type": "application/json", "events": ["push"],
                     "managed": bool(row.hook_id), "problem": None if row.hook_id else row.hook_problem,
                     **({"secret": hook_secret(row)} if with_secret else {})},
        }
    return {"repository": linked, "deploys": [deploy_view(deploy) for deploy in deploys], "in_use": in_use}
