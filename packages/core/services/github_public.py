"""Reading a GitHub repository: a public one without an account, a private one with a person's token.

A public repository needs no GitHub connection. Branches and commits come from
git's own protocol (``/{repo}.git/info/refs``, what ``git ls-remote`` reads),
and a commit's files from GitHub's archive host. Neither counts against the
GitHub API's hourly limit for callers without an account, which every company
on one Manor would share. A private repository answers as if it did not exist;
callers then read it again with ``token``, a GitHub connection of the person
the read is for (branches through the same git protocol, the files through
the API's archive). The token is only ever sent to GitHub.

The same token adds and removes the repository's push webhook
(``ensure_push_hook``, ``delete_hook``), so a link needs no GitHub settings.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import unquote, urlsplit

from packages.core.config import get_settings

_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_USER_AGENT = "manor-repository"
CHUNK_BYTES = 256 * 1024


class GitHubReadError(Exception):
    """A repository Manor could not read; ``code`` says why."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Refs:
    """A repository's branches and tags at one moment, and which branch it opens on."""

    default_branch: str
    branches: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)


def is_sha(value: str) -> bool:
    return bool(_SHA.match(value or ""))


def parse_link(raw: str) -> tuple[str, str]:
    """``(owner/name, rest)`` from what someone pasted: a GitHub address, a clone URL or ``owner/name``.

    ``rest`` is what followed ``/tree/`` (a branch, tag or commit, then maybe a
    folder), unresolved: a branch name may itself hold slashes, so only the
    repository's refs can tell where it ends.
    """
    text = (raw or "").strip()
    if not text:
        raise GitHubReadError("bad_link", "Paste the repository's GitHub address.")
    if text.startswith("git@github.com:"):
        text = "https://github.com/" + text.removeprefix("git@github.com:")
    if "://" not in text and text.lower().startswith("github.com/"):
        text = "https://" + text
    if "://" in text:
        parts = urlsplit(text)
        if (parts.hostname or "").lower() not in ("github.com", "www.github.com"):
            raise GitHubReadError("bad_link", "Only GitHub addresses are supported: https://github.com/owner/name.")
        segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    else:
        segments = [segment for segment in text.split("/") if segment]
    if len(segments) < 2:
        raise GitHubReadError("bad_link", "The address must name a repository: https://github.com/owner/name.")
    repo = f"{segments[0]}/{segments[1].removesuffix('.git')}"
    if not _REPO.match(repo):
        raise GitHubReadError("bad_link", "That is not a GitHub repository address.")
    rest = ""
    if len(segments) > 3 and segments[2] in ("tree", "blob"):
        rest = "/".join(segments[3:])
    elif len(segments) > 2 and segments[2] not in ("tree", "blob"):
        raise GitHubReadError("bad_link", "Use the repository's address, or the address of one of its folders.")
    if ".." in rest.split("/"):
        raise GitHubReadError("bad_link", "The folder must stay inside the repository.")
    return repo, rest


def _pkt_lines(body: bytes) -> list[bytes]:
    lines, index = [], 0
    while index + 4 <= len(body):
        try:
            size = int(body[index:index + 4], 16)
        except ValueError:
            break
        if size == 0:
            index += 4
            continue
        lines.append(body[index + 4:index + size].rstrip(b"\n"))
        index += size
    return lines


def parse_refs(body: bytes) -> Refs:
    """The refs in git's smart-HTTP advertisement (``info/refs?service=git-upload-pack``)."""
    default, branches, tags = "", {}, {}
    for line in _pkt_lines(body):
        if line.startswith(b"#"):
            continue
        ref_part, _, capabilities = line.partition(b"\0")
        sha, _, name = ref_part.decode("utf-8", "replace").partition(" ")
        for capability in capabilities.decode("utf-8", "replace").split():
            if capability.startswith("symref=HEAD:refs/heads/"):
                default = capability.removeprefix("symref=HEAD:refs/heads/")
        if name.startswith("refs/heads/"):
            branches[name.removeprefix("refs/heads/")] = sha
        elif name.startswith("refs/tags/"):
            tag = name.removeprefix("refs/tags/")
            if tag.endswith("^{}"):  # an annotated tag: the commit it points at
                tags[tag[:-3]] = sha
            else:
                tags.setdefault(tag, sha)
    if not default and branches:
        default = "main" if "main" in branches else "master" if "master" in branches else sorted(branches)[0]
    return Refs(default_branch=default, branches=branches, tags=tags)


