"""Servers: a Workspace's independent code server, run from an image with no network.

A server is one long-running process from an image a build machine made
(sandbox/builder.py). Its container has no network, no capabilities, a
read-only root filesystem with a writable ``/tmp``, and never runs as root
(an image that would is run as 65534). It reaches only what the runner opens
for it (sandbox/channels.py): its database channel and its declared domains;
requests come in through its inbound socket, which the runner's
``request`` forwards to the server's ``PORT``.

``manor-shim`` (sandbox-service/shim) turns the channels into ordinary local
addresses inside any image. The runner takes it out of ``SANDBOX_SHIM_IMAGE``
once and mounts it read-only into every server, so no machine installs it.

A server sleeps (its container is removed) after ``SANDBOX_SERVER_IDLE_SECONDS``
without a request and is started again by the platform when one comes. The
seconds each server runs are counted here, and the platform collects them
(``collect_usage``) to bill the Workspace; a restarted runner loses the count
since the last collection (no charge, never a double one). Server
images on the machine are kept for the ``SANDBOX_SERVER_IMAGE_KEEP`` most
recently started; older ones are removed unless a server runs them.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

from .channels import ChannelError, SandboxChannels, container_env, model_env

logger = logging.getLogger(__name__)

SERVER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
IMAGE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,300}$")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
RESERVED_ENV = frozenset({"PORT", "MANOR_CHANNELS", "MANOR_INBOUND", "MANOR_COMMAND", *container_env()})
INBOUND_DIR = "/run/manor-in"
SHIM_PATH = "/opt/manor/manor-shim"
NOBODY = "65534:65534"
HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
                        "transfer-encoding", "upgrade", "host", "content-length"})
LOG_LIMIT = 64 * 1024

DockerCall = Callable[..., Awaitable[tuple[int, bytes, bytes]]]


class ServerError(Exception):
    """A server request the runner refuses or a server that did not start; ``code`` says which."""

    def __init__(self, message: str, *, code: str, status_code: int = 400, log: str = ""):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.log = log


def with_model_env(env: dict[str, str]) -> dict[str, str]:
    """Point model SDKs at the model channel, unless the server set that provider's own key (a direct call)."""
    channel = model_env()
    for provider in ("OPENAI", "ANTHROPIC"):
        if f"{provider}_API_KEY" in env:
            channel.pop(f"{provider}_API_KEY")
            channel.pop(f"{provider}_BASE_URL")
    return {**channel, **env}


@dataclass
class ServerSettings:
    shim_image: str
    channel_root: str
    channel_volume: str = ""
    database_address: tuple[str, int] | None = None
    idle_seconds: int = 900
    start_timeout_seconds: int = 60
    image_keep: int = 20
    memory_max: str = "2g"
    cpus_max: float = 2.0
    # The model gateway (channels.parse_gateway); None = no model channel on this runner.
    model_gateway: tuple | None = None


@dataclass
class Server:
    id: str
    image: str
    port: int
    health_path: str
    container: str = ""
    status: str = "starting"  # starting | running | failed | stopped
    error: str = ""
    error_code: str = ""
    started_at: float = 0.0
    last_request_at: float = 0.0
    counted_to: float = 0.0  # running time before this is in the machine's usage count
    channels: SandboxChannels | None = None
    inbound_path: str = ""

    def view(self) -> dict[str, Any]:
        return {"server_id": self.id, "status": self.status, "image": self.image, "port": self.port,
                "started_at": self.started_at or None, "last_request_at": self.last_request_at or None,
                "error": self.error or None, "error_code": self.error_code or None,
                "refused": [d for d in (self.channels.decisions if self.channels else []) if d["event"] == "refused"][-50:]}


async def run_docker(args: list[str], *, timeout: float) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return 124, b"", b"timed out"
    return process.returncode or 0, stdout or b"", stderr or b""


