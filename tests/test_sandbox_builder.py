"""Image builds on a build machine (sandbox-service/sandbox/builder.py), with a scripted Docker CLI."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest

SANDBOX_SERVICE_ROOT = Path(__file__).resolve().parents[1] / "sandbox-service"
sys.path.insert(0, str(SANDBOX_SERVICE_ROOT))

from sandbox.builder import Builder, BuildError, BuildSettings, detected_dockerfile, unpack_source  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def short_root():
    path = tempfile.mkdtemp(prefix="msb", dir="/tmp")  # socket paths stay short
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _tar(files: dict[str, str], *, prefix: str = "acme-app-1a2b3c/", links: dict[str, str] | None = None) -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, text in files.items():
            body = text.encode()
            info = tarfile.TarInfo(prefix + name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(prefix + name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return data.getvalue()


async def _chunks(data: bytes, size: int = 1000):
    for start in range(0, len(data), size):
        yield data[start:start + size]


NODE_APP = {"package.json": '{"name":"a","scripts":{"start":"node server.js"}}', "server.js": "console.log(1)"}


def test_a_source_unpacks_safely_and_a_github_archive_builds_from_its_folder(tmp_path):
    archive = tmp_path / "s.tar.gz"
    archive.write_bytes(_tar({"Dockerfile": "FROM x", "src/app.py": "print(1)"}))
    context = unpack_source(str(archive), str(tmp_path / "out"), max_bytes=10_000)
    assert Path(context).name == "acme-app-1a2b3c" and (Path(context) / "src/app.py").is_file()
    for bad in (_tar({"../evil": "x"}, prefix=""), _tar({}, links={"etc": "/etc/passwd"}, prefix="")):
        archive.write_bytes(bad)
        with pytest.raises(BuildError) as refused:
            unpack_source(str(archive), str(tmp_path / f"o{len(bad)}"), max_bytes=10_000)
        assert refused.value.code == "bad_source"
    archive.write_bytes(_tar({"big": "x" * 5000}))
    with pytest.raises(BuildError, match="too large"):
        unpack_source(str(archive), str(tmp_path / "o-big"), max_bytes=1000)
    archive.write_bytes(b"not a tar")
    with pytest.raises(BuildError) as refused:
        unpack_source(str(archive), str(tmp_path / "o-bad"), max_bytes=1000)
    assert refused.value.code == "bad_source"


def test_a_plain_node_or_python_app_needs_no_dockerfile(tmp_path):
    node = tmp_path / "node"
    node.mkdir()
    (node / "package.json").write_text(NODE_APP["package.json"])
    generated = detected_dockerfile(str(node))
    assert "npm install --omit=dev" in generated and "NODE_USE_ENV_PROXY=1" in generated and "USER node" in generated
    py = tmp_path / "py"
    py.mkdir()
    (py / "requirements.txt").write_text("fastapi==0.115.6\n")
    assert detected_dockerfile(str(py)) is None  # a start command is needed: a Procfile web line
    (py / "Procfile").write_text("web: uvicorn app:app --host 127.0.0.1 --port $PORT\n")
    assert 'CMD ["sh", "-c", "uvicorn app:app' in detected_dockerfile(str(py))


class ScriptedDocker:
    def __init__(self, *, build_exit: int = 0, push: bool = True):
        self.calls: list[list[str]] = []
        self.build_exit = build_exit

    async def __call__(self, args, *, timeout, log=None):
        self.calls.append(list(args))
        if args[:2] == ["docker", "cp"] and args[2].endswith(":/home/user/image.tar"):
            Path(args[3]).write_bytes(b"x" * 1234)
        if "build" in args and "buildctl" in args:
            if log is not None:
                log.write_log(b"#5 [2/3] RUN npm install\n#5 DONE\n")
            return self.build_exit, b"", b""
        if args[:3] == ["docker", "image", "inspect"]:
            return 0, b"sha256:" + b"a" * 64 + b" 249000000\n", b""
        if args[:2] == ["docker", "push"]:
            return 0, b"1.0: digest: sha256:" + b"b" * 64 + b" size: 1234\n", b""
        return 0, b"", b""

    def first(self, *words):
        return next(call for call in self.calls if all(word in call for word in words))


def _settings(root, **overrides):
    return BuildSettings(image="manor-sandbox-builder:test", allow=["registry.npmjs.org"], channel_root=root,
                         **overrides)


async def _finish(builder, build_id):
    for _ in range(200):
        build = builder.get(build_id)
        if build.status in ("succeeded", "failed"):
            return build
        await asyncio.sleep(0.01)
    raise AssertionError("the build did not finish")


@pytest.mark.asyncio
async def test_a_build_runs_in_a_fresh_container_with_no_network_and_is_pushed_from_the_host(short_root, tmp_path):
    docker = ScriptedDocker()
    builder = Builder(_settings(short_root, push=True), docker=docker, workdir=str(tmp_path / "w"))
    await builder.receive_source("build-0001", _chunks(_tar(NODE_APP)))
    started = await builder.start("build-0001", tag="registry.example/acme/app:1a2b3c")
    assert started.generated_dockerfile and started.dockerfile == "Dockerfile.manor"
    build = await _finish(builder, "build-0001")
    view = build.view()
    assert view["status"] == "succeeded", view
    assert view["image"]["digest"] == "sha256:" + "b" * 64 and view["image"]["size_bytes"] == 249000000
    assert "RUN npm install" in view["log_tail"]

    run = docker.first("docker", "run")
    assert run[run.index("--network") + 1] == "none"
    assert "seccomp=unconfined" in run and "manor-sandbox-builder:test" in run
    assert not any("REGISTRY" in arg or "DOCKER_AUTH" in arg or "config.json" in arg for arg in run)
    buildctl = docker.first("buildctl", "build")
    assert "filename=Dockerfile.manor" in buildctl
    assert "type=docker,name=registry.example/acme/app:1a2b3c,dest=/home/user/image.tar" in buildctl
    # The push is the host's own docker, after the build container's work is copied out and loaded.
    order = [call[1] for call in docker.calls if call[1] in ("run", "load", "push", "rm")]
    assert order == ["run", "load", "push", "rm"]
    assert not os.listdir(short_root)  # its channel directory is gone
    assert not os.path.exists(tmp_path / "w" / "build-0001")  # and its source and archive


@pytest.mark.asyncio
async def test_a_failed_build_says_so_and_still_cleans_up(short_root, tmp_path):
    docker = ScriptedDocker(build_exit=1)
    builder = Builder(_settings(short_root), docker=docker, workdir=str(tmp_path / "w"))
    await builder.receive_source("build-0002", _chunks(_tar({"Dockerfile": "FROM x\nRUN false\n"})))
    await builder.start("build-0002", tag="acme/app:2")
    build = await _finish(builder, "build-0002")
    assert (build.status, build.error_code) == ("failed", "build_failed")
    assert docker.calls[-1][:3] == ["docker", "rm", "-f"]
    assert not any(call[1] in ("load", "push") for call in docker.calls)


@pytest.mark.asyncio
async def test_requests_the_builder_refuses(short_root, tmp_path):
    builder = Builder(_settings(short_root, source_max_bytes=2000), docker=ScriptedDocker(), workdir=str(tmp_path / "w"))
    with pytest.raises(BuildError) as refused:
        await builder.receive_source("short", _chunks(b"x"))
    assert refused.value.code == "bad_build_id"
    with pytest.raises(BuildError) as refused:
        await builder.receive_source("build-0003", _chunks(os.urandom(5000)))
    assert (refused.value.code, refused.value.status_code) == ("source_too_large", 413)
    await builder.receive_source("build-0004", _chunks(_tar({"README.md": "hello"})))
    with pytest.raises(BuildError) as refused:
        await builder.start("build-0004", tag="acme/app:1")
    assert refused.value.code == "no_dockerfile"
    with pytest.raises(BuildError) as refused:
        await builder.start("build-0004", tag="Not A Tag")
    assert refused.value.code == "bad_tag"
    with pytest.raises(BuildError) as refused:
        await builder.start("build-0004", tag="acme/app:1", dockerfile="../../etc/Dockerfile")
    assert refused.value.code == "bad_dockerfile"
    with pytest.raises(BuildError) as refused:
        builder.get("build-9999")
    assert refused.value.status_code == 404


def test_a_machine_that_is_not_a_builder_has_no_builds(monkeypatch):
    from fastapi.testclient import TestClient

    from sandbox_config import config

    monkeypatch.setattr(config, "API_TOKEN", "t")
    monkeypatch.setattr(config, "BUILDER_ENABLED", False)
    import main

    with TestClient(main.app, headers={"X-Manor-Sandbox-Token": "t"}) as client:
        answer = client.get("/api/v1/builds/build-0001")
        assert (answer.status_code, answer.json()["code"]) == (404, "builder_disabled")
        assert client.get("/health").json()["builder"] is False