def _http(base_url: str, timeout: float = 30):
    import httpx

    return httpx.AsyncClient(base_url=base_url, timeout=timeout, follow_redirects=True,
                             headers={"User-Agent": _USER_AGENT})


def _basic(token: str) -> dict[str, str]:
    import base64

    return {"Authorization": "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()} if token else {}


async def refs(repo: str, token: str = "") -> Refs:
    """The repository's branches and tags; ``not_readable`` when it is private or missing (for ``token``'s
    account, when given)."""
    import httpx

    try:
        async with _http(get_settings().GITHUB_GIT_URL) as http:
            answer = await http.get(f"/{repo}.git/info/refs", params={"service": "git-upload-pack"},
                                    headers=_basic(token))
    except httpx.HTTPError as exc:
        raise GitHubReadError("github_unreachable", f"GitHub could not be reached: {type(exc).__name__}.") from None
    if answer.status_code in (401, 403, 404):
        raise GitHubReadError("not_readable", f"The connected GitHub account cannot read {repo}." if token else
                              f"{repo} cannot be read without a GitHub account: it is private or does not exist.")
    if answer.status_code != 200:
        raise GitHubReadError("github_unreachable", f"GitHub answered {answer.status_code} for {repo}.")
    found = parse_refs(answer.content)
    if not found.branches:
        raise GitHubReadError("empty_repository", f"{repo} has no branches yet. Push a commit first.")
    return found


def split_ref(found: Refs, rest: str) -> tuple[str, str]:
    """``(ref, folder)`` from what followed ``/tree/``: the longest branch or tag it starts with, or a commit."""
    rest = rest.strip("/")
    if not rest:
        return "", ""
    head, _, tail = rest.partition("/")
    if is_sha(head):
        return head, tail
    for name in sorted({*found.branches, *found.tags}, key=len, reverse=True):
        if rest == name or rest.startswith(name + "/"):
            return name, rest[len(name):].strip("/")
    raise GitHubReadError("bad_link", f"The repository has no branch or tag named {head!r}.")


def commit_for(found: Refs, ref: str) -> str:
    """The commit a branch, tag or commit names now."""
    ref = ref or found.default_branch
    if is_sha(ref):
        return ref
    sha = found.branches.get(ref) or found.tags.get(ref)
    if not sha:
        raise GitHubReadError("no_such_branch", f"The repository has no branch or tag named {ref!r}.")
    return sha


@contextlib.asynccontextmanager
async def archive(repo: str, sha: str, token: str = "") -> AsyncIterator[AsyncIterator[bytes]]:
    """A commit's files as .tar.gz chunks (one top folder, as GitHub packs them), read as they are sent.

    With ``token``, through the API (its redirect to the archive host carries
    its own short-lived grant; the token is not sent on).
    """
    import httpx

    settings = get_settings()
    base, path = ((settings.GITHUB_API_URL, f"/repos/{repo}/tarball/{sha}") if token
                  else (settings.GITHUB_CODELOAD_URL, f"/{repo}/tar.gz/{sha}"))
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"} if token else {}
    async with _http(base, timeout=120) as http:
        try:
            async with http.stream("GET", path, headers=headers) as response:
                if response.status_code in (401, 403, 404):
                    raise GitHubReadError("not_readable", f"GitHub did not send {repo} at {sha[:12]} without an "
                                          "account.")
                if response.status_code != 200:
                    raise GitHubReadError("github_unreachable", f"GitHub answered {response.status_code} for "
                                          f"{repo} at {sha[:12]}.")
                yield response.aiter_bytes(CHUNK_BYTES)
        except httpx.HTTPError as exc:
            raise GitHubReadError("github_unreachable",
                                  f"GitHub could not be reached: {type(exc).__name__}.") from None


async def commit_details(repo: str, sha: str, token: str = "") -> dict[str, Any]:
    """The commit's message, author and time, when GitHub says; ``{}`` otherwise (this is only for display)."""
    import httpx

    try:
        async with _http(get_settings().GITHUB_API_URL, timeout=15) as http:
            answer = await http.get(f"/repos/{repo}/commits/{sha}", headers={
                "Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})})
        if answer.status_code != 200:
            return {}
        commit = (answer.json() or {}).get("commit") or {}
    except (httpx.HTTPError, ValueError):
        return {}
    author = commit.get("author") or {}
    return {"message": str(commit.get("message") or "")[:2000], "author": str(author.get("name") or "")[:200],
            "committed_at": author.get("date")}


# ── the repository's push webhook, managed with a person's token ────────


def _api(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


async def ensure_push_hook(repo: str, token: str, *, url: str, secret: str) -> str:
    """Have GitHub send every push on ``repo`` to ``url``, signed with ``secret``; returns the webhook's id.

    A webhook already sending to ``url`` is kept and given this secret. ``not_admin`` when the token's
    account may not manage the repository's webhooks; ``repository_archived`` when the repository is
    archived (read-only: no webhook can be added and nothing can be pushed).
    """
    import httpx

    config = {"url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"}
    try:
        async with _http(get_settings().GITHUB_API_URL) as http:
            answer = await http.post(f"/repos/{repo}/hooks", headers=_api(token), json={
                "name": "web", "active": True, "events": ["push"], "config": config})
            if answer.status_code == 201:
                return str(answer.json()["id"])
            if answer.status_code == 422:  # one already sends there
                listed = await http.get(f"/repos/{repo}/hooks", headers=_api(token), params={"per_page": 100})
                existing = next((hook for hook in (listed.json() if listed.status_code == 200 else [])
                                 if (hook.get("config") or {}).get("url") == url), None)
                if existing is not None:
                    kept = await http.patch(f"/repos/{repo}/hooks/{existing['id']}", headers=_api(token), json={
                        "active": True, "events": ["push"], "config": config})
                    if kept.status_code == 200:
                        return str(existing["id"])
                    answer = kept
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise GitHubReadError("github_unreachable", f"GitHub could not be reached: {type(exc).__name__}.") from None
    said = _said(answer)
    if answer.status_code == 401:
        raise GitHubReadError("github_not_connected", f"GitHub no longer accepts the connection ({said}).")
    if answer.status_code == 403 and "archived" in said.lower():
        # GitHub answers 403 for an archived repository too; it is read-only, whoever asks.
        raise GitHubReadError("repository_archived", f"{repo} is archived on GitHub, so it takes no webhook ({said}).")
    if answer.status_code in (403, 404):
        raise GitHubReadError("not_admin", f"The connected GitHub account may not manage webhooks on {repo} ({said}).")
    raise GitHubReadError("github_unreachable", f"GitHub did not add a webhook to {repo} ({said}).")


def _said(answer) -> str:
    """GitHub's own words for a refusal: its status, message and field errors. Never holds a token or secret."""
    try:
        body = answer.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    parts = [str(answer.status_code), str(body.get("message") or "")[:200]]
    for error in (body.get("errors") or [])[:3]:
        parts.append(str(error.get("message") or error.get("code") or "")[:200] if isinstance(error, dict)
                     else str(error)[:200])
    for header in ("x-github-sso", "x-accepted-oauth-scopes"):
        if answer.headers.get(header):
            parts.append(f"{header}: {answer.headers[header][:120]}")
    return "; ".join(part for part in parts if part)


async def delete_hook(repo: str, token: str, hook_id: str) -> bool:
    """Remove a webhook; True when it is gone (removed now, or already)."""
    import httpx

    try:
        async with _http(get_settings().GITHUB_API_URL) as http:
            answer = await http.delete(f"/repos/{repo}/hooks/{hook_id}", headers=_api(token))
    except httpx.HTTPError:
        return False
    return answer.status_code in (204, 404)
