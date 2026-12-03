"""Builds: a source archive in, a container image out, on a build machine.

Only a runner configured as a builder (``SANDBOX_BUILDER_ENABLED``) takes
builds. Each build runs in a fresh container of ``SANDBOX_BUILDER_IMAGE``
(docker/Dockerfile.sandbox-builder: rootless BuildKit + manor-shim), created
for that build and destroyed after it, so nothing one company builds is left
for another's. The container has no network: its only way out is its egress
channel (sandbox/channels.py), which lets through the registries and package
hosts in ``SANDBOX_BUILD_ALLOW`` and nothing else; what it refused is reported
with the build.

Rootless BuildKit needs seccomp, AppArmor and the masked system paths relaxed,
which is why builds run on build machines of their own and never next to
customers' services.

The build writes a Docker image archive inside its container; the runner
copies it out, checks its size, loads it, and pushes it (``SANDBOX_BUILD_PUSH``)
from the host with the host's own registry login. Registry credentials never
enter the build container, where the repository's own build steps run.

Flow: ``receive_source`` (a .tar.gz, at most ``SANDBOX_BUILD_SOURCE_MAX_MB``,
unpacking to at most ``SANDBOX_BUILD_UNPACKED_MAX_MB``)
then ``start`` (target ``tag``, ``dockerfile``), then ``status`` until it is
``succeeded`` or ``failed``. A repository without a Dockerfile is built from a
generated one when it is plainly a Node app (``npm start``) or a Python app
with a ``Procfile`` ``web:`` line.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .channels import ChannelError, SandboxChannels

logger = logging.getLogger(__name__)

BUILD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
TAG = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,200}:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
CONTAINER_SOURCE = "/home/user/src"
CONTAINER_OUTPUT = "/home/user/image.tar"
BUILDKIT_SOCKET = "unix:///run/user/1000/buildkit/buildkitd.sock"
MAX_MEMBERS = 20_000
LOG_LIMIT = 256 * 1024
KEEP_FINISHED = 200
PROXY = "http://127.0.0.1:3128"

DockerCall = Callable[..., Awaitable[tuple[int, bytes, bytes]]]


class BuildError(Exception):
    """A build request the runner refuses; ``code`` says why, ``status_code`` how to answer."""

    def __init__(self, message: str, *, code: str, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass
class BuildSettings:
    image: str
    allow: list[str]
    channel_root: str
    channel_volume: str = ""
    push: bool = False
    source_max_bytes: int = 200 * 1024 * 1024
    unpacked_max_bytes: int = 1024 * 1024 * 1024
    image_max_bytes: int = 2 * 1024 * 1024 * 1024
    timeout_seconds: int = 900
    max_concurrent: int = 2
    memory: str = "4g"
    cpus: str = "2"


@dataclass
class Build:
    id: str
    status: str = "received"  # received | queued | building | pushing | succeeded | failed
    tag: str = ""
    dockerfile: str = "Dockerfile"
    generated_dockerfile: str = ""
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    error: str = ""
    error_code: str = ""
    image: dict[str, Any] = field(default_factory=dict)
    refused: list[dict] = field(default_factory=list)
    source_dir: str = ""
    directory: str = ""  # the build's own working directory: the source, the image archive
    source_bytes: int = 0
    _log: collections.deque = field(default_factory=collections.deque)
    _log_size: int = 0

    def write_log(self, data: bytes) -> None:
        self._log.append(data)
        self._log_size += len(data)
        while self._log_size > LOG_LIMIT and len(self._log) > 1:
            self._log_size -= len(self._log.popleft())

    def view(self) -> dict[str, Any]:
        return {
            "build_id": self.id, "status": self.status, "tag": self.tag, "dockerfile": self.dockerfile,
            "generated_dockerfile": self.generated_dockerfile or None,
            "created_at": self.created_at, "started_at": self.started_at, "finished_at": self.finished_at,
            "error": self.error or None, "error_code": self.error_code or None,
            "image": self.image or None, "refused": self.refused, "source_bytes": self.source_bytes,
            "log_tail": b"".join(self._log).decode("utf-8", errors="replace")[-LOG_LIMIT:],
        }


async def run_docker(args: list[str], *, timeout: float, log: Build | None = None) -> tuple[int, bytes, bytes]:
    """Run one docker CLI command; with ``log`` its output is streamed into the build's log."""
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT if log else asyncio.subprocess.PIPE,
    )
    output = bytearray()

    async def read() -> None:
        assert process.stdout is not None
        while chunk := await process.stdout.read(65536):
            output.extend(chunk[-LOG_LIMIT:])
            if log is not None:
                log.write_log(chunk)

    try:
        if log is not None:
            await asyncio.wait_for(asyncio.gather(read(), process.wait()), timeout)
            return process.returncode or 0, bytes(output[-LOG_LIMIT:]), b""
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        return process.returncode or 0, stdout or b"", stderr or b""
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return 124, bytes(output[-LOG_LIMIT:]), b"timed out"


