"""A Workspace deployed from a public GitHub repository: link by address, each new commit deployed."""

import contextlib
import io
import json
import tarfile

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from packages.core.blueprints import source_tree
from packages.core.models.workspace_runtime import WorkspaceRepositoryDeploy
from packages.core.services import github_public
from packages.core.services import workspace_repository as repository
from tests.test_client_workspace_delivery import register
from tests.test_team_package_releases import _export, _flows, _workflow

SHA1, SHA2, SHA3, SHA4 = "1" * 40, "2" * 40, "3" * 40, "4" * 40


async def _signal(client, ws, secret, sha, *, ref="refs/heads/main", repo="acme/app", event="push"):
    """A webhook delivery as GitHub sends it, signed with ``secret`` (None: unsigned)."""
    import hashlib
    import hmac

    body = json.dumps({"ref": ref, "after": sha, "deleted": False,
                       "repository": {"full_name": repo, "default_branch": "main"},
                       "head_commit": {"message": f"push {sha[:1]}", "author": {"name": "Lin"}}}).encode()
    headers = {"X-GitHub-Event": event, "Content-Type": "application/json"}
    if secret is not None:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return await client.post(f"/api/v1/workspaces/{ws}/repository/hook", content=body, headers=headers)


def _archive(files: dict[str, bytes], top: str = "acme-app-abc") -> bytes:
    """A commit's files as GitHub packs them: one top folder."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def _pkt(line: str) -> bytes:
    data = line.encode()
    return f"{len(data) + 4:04x}".encode() + data


class FakeGitHub:
    """Branches and commit archives of one public repository, as github_public reads them."""

    def __init__(self, monkeypatch):
        self.branches: dict[str, str] = {}
        self.commits: dict[str, bytes] = {}
        self.private = False
        monkeypatch.setattr(github_public, "refs", self.refs)
        monkeypatch.setattr(github_public, "archive", self.archive)
        monkeypatch.setattr(github_public, "commit_details", self.details)

    def push(self, sha: str, files: dict[str, bytes], branch: str = "main") -> None:
        self.branches[branch] = sha
        self.commits[sha] = _archive(files)

    token = "gh-token"  # the one connection that can read it while private

    def _check(self, repo, token):
        if self.private and token != self.token:
            raise github_public.GitHubReadError("not_readable", f"{repo} is private.")

    async def refs(self, repo, token=""):
        self._check(repo, token)
        return github_public.Refs(default_branch="main", branches=dict(self.branches))

    @contextlib.asynccontextmanager
    async def archive(self, repo, sha, token=""):
        self._check(repo, token)
        data = self.commits[sha]

        async def chunks():
            yield data

        yield chunks()

    async def details(self, repo, sha, token=""):
        return {"message": f"commit {sha[:1]}\n\nbody", "author": "Lin"}


def _tree(payload: dict, prefix: str = "manor/") -> dict[str, bytes]:
    return {prefix + name: data for name, data in source_tree.split(payload).items()}


def test_an_address_names_the_repository_and_maybe_a_branch_and_folder():
    # Catches: only owner/name accepted, or a branch with a slash cut in the wrong place.
    assert github_public.parse_link("https://github.com/acme/app") == ("acme/app", "")
    assert github_public.parse_link("github.com/acme/app.git") == ("acme/app", "")
    assert github_public.parse_link("git@github.com:acme/app.git") == ("acme/app", "")
    assert github_public.parse_link("acme/app") == ("acme/app", "")
    assert github_public.parse_link("https://github.com/acme/app/tree/release/v2/manor") == ("acme/app", "release/v2/manor")
    refs = github_public.Refs(default_branch="main", branches={"main": SHA1, "release/v2": SHA2})
    assert github_public.split_ref(refs, "release/v2/manor") == ("release/v2", "manor")
    assert github_public.split_ref(refs, "main") == ("main", "")
    assert github_public.commit_for(refs, "") == SHA1
    for bad in ("https://gitlab.com/acme/app", "acme", "https://github.com/acme/app/issues/3",
                "https://github.com/acme/app/tree/main/../x"):
        with pytest.raises(github_public.GitHubReadError):
            github_public.parse_link(bad)
    with pytest.raises(github_public.GitHubReadError):
        github_public.split_ref(refs, "nope/manor")


def test_git_advertisement_gives_branches_tags_and_the_default_branch():
    body = (_pkt("# service=git-upload-pack\n") + b"0000"
            + _pkt(f"{SHA1} HEAD\0multi_ack symref=HEAD:refs/heads/trunk agent=git/github\n")
            + _pkt(f"{SHA1} refs/heads/trunk\n") + _pkt(f"{SHA2} refs/heads/feature/x\n")
            + _pkt(f"{SHA3} refs/tags/v1\n") + _pkt(f"{SHA2} refs/tags/v1^{{}}\n") + b"0000")
    refs = github_public.parse_refs(body)
    assert refs.default_branch == "trunk"
    assert refs.branches == {"trunk": SHA1, "feature/x": SHA2}
    assert refs.tags == {"v1": SHA2}  # an annotated tag names the commit it points at


def _snapshot(tmp_path, files):
    path = tmp_path / "a.tar.gz"
    path.write_bytes(_archive(files))
    return repository.Snapshot(str(path))


def test_a_commit_is_read_for_its_blueprint_and_the_code_that_builds_a_server(tmp_path):
    # Catches: a Blueprint-only repository asked for a Dockerfile, or code without one deployed as nothing silently.
    payload = {"manifest": {"title": "T"}, "recipe": {}}
    files = _snapshot(tmp_path, {**_tree(payload, "manor/blueprint/"), "Dockerfile": b"FROM x",
                                 "manor/manor-server.json": b'{"port": 3000}', "src/index.js": b""})
    try:
        found = repository.detect(files)
        assert len(found["server"].pop("fingerprint")) == 64
        assert found == {"blueprint": {"kind": "source", "path": "manor/blueprint/manor.json"},
                         "server": {"how": "dockerfile", "settings_path": "manor/manor-server.json"},
                         "code_without_server": False}
        assert repository.server_settings(files, found["server"]) == {"port": 3000}
        packed = repository.blueprint_file(files, found["blueprint"])
        from packages.core.blueprints.package import unpack
        assert unpack(packed)[0] == payload
    finally:
        files.close()

    only = _snapshot(tmp_path, {"blueprint.json": json.dumps(payload).encode(), "README.md": b""})
    assert repository.detect(only) == {"blueprint": {"kind": "json", "path": "blueprint.json"}, "server": None,
                                       "code_without_server": False}
    only.close()
    node = _snapshot(tmp_path, {"web/package.json": b'{"scripts": {"start": "node ."}}', "other/x.py": b""})
    assert repository.detect(node, "web")["server"]["how"] == "node"
    with pytest.raises(repository.RepositoryError):
        repository.detect(node, "missing")
    node.close()
    scripts = _snapshot(tmp_path, {**_tree(payload), "manor/embedded/skills/s/run.py": b""})
    assert repository.detect(scripts)["code_without_server"] is False
    scripts.close()
    code = _snapshot(tmp_path, {"requirements.txt": b"flask", "app.py": b""})
    assert repository.detect(code) == {"blueprint": None, "server": None, "code_without_server": True}
    code.close()


def test_the_blueprint_deployed_with_a_server_carries_the_server_just_built():
    # Catches: the Blueprint's older pinned image putting the previous server back after the new one went live.
    from packages.core.blueprints.package import pack, unpack

    recipe = {"mode": "per_install", "image": "reg/app@sha256:new", "source": {}, "settings": {"port": 3000}, "env": []}
    old = {"manifest": {}, "recipe": {"server": {"mode": "per_install", "image": "reg/app@sha256:old"}}}
    assert json.loads(repository.with_server(json.dumps(old).encode(), recipe))["recipe"]["server"] == recipe
    assert unpack(repository.with_server(pack(old, []), recipe))[0]["recipe"]["server"] == recipe
    hosted = {"manifest": {}, "recipe": {"server": {"mode": "author_hosted", "entry": {"access": "members"}}}}
    carried = json.loads(repository.with_server(json.dumps(hosted).encode(), {**recipe, "entry": {"access": "public"}}))
    assert carried["recipe"]["server"] == {"mode": "author_hosted", "entry": {"access": "public"}}


@pytest.mark.asyncio
async def test_a_public_repository_builds_without_a_github_connection(monkeypatch, tmp_path):
    # Catches: a public repository refused with github_not_connected, or a folder built as the whole repository.
    from packages.core.services import workspace_server_builds as builds

    github = FakeGitHub(monkeypatch)
    github.push(SHA1, {"server/Dockerfile": b"FROM x", "server/app.js": b"1", "docs/a.md": b""})

    class Row:
        entity_id, requested_by = "e", None
        source = {"kind": "github", "repo": "acme/app", "path": "server"}

    prepared = await builds._prepare_source(None, Row())
    try:
        assert prepared.token == "" and prepared.source["sha"] == SHA1
        with tarfile.open(prepared.archive_path, "r:gz") as tar:
            assert sorted(tar.getnames()) == ["Dockerfile", "app.js"]
    finally:
        prepared.cleanup()
    github.private = True

    async def no_connection(*_a, **_k):
        raise builds.ServerBuildError("github_not_connected", "Connect GitHub first")

    monkeypatch.setattr(builds, "_github_token", no_connection)
    with pytest.raises(builds.ServerBuildError) as refused:
        await builds._github_commit(None, Row())
    assert refused.value.code == "github_not_connected"


@pytest.mark.asyncio
async def test_each_commit_on_the_linked_branch_deploys_the_workspace_and_an_earlier_one_comes_back(
    client, db_session, monkeypatch,
):
    # Catches: a push that never reaches the Workspace, a failed commit that changes it anyway, or no way back.
    github = FakeGitHub(monkeypatch)
    queued: list[str] = []
    monkeypatch.setattr(repository, "enqueue", queued.append)
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    headers, _user = await register(client, db_session, "repolinker")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Intake", "kind": "campaign"})).json()["id"]
    await _workflow(client, headers, ws, "Intake")
    payload = await _export(client, headers, ws)
    github.push(SHA1, _tree(payload))

    inspected = await client.post(f"/api/v1/workspaces/{ws}/repository/inspect", headers=headers,
                                  json={"url": "https://github.com/acme/app"})
    assert inspected.status_code == 200, inspected.text
    assert inspected.json()["found"]["blueprint"] == {"kind": "source", "path": "manor/manor.json"}
    assert inspected.json()["sha"] == SHA1 and inspected.json()["branch"] == ""

    linked = await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers,
                              json={"url": "https://github.com/acme/app"})
    assert linked.status_code == 200, linked.text
    assert linked.json()["repository"]["repo"] == "acme/app" and len(queued) == 1
    assert await repository.run_deploy(queued[0], session_factory=sessions) == "deployed"
    state = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()
    first = state["deploys"][0]
    assert [s["key"] for s in first["steps"]] == ["read", "publish", "update"]
    assert first["blueprint_version"] == "1.0.0" and state["in_use"] == first["deploy_id"]
    assert first["commit"]["author"] == "Lin"

    # Only a signal signed with this link's secret counts; GitHub's ping marks the webhook as connected.
    hook = state["repository"]["hook"]
    assert hook["url"].endswith(f"/api/v1/workspaces/{ws}/repository/hook") and len(hook["secret"]) == 40
    assert state["repository"]["last_signal_at"] is None
    assert (await _signal(client, ws, None, SHA2)).status_code == 401
    assert (await _signal(client, ws, "wrong", SHA2)).status_code == 401
    assert (await _signal(client, ws, hook["secret"], SHA2, event="ping")).json()["reason"] == "connected"

    # A push of a new commit changes the Flow; GitHub's signal deploys it. Another branch is ignored.
    for flow in payload["recipe"]["workflows"]:
        flow["steps"][-1]["name"] = "Done v2"
    github.push(SHA2, _tree(payload))
    ignored = await _signal(client, ws, hook["secret"], SHA2, ref="refs/heads/feature")
    assert ignored.json()["accepted"] is False and len(queued) == 1
    pushed = await _signal(client, ws, hook["secret"], SHA2)
    assert pushed.status_code == 200 and pushed.json()["reason"] == "deploying" and len(queued) == 2
    # A push during that deploy waits; the newest is deployed once it ends.
    github.push(SHA4, _tree(payload))
    waiting = await _signal(client, ws, hook["secret"], SHA4)
    assert waiting.json()["reason"] == "deploys once the running deploy ends" and len(queued) == 2
    assert await repository.run_deploy(queued[1], session_factory=sessions) == "deployed"
    assert (await _flows(db_session, ws))["Intake"].steps[-1]["name"] == "Done v2"
    assert len(queued) == 3
    assert await repository.run_deploy(queued[2], session_factory=sessions) == "deployed"
    assert len(queued) == 3  # nothing newer

    # A commit with nothing to deploy fails and leaves the Workspace as it was.
    github.push(SHA3, {"README.md": b"hi", "app.py": b""})
    await _signal(client, ws, hook["secret"], SHA3)
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "failed"
    state = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()
    failed, second = state["deploys"][0], state["deploys"][1]
    assert failed["error_code"] == "nothing_to_deploy" and "Dockerfile" in failed["error"]
    assert state["in_use"] == second["deploy_id"]

    # Back to the first deploy: no build, the Workspace takes its release again.
    back = await client.post(f"/api/v1/workspaces/{ws}/repository/deploys/{first['deploy_id']}/rollback",
                             headers=headers)
    assert back.status_code == 202, back.text
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "deployed"
    db_session.expire_all()
    assert (await _flows(db_session, ws))["Intake"].steps[-1]["name"] == "Done"

    # One deploy at a time; unlinking keeps what was deployed and the history.
    busy = await db_session.get(WorkspaceRepositoryDeploy, queued[-1])
    busy.status = "running"
    await db_session.commit()
    assert (await client.post(f"/api/v1/workspaces/{ws}/repository/deploys", headers=headers, json={})).status_code == 409
    busy.status = "deployed"
    await db_session.commit()
    gone = await client.delete(f"/api/v1/workspaces/{ws}/repository", headers=headers)
    assert gone.status_code == 200 and gone.json()["repository"] is None and len(gone.json()["deploys"]) == 5
    assert (await _signal(client, ws, hook["secret"], SHA4)).status_code == 401  # unlinked: no signal counts


@pytest.mark.asyncio
async def test_a_commit_with_a_server_builds_it_before_its_blueprint_and_a_private_repository_is_named(
    client, db_session, monkeypatch,
):
    # Catches: the Blueprint deployed before (or without) the server its commit holds; a private link with no reason.
    github = FakeGitHub(monkeypatch)
    queued: list[str] = []
    monkeypatch.setattr(repository, "enqueue", queued.append)
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    headers, _user = await register(client, db_session, "repobuilder")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Shop", "kind": "campaign"})).json()["id"]
    await _workflow(client, headers, ws, "Intake")
    payload = await _export(client, headers, ws)
    github.push(SHA1, {**_tree(payload), "Dockerfile": b"FROM x", "manor-server.json": b'{"port": 3000}'})
    order: list[tuple] = []

    async def build(run, **kwargs):
        order.append(("build", kwargs["sha"], kwargs["settings"]))
        await run.save(server_version=4)
        return 4

    monkeypatch.setattr(repository, "_build_server", build)
    from packages.core.services import workspace_server_runner

    async def no_recipe(_db, _ws):
        order.append(("recipe",))
        return None

    monkeypatch.setattr(workspace_server_runner, "current_recipe", no_recipe)
    linked = await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers, json={"url": "acme/app"})
    assert linked.status_code == 200, linked.text
    assert await repository.run_deploy(queued[0], session_factory=sessions) == "deployed"
    assert order == [("build", SHA1, {"port": 3000}), ("recipe",)]
    deploy = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()["deploys"][0]
    assert [s["key"] for s in deploy["steps"]] == ["read", "build", "server", "publish", "update"]
    assert deploy["found"]["server"]["how"] == "dockerfile"
    assert deploy["found"]["server"]["settings_path"] == "manor-server.json"

    # Version 4 now runs (the stub stood in for its build); a commit that only edits the Blueprint keeps it.
    from packages.core.models.workspace_runtime import WorkspaceServer, WorkspaceServerRelease
    entity = (await client.get(f"/api/v1/workspaces/{ws}", headers=headers)).json()["entity_id"]
    db_session.add(WorkspaceServer(entity_id=entity, workspace_id=ws, version=4))
    db_session.add(WorkspaceServerRelease(entity_id=entity, workspace_id=ws, version=4, build_id="b", image="i",
                                          settings={"port": 3000}))
    await db_session.commit()
    for flow in payload["recipe"]["workflows"]:
        flow["steps"][-1]["name"] = "Done v2"
    github.push(SHA2, {**_tree(payload), "Dockerfile": b"FROM x", "manor-server.json": b'{"port": 3000}'})
    secret = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()["repository"]["hook"]["secret"]
    await _signal(client, ws, secret, SHA2)
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "deployed"
    kept = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()["deploys"][0]
    assert [(s["key"], s["status"]) for s in kept["steps"]][1:3] == [("build", "skipped"), ("server", "skipped")]
    assert kept["server_version"] == 4 and len([o for o in order if o[0] == "build"]) == 1
    # Changed code builds again.
    github.push(SHA3, {**_tree(payload), "Dockerfile": b"FROM y", "manor-server.json": b'{"port": 3000}'})
    await _signal(client, ws, secret, SHA3)
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "deployed"
    assert [o for o in order if o[0] == "build"][-1][1] == SHA3

    github.private = True
    refused = await client.post(f"/api/v1/workspaces/{ws}/repository/inspect", headers=headers,
                                json={"url": "acme/secret"})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "github_not_connected"
    assert "Connect a GitHub account" in refused.json()["detail"]["message"]


@pytest.mark.asyncio
async def test_a_folder_of_a_larger_repository_is_read_within_the_limit(monkeypatch):
    # Catches: a Workspace in one folder of a big monorepo refused because the whole repository is over the limit.
    import os

    from packages.core.config import get_settings

    github = FakeGitHub(monkeypatch)
    github.push(SHA1, {"big/blob.bin": os.urandom(3 * 1024 * 1024), "app/Dockerfile": b"FROM x"})
    monkeypatch.setattr(get_settings(), "WORKSPACE_SERVER_SOURCE_MAX_MB", 1)
    with pytest.raises(repository.RepositoryError) as whole:
        async with repository.snapshot("acme/app", SHA1):
            pass
    assert whole.value.code == "source_too_large"
    async with repository.snapshot("acme/app", SHA1, "app") as files:
        assert list(files.files) == ["app/Dockerfile"]
        assert repository.detect(files, "app")["server"]["how"] == "dockerfile"
    with pytest.raises(repository.RepositoryError) as folder:
        async with repository.snapshot("acme/app", SHA1, "big"):
            pass
    assert folder.value.code == "source_too_large" and "big" in folder.value.message


@pytest.mark.asyncio
async def test_a_private_repository_deploys_with_the_linking_persons_github_connection(client, db_session, monkeypatch):
    # Catches: a private repository refused although its linker connected GitHub; the token kept on the link or
    # shown; a revoked connection failing silently or changing the Workspace.
    from packages.core.services import workspace_server_builds as builds

    github = FakeGitHub(monkeypatch)
    github.private = True
    queued: list[str] = []
    monkeypatch.setattr(repository, "enqueue", queued.append)
    asked: list[str | None] = []
    connected = {"on": True}

    async def connection_token(_db, *, entity_id, user_id):
        asked.append(user_id)
        if not connected["on"]:
            raise builds.ServerBuildError("github_not_connected", "Connect GitHub first")
        return github.token

    monkeypatch.setattr(builds, "_github_token", connection_token)
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    headers, _user = await register(client, db_session, "privatelinker")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Private", "kind": "campaign"})).json()["id"]
    await _workflow(client, headers, ws, "Intake")
    payload = await _export(client, headers, ws)
    github.push(SHA1, _tree(payload, "blueprint/"))

    inspected = await client.post(f"/api/v1/workspaces/{ws}/repository/inspect", headers=headers,
                                  json={"url": "https://github.com/acme/private-app"})
    assert inspected.status_code == 200, inspected.text
    assert inspected.json()["private"] is True and github.token not in inspected.text
    assert inspected.json()["found"]["blueprint"] == {"kind": "source", "path": "blueprint/manor.json"}
    linked = await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers,
                              json={"url": "https://github.com/acme/private-app"})
    assert linked.status_code == 200 and github.token not in linked.text
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "deployed"
    state = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()
    assert state["deploys"][0]["found"]["private"] is True and github.token not in json.dumps(state)
    assert asked and len(set(asked)) == 1 and None not in asked  # one person's connection: the linker's
    row = await repository.repository(db_session, ws)
    assert github.token not in json.dumps({c.name: str(getattr(row, c.name)) for c in row.__table__.columns})

    # The connection stops working: the next push stops at reading, says to reconnect, and changes nothing.
    connected["on"] = False
    for flow in payload["recipe"]["workflows"]:
        flow["steps"][-1]["name"] = "Done v2"
    github.push(SHA2, _tree(payload, "blueprint/"))
    secret = state["repository"]["hook"]["secret"]
    assert (await _signal(client, ws, secret, SHA2, repo="acme/private-app")).json()["reason"] == "deploying"
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "failed"
    failed = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()["deploys"][0]
    assert failed["error_code"] == "github_not_connected" and "reconnect GitHub" in failed["error"]
    assert [(s["key"], s["status"]) for s in failed["steps"]] == [("read", "failed")]
    assert (await _flows(db_session, ws))["Intake"].steps[-1]["name"] == "Done"

    # The release cannot be installed here: the deploy names why (not just "InstallError") and changes nothing.
    from packages.core.blueprints import recommended_upgrade
    from packages.core.blueprints.installer import InstallError

    async def cannot_install(*_args, **_kwargs):
        raise InstallError("embedded agent 'helper': tool 'workspace_operation' not in this deployment's catalog")

    connected["on"] = True
    monkeypatch.setattr(recommended_upgrade, "apply_recommended", cannot_install)
    assert (await client.post(f"/api/v1/workspaces/{ws}/repository/deploys", headers=headers, json={})).status_code < 300
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "failed"
    failed = (await client.get(f"/api/v1/workspaces/{ws}/repository", headers=headers)).json()["deploys"][0]
    assert failed["error_code"] == "http_409" and "workspace_operation" in failed["error"]
    assert [(s["key"], s["status"]) for s in failed["steps"]][-1] == ("update", "failed")
    assert (await _flows(db_session, ws))["Intake"].steps[-1]["name"] == "Done"


class FakeGitHubHooks:
    """The webhooks on GitHub's side, behind github_public's HTTP client. ``admin`` off: the token may not manage them."""

    def __init__(self, monkeypatch):
        import httpx

        self.hooks: dict[str, dict] = {}
        self.admin = True
        self.archived = False
        self.calls: list[str] = []

        def answer(request: httpx.Request) -> httpx.Response:
            self.calls.append(request.method)
            if request.headers.get("authorization") != "Bearer gh-token" or not self.admin:
                return httpx.Response(404, json={"message": "Not Found"}, headers={"x-accepted-oauth-scopes": "repo"})
            hook_id = request.url.path.rsplit("/", 1)[-1]
            if self.archived and request.method != "GET":
                return httpx.Response(403, json={"message": "Repository was archived so is read-only."})
            if request.method == "GET":
                return httpx.Response(200, json=[{"id": int(key), **hook} for key, hook in self.hooks.items()])
            if request.method == "DELETE":
                return httpx.Response(204 if self.hooks.pop(hook_id, None) else 404)
            wanted = json.loads(request.content)
            if request.method == "PATCH":
                self.hooks[hook_id] = wanted
                return httpx.Response(200, json={"id": int(hook_id)})
            if any(hook["config"]["url"] == wanted["config"]["url"] for hook in self.hooks.values()):
                return httpx.Response(422)
            hook_id = str(700 + len(self.calls))
            self.hooks[hook_id] = wanted
            return httpx.Response(201, json={"id": int(hook_id)})

        monkeypatch.setattr(github_public, "_http", lambda base_url, timeout=30: httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(answer)))


@pytest.mark.asyncio
async def test_linking_adds_the_push_webhook_on_github_and_unlinking_removes_it(client, db_session, monkeypatch, caplog):
    # Catches: a link that still needs GitHub settings by hand; a webhook GitHub signs with another secret; a
    # second webhook on relink; one left behind on unlink; a link refused because the webhook could not be added.
    from packages.core.config import get_settings
    from packages.core.services import workspace_server_builds as builds

    github, hooks = FakeGitHub(monkeypatch), FakeGitHubHooks(monkeypatch)
    queued: list[str] = []
    monkeypatch.setattr(repository, "enqueue", queued.append)
    connected = {"on": False}

    async def connection_token(_db, *, entity_id, user_id):
        if not connected["on"]:
            raise builds.ServerBuildError("github_not_connected", "Connect GitHub first")
        return github.token

    monkeypatch.setattr(builds, "_github_token", connection_token)
    headers, _user = await register(client, db_session, "hooklinker")
    ws = (await client.post("/api/v1/workspaces", headers=headers, json={"name": "Hooked", "kind": "campaign"})).json()["id"]
    await _workflow(client, headers, ws, "Intake")
    github.push(SHA1, _tree(await _export(client, headers, ws)))
    link = {"url": "https://github.com/acme/app"}

    # An address GitHub cannot reach (a local Manor): nothing is asked of GitHub, the link still deploys.
    connected["on"] = True
    local = (await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers, json=link)).json()
    assert (local["repository"]["hook"]["managed"], local["repository"]["hook"]["problem"]) == (False, "address_not_public")
    assert hooks.calls == [] and len(queued) == 1
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    assert await repository.run_deploy(queued[-1], session_factory=sessions) == "deployed"

    # No GitHub connection: linked all the same, and the link says why a person must add the webhook.
    monkeypatch.setattr(get_settings(), "APP_URL", "https://manor.example")
    connected["on"] = False
    alone = (await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers, json=link)).json()
    assert alone["repository"]["hook"]["problem"] == "github_not_connected" and alone["repository"]["hook"]["secret"]
    await repository.run_deploy(queued[-1], session_factory=sessions)

    # GitHub connected since: turning deploys on adds it, with the link's address and secret, for pushes only.
    connected["on"] = True
    on = (await client.patch(f"/api/v1/workspaces/{ws}/repository", headers=headers, json={"auto": True})).json()
    hook = on["repository"]["hook"]
    assert hook["managed"] is True and hook["problem"] is None
    (added,) = hooks.hooks.values()
    assert added["events"] == ["push"] and added["config"]["content_type"] == "json"
    assert added["config"]["url"] == hook["url"] == f"https://manor.example/api/v1/workspaces/{ws}/repository/hook"
    github.push(SHA2, _tree(await _export(client, headers, ws)))
    assert (await _signal(client, ws, added["config"]["secret"], SHA2)).json()["reason"] == "deploying"
    await repository.run_deploy(queued[-1], session_factory=sessions)

    # Linking again keeps the one webhook; an account that may not manage webhooks is named as the reason.
    again = (await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers, json=link)).json()
    assert again["repository"]["hook"]["managed"] is True and len(hooks.hooks) == 1
    await repository.run_deploy(queued[-1], session_factory=sessions)
    hooks.admin = False
    refused = (await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers, json=link)).json()
    assert refused["repository"]["hook"]["problem"] == "not_admin" and len(queued) == 5
    # The log keeps GitHub's own words for the refusal, and never the token or the secret.
    said = [record.getMessage() for record in caplog.records if "webhook not added" in record.getMessage()]
    assert said and "404; Not Found; x-accepted-oauth-scopes: repo" in said[-1]
    assert github.token not in said[-1] and refused["repository"]["hook"]["secret"] not in said[-1]
    await repository.run_deploy(queued[-1], session_factory=sessions)

    # An archived repository is read-only for everyone: that is the reason given, not a missing admin right.
    hooks.admin, hooks.archived = True, True
    archived = (await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers, json=link)).json()
    assert archived["repository"]["hook"]["problem"] == "repository_archived"
    await repository.run_deploy(queued[-1], session_factory=sessions)
    hooks.archived = False

    # Unlinking removes it from GitHub; when nobody's connection can, the answer names the repository.
    hooks.admin = True
    await client.patch(f"/api/v1/workspaces/{ws}/repository", headers=headers, json={"auto": True})
    connected["on"] = False
    left = await client.delete(f"/api/v1/workspaces/{ws}/repository", headers=headers)
    assert left.json()["hook_left"] == "acme/app" and len(hooks.hooks) == 1
    connected["on"] = True
    await client.put(f"/api/v1/workspaces/{ws}/repository", headers=headers, json=link)
    gone = await client.delete(f"/api/v1/workspaces/{ws}/repository", headers=headers)
    assert gone.json()["hook_left"] is None and gone.json()["repository"] is None and hooks.hooks == {}