class Servers:
    """The servers of one machine. Kept in memory: a restarted runner has none (the platform starts them again)."""

    def __init__(self, settings: ServerSettings, *, docker: DockerCall = run_docker):
        self.settings = settings
        self._docker = docker
        self._servers: dict[str, Server] = {}
        self._locks: collections.defaultdict[str, asyncio.Lock] = collections.defaultdict(asyncio.Lock)
        self._image_started: dict[str, float] = {}
        self._usage: collections.defaultdict[str, float] = collections.defaultdict(float)  # seconds not collected
        self._shim_ready = False
        self._reaper: asyncio.Task | None = None

    # ── the shim, once per machine ──

    def _shim_dir(self) -> str:
        return os.path.join(self.settings.channel_root, ".shim")

    def _shim_mount(self) -> list[str]:
        if self.settings.channel_volume:
            spec = f"type=volume,src={self.settings.channel_volume},dst=/opt/manor,volume-subpath=.shim,readonly"
        else:
            spec = f"type=bind,src={self._shim_dir()},dst=/opt/manor,readonly"
        return ["--mount", spec]

    async def _ensure_shim(self) -> None:
        if self._shim_ready and os.path.exists(os.path.join(self._shim_dir(), "manor-shim")):
            return
        os.makedirs(self._shim_dir(), exist_ok=True)
        holder = f"manor-shim-copy-{os.getpid()}"
        await self._docker(["docker", "rm", "-f", "-v", holder], timeout=30)
        code, _, err = await self._docker(["docker", "create", "--name", holder, self.settings.shim_image], timeout=120)
        if code != 0:
            raise ServerError(f"This machine cannot get manor-shim from {self.settings.shim_image}: "
                              f"{err.decode(errors='replace')[-300:]}", code="shim_unavailable", status_code=503)
        try:
            code, _, err = await self._docker(
                ["docker", "cp", f"{holder}:/usr/local/bin/manor-shim", os.path.join(self._shim_dir(), "manor-shim")],
                timeout=60)
            if code != 0:
                raise ServerError("This machine could not copy manor-shim out of its image", code="shim_unavailable",
                                  status_code=503)
        finally:
            await self._docker(["docker", "rm", "-f", "-v", holder], timeout=30)
        os.chmod(os.path.join(self._shim_dir(), "manor-shim"), 0o755)
        self._shim_ready = True

    # ── start / stop ──

    def get(self, server_id: str) -> Server:
        server = self._servers.get(server_id)
        if server is None:
            raise ServerError("No such server on this machine", code="server_not_found", status_code=404)
        return server

    async def start(self, server_id: str, *, image: str, port: int = 8080, env: dict[str, str] | None = None,
                    outbound: list[str] | None = None, database: bool = False, health_path: str = "/",
                    memory: str = "512m", cpus: float = 0.5, model_token: str = "") -> Server:
        """Start the server (or answer the running one for the same image). Returns once it is healthy."""
        if not SERVER_ID.match(server_id or ""):
            raise ServerError("server_id must be 8-64 letters, digits, - or _", code="bad_server_id")
        if not IMAGE.match(image or ""):
            raise ServerError("image must be an image reference", code="bad_image")
        if not 1 <= int(port) <= 65535:
            raise ServerError("port must be 1-65535", code="bad_port")
        if not health_path.startswith("/") or any(c in health_path for c in "\r\n "):
            raise ServerError("health_path must be a path such as /health", code="bad_health_path")
        env = dict(env or {})
        for name in env:
            if not ENV_NAME.match(name) or name in RESERVED_ENV:
                raise ServerError(f"{name} cannot be set (not a name, or one Manor sets)", code="bad_env")
        async with self._locks[server_id]:
            current = self._servers.get(server_id)
            if current is not None and current.status == "running" and current.image == image:
                current.last_request_at = time.time()
                return current
            if current is not None:
                await self._remove(current)
            await self._ensure_shim()
            server = Server(id=server_id, image=image, port=int(port), health_path=health_path)
            self._servers[server_id] = server
            try:
                await self._run(server, env=env, outbound=outbound or [], database=database, memory=memory, cpus=cpus,
                                model_token=model_token)
            except (ServerError, ChannelError) as exc:
                server.status, server.error = "failed", str(exc)
                server.error_code = getattr(exc, "code", "server_failed")
                await self._remove(server, keep_record=True)
                raise
            server.status, server.started_at, server.last_request_at = "running", time.time(), time.time()
            server.counted_to = server.started_at
            self._image_started[image] = time.time()
            await self._prune_images()
            self._ensure_reaper()
            return server

    def _isolation_args(self, channels: SandboxChannels, *, run_as: list[str], memory: str, cpus: float,
                        env: dict[str, str], label: str) -> list[str]:
        """What every server and one-off command gets: no network, no privileges, its channels, manor-shim."""
        settings = self.settings
        args = ["--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                "--tmpfs", "/tmp:size=256m", "--memory", _clamp_memory(memory, settings.memory_max),
                "--cpus", str(min(float(cpus), settings.cpus_max)), "--pids-limit", "512",
                "--label", "sandbox.role=server", "--label", label, *run_as,
                *channels.mount_args(), *self._shim_mount(),
                "-e", "MANOR_CHANNELS=/run/manor", "-e", "NODE_USE_ENV_PROXY=1"]
        for key, value in {**container_env(), **env}.items():
            args += ["-e", f"{key}={value}"]
        return args

    async def _image_user(self, image: str) -> list[str]:
        """Pull the image if it is not here; never root: an image that would run as root runs as 65534."""
        code, _, _ = await self._docker(["docker", "image", "inspect", image], timeout=30)
        if code != 0:
            code, _, err = await self._docker(["docker", "pull", "-q", image], timeout=600)
            if code != 0:
                raise ServerError(f"The image could not be pulled: {err.decode(errors='replace')[-300:]}",
                                  code="image_unavailable", status_code=503)
        _, user, _ = await self._docker(["docker", "image", "inspect", "--format", "{{.Config.User}}", image],
                                        timeout=30)
        user = user.decode().strip()
        return [] if user and user.split(":")[0] not in ("root", "0") else ["--user", NOBODY]

    async def _run(self, server: Server, *, env, outbound, database, memory, cpus, model_token: str = "") -> None:
        settings = self.settings
        run_as = await self._image_user(server.image)
        server.channels = SandboxChannels(
            f"server-{server.id}", database=database, outbound=list(outbound), root=settings.channel_root,
            volume=settings.channel_volume, database_address=settings.database_address, package_hosts=[],
            model_token=model_token, model_gateway=settings.model_gateway,
        )
        if model_token:
            env = with_model_env(env)
        await server.channels.open()
        inbound_name = server.channels.name + "-in"
        inbound_host = os.path.join(settings.channel_root, inbound_name)
        shutil.rmtree(inbound_host, ignore_errors=True)
        os.makedirs(inbound_host)
        os.chmod(inbound_host, 0o1777)  # the server's own user creates its inbound socket here
        server.inbound_path = os.path.join(inbound_host, "inbound.sock")
        inbound_mount = (f"type=volume,src={settings.channel_volume},dst={INBOUND_DIR},volume-subpath={inbound_name}"
                         if settings.channel_volume else f"type=bind,src={inbound_host},dst={INBOUND_DIR}")
        server.container = f"manor-srv-{hashlib.sha256(server.id.encode()).hexdigest()[:16]}"
        await self._docker(["docker", "rm", "-f", "-v", server.container], timeout=60)
        args = ["docker", "run", "-d", "--name", server.container,
                *self._isolation_args(server.channels, run_as=run_as, memory=memory, cpus=cpus, env=env,
                                      label=f"sandbox.server={server.id}"),
                "--mount", inbound_mount, "-e", f"PORT={server.port}", "-e", f"MANOR_INBOUND={INBOUND_DIR}"]
        code, _, err = await self._docker([*args, server.image], timeout=120)
        if code != 0:
            raise ServerError(f"The server container could not be created: {err.decode(errors='replace')[-300:]}",
                              code="server_failed", status_code=500)
        code, _, err = await self._docker(["docker", "exec", "-d", server.container, SHIM_PATH], timeout=30)
        if code != 0:
            raise ServerError("The server's channels did not start", code="server_failed", status_code=500,
                              log=await self.logs(server, tail=200))
        await self._wait_healthy(server)

    async def _wait_healthy(self, server: Server) -> None:
        deadline = time.time() + self.settings.start_timeout_seconds
        while time.time() < deadline:
            code, _, _ = await self._docker(
                ["docker", "inspect", "-f", "{{.State.Running}}", server.container], timeout=10)
            if code != 0:
                break
            try:
                status, _, _ = await _http(server.inbound_path, "GET", server.health_path, {}, b"", timeout=5)
                if status < 500:
                    return
            except (OSError, asyncio.TimeoutError, ValueError):
                pass
            await asyncio.sleep(0.25)
        raise ServerError(
            f"The server did not answer on PORT ({server.port}) at {server.health_path} within "
            f"{self.settings.start_timeout_seconds} seconds. It must listen on the port in PORT.",
            code="server_unhealthy", status_code=500, log=await self.logs(server, tail=200),
        )

    async def run_once(self, run_id: str, *, image: str, command: str, env: dict[str, str] | None = None,
                       outbound: list[str] | None = None, database: bool = False, timeout: int = 600,
                       memory: str = "512m", cpus: float = 0.5) -> dict[str, Any]:
        """Run one command in ``image`` with a server's isolation and channels (a migration, say), then remove it.

        The command runs through the image's ``sh`` once manor-shim is up, so
        the database is at 127.0.0.1:5432 as for the server. Returns its exit
        code and the end of its output.
        """
        if not SERVER_ID.match(run_id or ""):
            raise ServerError("run_id must be 8-64 letters, digits, - or _", code="bad_run_id")
        if not IMAGE.match(image or ""):
            raise ServerError("image must be an image reference", code="bad_image")
        if not command.strip() or len(command) > 4000:
            raise ServerError("command must be one shell command line", code="bad_command")
        env = dict(env or {})
        for name in env:
            if not ENV_NAME.match(name) or name in RESERVED_ENV:
                raise ServerError(f"{name} cannot be set (not a name, or one Manor sets)", code="bad_env")
        await self._ensure_shim()
        run_as = await self._image_user(image)
        channels = SandboxChannels(
            f"run-{run_id}", database=database, outbound=list(outbound or []), root=self.settings.channel_root,
            volume=self.settings.channel_volume, database_address=self.settings.database_address, package_hosts=[],
        )
        container = f"manor-run-{hashlib.sha256(run_id.encode()).hexdigest()[:16]}"
        await channels.open()
        started = time.time()
        try:
            await self._docker(["docker", "rm", "-f", "-v", container], timeout=60)
            # The command line travels in the environment: no quoting of user text into a shell here.
            code, out, err = await self._docker(
                ["docker", "run", "--name", container,
                 *self._isolation_args(channels, run_as=run_as, memory=memory, cpus=cpus,
                                       env={**env, "MANOR_COMMAND": command}, label=f"sandbox.run={run_id}"),
                 "--entrypoint", "sh", image, "-c", f'{SHIM_PATH} & sleep 0.3; sh -c "$MANOR_COMMAND"'],
                timeout=timeout,
            )
        finally:
            await self._docker(["docker", "rm", "-f", "-v", container], timeout=60)
            self._usage[run_id] += max(0.0, time.time() - started)  # billed like a server's running time
            refused = [d for d in channels.decisions if d["event"] == "refused"][-50:]
            await channels.close()
        output = (out + err).decode("utf-8", errors="replace")[-LOG_LIMIT:]
        return {"run_id": run_id, "exit_code": code, "timed_out": code == 124 and err == b"timed out",
                "seconds": round(time.time() - started, 2), "output": output, "refused": refused}

    async def stop(self, server_id: str) -> Server:
        async with self._locks[server_id]:
            server = self.get(server_id)
            await self._remove(server, keep_record=True)
            server.status = "stopped"
            return server

    def _count(self, server: Server, now: float) -> None:
        """Add a running server's time since it was last counted to the usage not yet collected."""
        if server.status == "running" and server.counted_to:
            self._usage[server.id] += max(0.0, now - server.counted_to)
            server.counted_to = now

    def collect_usage(self) -> dict[str, float]:
        """The seconds each server ran since the last collection (running ones up to now); counting starts again."""
        now = time.time()
        for server in self._servers.values():
            self._count(server, now)
        usage = {server_id: round(seconds, 3) for server_id, seconds in self._usage.items() if seconds > 0}
        self._usage.clear()
        return usage

    async def _remove(self, server: Server, *, keep_record: bool = False) -> None:
        self._count(server, time.time())
        server.counted_to = 0.0
        if server.container:
            await self._docker(["docker", "rm", "-f", "-v", server.container], timeout=60)
        if server.channels is not None:
            await server.channels.close()
        if server.inbound_path:
            shutil.rmtree(os.path.dirname(server.inbound_path), ignore_errors=True)
        if not keep_record:
            self._servers.pop(server.id, None)

    # ── requests in ──

    async def request(self, server_id: str, method: str, path: str, headers: dict[str, str],
                      body: bytes) -> tuple[int, list[tuple[str, str]], AsyncIterator[bytes]]:
        server = self.get(server_id)
        if server.status != "running":
            raise ServerError("The server is not running", code="server_asleep", status_code=409)
        server.last_request_at = time.time()
        try:
            return await _http(server.inbound_path, method, path, headers, body, timeout=300, stream=True)
        except (OSError, asyncio.TimeoutError, ValueError) as exc:
            raise ServerError(f"The server did not answer: {exc.__class__.__name__}", code="server_unreachable",
                              status_code=502) from None

    async def logs(self, server: Server, *, tail: int = 200) -> str:
        if not server.container:
            return ""
        _, out, err = await self._docker(["docker", "logs", "--tail", str(int(tail)), server.container], timeout=30)
        return (out + err).decode("utf-8", errors="replace")[-LOG_LIMIT:]

    # ── housekeeping ──

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_forever())

    async def _reap_forever(self) -> None:
        while self._servers:
            await asyncio.sleep(min(60, max(1, self.settings.idle_seconds // 4)))
            await self.reap_idle()

    async def reap_idle(self) -> list[str]:
        """Put to sleep the servers no request reached for ``idle_seconds``."""
        now, slept = time.time(), []
        for server in list(self._servers.values()):
            if server.status == "running" and now - server.last_request_at > self.settings.idle_seconds:
                await self.stop(server.id)
                slept.append(server.id)
        return slept

    async def _prune_images(self) -> list[str]:
        """Remove server images beyond the most recently started ``image_keep``, unless a server runs them."""
        in_use = {s.image for s in self._servers.values() if s.status == "running"}
        ordered = sorted(self._image_started, key=self._image_started.get, reverse=True)
        removed = []
        for image in ordered[self.settings.image_keep:]:
            if image in in_use:
                continue
            code, _, _ = await self._docker(["docker", "image", "rm", image], timeout=120)
            self._image_started.pop(image, None)
            if code == 0:
                removed.append(image)
        return removed

    async def close(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
        for server in list(self._servers.values()):
            await self._remove(server)


def _clamp_memory(requested: str, maximum: str) -> str:
    def size(text: str) -> int:
        match = re.fullmatch(r"(\d+)([kmg]?)", (text or "").strip().lower())
        if not match:
            raise ServerError(f"memory must be like 512m or 1g, not {text!r}", code="bad_memory")
        return int(match.group(1)) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[match.group(2)]

    return requested if size(requested) <= size(maximum) else maximum


async def _http(socket_path: str, method: str, path: str, headers: dict[str, str], body: bytes, *,
                timeout: float, stream: bool = False):
    """One HTTP/1.0 request over the server's inbound socket.

    HTTP/1.0 with the connection closed after it: the server answers with a
    length or until it closes, never in chunks, so its answer is passed on as
    it arrives. Returns (status, headers, body chunks); without ``stream`` the
    body is drained and dropped.
    """
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(socket_path), timeout)
    try:
        lines = [f"{method} {path} HTTP/1.0", "Host: server", "Connection: close"]
        lines += [f"{k}: {v}" for k, v in headers.items() if k.lower() not in HOP_BY_HOP and "\n" not in f"{k}{v}"]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
        await writer.drain()
        status_line = await asyncio.wait_for(reader.readline(), timeout)
        parts = status_line.decode("latin-1").split(" ", 2)
        if len(parts) < 2 or not parts[1].isdigit():
            raise ValueError("not an HTTP answer")
        answer_headers: list[tuple[str, str]] = []
        while (line := await asyncio.wait_for(reader.readline(), timeout)) not in (b"\r\n", b"\n", b""):
            name, _, value = line.decode("latin-1").partition(":")
            if name.strip().lower() not in HOP_BY_HOP:
                answer_headers.append((name.strip(), value.strip()))
    except BaseException:
        writer.close()
        raise

    async def chunks() -> AsyncIterator[bytes]:
        try:
            while data := await asyncio.wait_for(reader.read(65536), timeout):
                yield data
        finally:
            writer.close()

    if not stream:
        async for _ in chunks():
            pass
        return int(parts[1]), answer_headers, None
    return int(parts[1]), answer_headers, chunks()