def unpack_source(archive: str, target: str, *, max_bytes: int) -> str:
    """Unpack a .tar.gz into ``target`` safely; returns the build context directory.

    Refuses absolute paths, ``..``, links that leave the tree, devices and
    archives that unpack beyond ``max_bytes`` or ``MAX_MEMBERS`` entries. An
    archive with one top-level directory (as GitHub's are) builds from inside it.
    """
    try:
        with tarfile.open(archive, "r:*") as tar:
            members = tar.getmembers()
            if len(members) > MAX_MEMBERS:
                raise BuildError(f"The source has more than {MAX_MEMBERS} files", code="source_too_large")
            if sum(max(member.size, 0) for member in members) > max_bytes:
                raise BuildError("The source is too large once unpacked", code="source_too_large")
            tar.extractall(target, filter="data")
    except (tarfile.TarError, OSError, ValueError) as exc:
        if isinstance(exc, BuildError):
            raise
        raise BuildError(f"The source is not a usable .tar.gz archive: {exc}", code="bad_source") from None
    entries = [entry for entry in Path(target).iterdir() if entry.name not in (".", "..")]
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        return str(entries[0])
    return target


def _safe_relative(path: str) -> str:
    cleaned = os.path.normpath(path or "Dockerfile")
    if cleaned.startswith(("/", "..")) or "\x00" in cleaned:
        raise BuildError("The Dockerfile path must stay inside the source", code="bad_dockerfile")
    return cleaned


def detected_dockerfile(context: str) -> str | None:
    """A Dockerfile for a plainly recognisable app, or None."""
    root = Path(context)
    package = root / "package.json"
    if package.is_file():
        try:
            scripts = json.loads(package.read_text(errors="replace")).get("scripts") or {}
        except ValueError:
            scripts = {}
        if "start" in scripts:
            install = "npm ci --omit=dev" if (root / "package-lock.json").is_file() else "npm install --omit=dev"
            return (
                "FROM node:22-alpine\nWORKDIR /app\nCOPY . .\n"
                f"RUN {install} --no-audit --no-fund\nENV NODE_ENV=production NODE_USE_ENV_PROXY=1\n"
                'USER node\nCMD ["npm", "start"]\n'
            )
    procfile = root / "Procfile"
    if (root / "requirements.txt").is_file() and procfile.is_file():
        web = next((line.split(":", 1)[1].strip() for line in procfile.read_text(errors="replace").splitlines()
                    if line.startswith("web:")), "")
        if web:
            return (
                "FROM python:3.12-slim\nWORKDIR /app\nCOPY . .\n"
                "RUN pip install --no-cache-dir -r requirements.txt\nUSER nobody\n"
                f'CMD ["sh", "-c", {json.dumps(web)}]\n'
            )
    return None


class Builder:
    """The builds of one build machine. Kept in memory: a restart forgets running builds."""

    def __init__(self, settings: BuildSettings, *, docker: DockerCall = run_docker, workdir: str | None = None):
        self.settings = settings
        self._docker = docker
        self._workdir = workdir or tempfile.mkdtemp(prefix="manor-builds-")
        self._builds: dict[str, Build] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._slots = asyncio.Semaphore(max(1, settings.max_concurrent))

    # ── requests ──

    def get(self, build_id: str) -> Build:
        build = self._builds.get(build_id)
        if build is None:
            raise BuildError("No such build on this machine", code="build_not_found", status_code=404)
        return build

    async def receive_source(self, build_id: str, chunks) -> Build:
        if not BUILD_ID.match(build_id or ""):
            raise BuildError("build_id must be 8-64 letters, digits, - or _", code="bad_build_id")
        existing = self._builds.get(build_id)
        if existing is not None and existing.status != "received":
            raise BuildError("This build has already started", code="build_started", status_code=409)
        directory = os.path.join(self._workdir, build_id)
        shutil.rmtree(directory, ignore_errors=True)
        os.makedirs(directory)
        archive = os.path.join(directory, "source.tar.gz")
        size = 0
        with open(archive, "wb") as out:
            async for chunk in chunks:
                size += len(chunk)
                if size > self.settings.source_max_bytes:
                    shutil.rmtree(directory, ignore_errors=True)
                    raise BuildError(
                        f"The source is larger than {self.settings.source_max_bytes // (1024 * 1024)} MB",
                        code="source_too_large", status_code=413,
                    )
                out.write(chunk)
        try:
            context = await asyncio.to_thread(
                unpack_source, archive, os.path.join(directory, "src"), max_bytes=self.settings.unpacked_max_bytes,
            )
        except BuildError:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        finally:
            if os.path.exists(archive):
                os.unlink(archive)
        build = Build(id=build_id, source_dir=context, directory=directory, source_bytes=size)
        self._builds[build_id] = build
        self._forget_old()
        return build

    async def start(self, build_id: str, *, tag: str, dockerfile: str = "Dockerfile") -> Build:
        build = self.get(build_id)
        if build.status != "received":
            raise BuildError("This build has already started", code="build_started", status_code=409)
        if not TAG.match(tag or ""):
            raise BuildError("tag must be repository:tag in lowercase", code="bad_tag")
        relative = _safe_relative(dockerfile)
        if not (Path(build.source_dir) / relative).is_file():
            generated = await asyncio.to_thread(detected_dockerfile, build.source_dir)
            if generated is None or dockerfile not in ("", "Dockerfile"):
                raise BuildError(
                    f"No {relative} in the source, and it is not a Node app with `npm start` or a Python app with "
                    "a Procfile `web:` line. Add a Dockerfile.",
                    code="no_dockerfile",
                )
            relative = "Dockerfile.manor"
            Path(build.source_dir, relative).write_text(generated)
            build.generated_dockerfile = generated
        build.tag, build.dockerfile, build.status = tag, relative, "queued"
        self._tasks[build_id] = asyncio.create_task(self._run(build))
        return build

    # ── the build ──

    async def _run(self, build: Build) -> None:
        async with self._slots:
            build.status, build.started_at = "building", time.time()
            container = f"manor-build-{build.id}"[:63]
            channels: SandboxChannels | None = None
            output = os.path.join(build.directory, "image.tar")
            succeeded = False
            try:
                channels = SandboxChannels(
                    f"build-{build.id}", database=False, outbound=list(self.settings.allow), purpose="build",
                    root=self.settings.channel_root, volume=self.settings.channel_volume,
                    database_address=None, package_hosts=[],
                )
                await channels.open()
                await self._step(build, ["docker", "run", "-d", "--name", container, "--network", "none",
                                         "--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=unconfined",
                                         "--security-opt", "systempaths=unconfined",
                                         "--memory", self.settings.memory, "--memory-swap", self.settings.memory,
                                         "--cpus", self.settings.cpus, "--pids-limit", "4096",
                                         "--label", "sandbox.role=builder", "--label", f"sandbox.build={build.id}",
                                         "-e", "BUILDKITD_FLAGS=--oci-worker-no-process-sandbox",
                                         *[arg for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
                                           for arg in ("-e", f"{key}={PROXY}")],
                                         "-e", "MANOR_CHANNELS=/run/manor",
                                         *channels.mount_args(), self.settings.image],
                                 timeout=60, what="start the build container")
                await self._step(build, ["docker", "exec", "-d", container, "/usr/local/bin/manor-shim"],
                                 timeout=30, what="start its proxy channel")
                await self._wait_for_buildkit(build, container)
                await self._step(build, ["docker", "cp", f"{build.source_dir}/.", f"{container}:{CONTAINER_SOURCE}"],
                                 timeout=120, what="copy the source in")
                code, _, _ = await self._docker(
                    ["docker", "exec", container, "buildctl", "--addr", BUILDKIT_SOCKET, "build",
                     "--frontend", "dockerfile.v0", "--progress", "plain",
                     "--local", f"context={CONTAINER_SOURCE}", "--local", f"dockerfile={CONTAINER_SOURCE}",
                     "--opt", f"filename={build.dockerfile}",
                     *[arg for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
                       for arg in ("--opt", f"build-arg:{key}={PROXY}")],
                     "--output", f"type=docker,name={build.tag},dest={CONTAINER_OUTPUT}"],
                    timeout=self.settings.timeout_seconds, log=build,
                )
                if code == 124:
                    raise BuildError(f"The build took longer than {self.settings.timeout_seconds} seconds",
                                     code="build_timeout")
                if code != 0:
                    raise BuildError("The build failed; see the end of its log", code="build_failed")
                await self._step(build, ["docker", "cp", f"{container}:{CONTAINER_OUTPUT}", output],
                                 timeout=300, what="copy the image out")
                if os.path.getsize(output) > self.settings.image_max_bytes:
                    raise BuildError(
                        f"The image is larger than {self.settings.image_max_bytes // (1024 * 1024)} MB",
                        code="image_too_large",
                    )
                await self._step(build, ["docker", "load", "-q", "-i", output], timeout=300, what="load the image")
                _, inspected, _ = await self._docker(
                    ["docker", "image", "inspect", "--format", "{{.Id}} {{.Size}}", build.tag], timeout=30)
                image_id, _, size = inspected.decode().strip().partition(" ")
                build.image = {"ref": build.tag, "id": image_id, "size_bytes": int(size or 0),
                               "archive_bytes": os.path.getsize(output)}
                if self.settings.push:
                    build.status = "pushing"
                    code, out, _ = await self._docker(["docker", "push", build.tag], timeout=600, log=build)
                    if code != 0:
                        raise BuildError("The image was built but could not be pushed", code="push_failed")
                    digest = re.search(rb"digest: (sha256:[0-9a-f]{64})", out)
                    build.image["digest"] = digest.group(1).decode() if digest else None
                succeeded = True
            except (BuildError, ChannelError) as exc:
                build.error, build.error_code = str(exc), exc.code
            except Exception as exc:  # noqa: BLE001 - the build reports what happened; the runner goes on
                logger.warning("[builder] build %s failed", build.id, exc_info=True)
                build.error, build.error_code = f"The build could not run: {exc}", "build_error"
            finally:
                if channels is not None:
                    build.refused = [d for d in channels.decisions if d["event"] == "refused"][-50:]
                    await channels.close()
                await self._docker(["docker", "rm", "-f", "-v", container], timeout=60)
                if build.directory:
                    shutil.rmtree(build.directory, ignore_errors=True)
                # Finished only once everything it used is gone.
                build.status = "succeeded" if succeeded else "failed"
                build.finished_at = time.time()
                self._tasks.pop(build.id, None)

    async def _step(self, build: Build, args: list[str], *, timeout: float, what: str) -> None:
        code, out, err = await self._docker(args, timeout=timeout)
        if code != 0:
            detail = (err or out).decode("utf-8", errors="replace").strip()[-500:]
            build.write_log(f"\n[manor] could not {what}: {detail}\n".encode())
            raise BuildError(f"The build machine could not {what}", code="builder_failed")

    async def _wait_for_buildkit(self, build: Build, container: str) -> None:
        deadline = time.time() + 60
        while time.time() < deadline:
            code, _, _ = await self._docker(
                ["docker", "exec", container, "buildctl", "--addr", BUILDKIT_SOCKET, "debug", "workers"], timeout=10)
            if code == 0:
                return
            await asyncio.sleep(0.5)
        raise BuildError("The build container did not get ready", code="builder_failed")

    def _forget_old(self) -> None:
        finished = sorted((b for b in self._builds.values() if b.finished_at), key=lambda b: b.finished_at)
        for build in finished[:-KEEP_FINISHED] if len(finished) > KEEP_FINISHED else []:
            self._builds.pop(build.id, None)

    async def close(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        shutil.rmtree(self._workdir, ignore_errors=True)
