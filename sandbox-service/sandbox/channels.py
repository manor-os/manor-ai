"""Channels: a sandbox with no network reaches only what the runner opens for it.

A sandbox created with ``channels`` (``ChannelSpec``) runs with
``--network none``: no interface but loopback, no DNS, no route to the
internet, the private network, the host or another container. The runner
serves, for that sandbox alone, Unix sockets in a directory of its own, which
the container sees read-only at ``/run/manor``:

``pg.sock``
    Only to the Workspace data database the runner is configured with
    (``SANDBOX_CHANNEL_DATABASE``, ``host:port``); the request can turn it on,
    never choose where it goes.
``egress.sock``
    An HTTP proxy (CONNECT to 443 or 80, or plain ``http://``) that lets
    through only the domains the request declared (``outbound``), and, while
    the sandbox installs its dependencies, the package hosts
    (``SANDBOX_CHANNEL_PACKAGE_HOSTS``). It resolves names itself and refuses
    a name that resolves to anything but public internet addresses, so a
    declared name pointed at the private network gets nowhere. Every decision
    is kept (``decisions``) and refusals are logged.

``models.sock``
    Only to Manor's model gateway (``SANDBOX_CHANNEL_MODELS``, its base URL),
    and only when the sandbox was given a model token: POST to the
    gateway's Anthropic and OpenAI paths, with whatever key the code sent
    replaced by that token, which stays here and never enters the container.
    The gateway picks the company's key, bills the Workspace and keeps to its
    rules.

Inside the container ``shim.py`` (copied into the directory, started by the
runner) turns them into ordinary local addresses: ``127.0.0.1:5432`` for the
database and ``127.0.0.1:3128`` as ``HTTP(S)_PROXY``, so service code needs no
change. The shim runs as the container's user; stopping it only cuts off that
sandbox.

The directory is ``<SANDBOX_CHANNEL_ROOT>/<16 hex of the sandbox id>``. A
runner on the host bind-mounts it; a runner that itself runs in a container
mounts the named volume ``SANDBOX_CHANNEL_VOLUME`` at ``SANDBOX_CHANNEL_ROOT``
and gives each sandbox its subdirectory (``volume-subpath``). Socket paths
must stay under ~100 bytes, so the root is kept short.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import ipaddress
import logging
import os
import re
import shutil
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

CONTAINER_DIR = "/run/manor"
DATABASE_SOCKET = "pg.sock"
EGRESS_SOCKET = "egress.sock"
MODELS_SOCKET = "models.sock"
LOCAL_MODELS_PORT = 4000
# What code may ask the model gateway for; everything else is refused here.
MODEL_PATHS = ("/anthropic/v1/messages", "/anthropic/v1/messages/count_tokens", "/openai/v1/responses",
               "/openai/v1/chat/completions")
# Not passed to the gateway: hop-by-hop headers, and any key the code sent.
_MODEL_DROPPED = (b"authorization:", b"x-api-key:", b"host:", b"connection:", b"keep-alive:", b"proxy-",
                  b"te:", b"upgrade:")
SHIM_FILE = "shim.py"
LOCAL_DATABASE_PORT = 5432
LOCAL_PROXY_PORT = 3128
PROXY_PORTS = frozenset({443, 80})
MAX_OUTBOUND = 20
MAX_CONNECTIONS = 64
HEADER_TIMEOUT_SECONDS = 10
MAX_SOCKET_PATH = 100
_SHIM_SOURCE = Path(__file__).with_name("channel_shim.py")

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"^(?:\*\.)?(?:{_LABEL}\.)+[a-z]{{2,63}}$")
_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")


class ChannelError(Exception):
    """A channel request or configuration the runner cannot honour; ``code`` says which."""

    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


def normalize_domain(raw: str) -> str:
    """A declared outbound domain, lowercased; raises ValueError when it is not one Manor lets through.

    A name or a leading ``*.`` wildcard; never an IP address, a port, a path or
    an internal name.
    """
    domain = str(raw or "").strip().lower().rstrip(".")
    if not _DOMAIN.match(domain):
        raise ValueError(f"{raw!r} is not a domain name (a wildcard may only lead: *.example.com)")
    bare = domain[2:] if domain.startswith("*.") else domain
    if bare == "localhost" or bare.endswith(_INTERNAL_SUFFIXES):
        raise ValueError(f"{raw!r} is an internal name")
    return domain


def declared(host: str, domains) -> bool:
    host = host.lower().rstrip(".")
    for item in domains:
        if item.startswith("*."):
            if host.endswith(item[1:]) and host != item[2:]:
                return True
        elif host == item:
            return True
    return False


def parse_address(raw: str) -> tuple[str, int] | None:
    """``host:port`` from the runner's configuration; None when unset."""
    raw = (raw or "").strip()
    if not raw:
        return None
    host, _, port = raw.rpartition(":")
    if not host or not port.isdigit():
        raise ChannelError(f"SANDBOX_CHANNEL_DATABASE must be host:port, not {raw!r}", code="channels_not_configured")
    return host.strip("[]"), int(port)


def parse_gateway(raw: str) -> tuple[str, str, int, bool, str] | None:
    """``(url, host, port, tls, base path)`` of the model gateway from the runner's configuration; None when unset."""
    raw = (raw or "").strip().rstrip("/")
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ChannelError(f"SANDBOX_CHANNEL_MODELS must be an http(s) URL, not {raw!r}", code="channels_not_configured")
    tls = parts.scheme == "https"
    return raw, parts.hostname, parts.port or (443 if tls else 80), tls, parts.path.rstrip("/")


def model_env() -> dict[str, str]:
    """Where model SDKs find the model channel. The keys are placeholders: the channel puts the real one on."""
    base = f"http://127.0.0.1:{LOCAL_MODELS_PORT}"
    return {"OPENAI_BASE_URL": f"{base}/openai/v1", "ANTHROPIC_BASE_URL": f"{base}/anthropic",
            "OPENAI_API_KEY": "manor-model-channel", "ANTHROPIC_API_KEY": "manor-model-channel"}


def directory_name(sandbox_id: str) -> str:
    return hashlib.sha256(sandbox_id.encode()).hexdigest()[:16]


def container_env() -> dict[str, str]:
    """What a channel sandbox's processes see: the proxy for HTTP(S) and nothing to resolve locally."""
    proxy = f"http://127.0.0.1:{LOCAL_PROXY_PORT}"
    return {
        "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
        "MANOR_CHANNELS": CONTAINER_DIR,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    }


class SandboxChannels:
    """The channels of one sandbox: open before its container is created, closed when it is destroyed."""

    def __init__(
        self, sandbox_id: str, *, database: bool, outbound: list[str], root: str, volume: str = "",
        database_address: tuple[str, int] | None, package_hosts: list[str], purpose: str = "service",
        model_token: str = "", model_gateway: tuple[str, str, int, bool, str] | None = None,
    ):
        if database and database_address is None:
            raise ChannelError(
                "This runner has no Workspace data database configured (SANDBOX_CHANNEL_DATABASE)",
                code="channels_not_configured",
            )
        if model_token and model_gateway is None:
            raise ChannelError(
                "This runner has no model gateway configured (SANDBOX_CHANNEL_MODELS)", code="channels_not_configured",
            )
        self._model_token = model_token
        self._model_gateway = model_gateway if model_token else None
        self.sandbox_id = sandbox_id
        self.database = database
        self.outbound = tuple(normalize_domain(d) for d in outbound)
        self.root = root
        self.volume = volume
        self.name = directory_name(sandbox_id)
        self.path = os.path.join(root, self.name)
        self._database_address = database_address
        self._package_hosts = tuple(normalize_domain(d) for d in package_hosts)
        self.installing = False
        # Who is refused, in the words of a refusal: a service's declaration or the build allow-list.
        self.purpose = purpose
        self.decisions: collections.deque[dict] = collections.deque(maxlen=200)
        self._servers: list[asyncio.AbstractServer] = []
        self._slots = asyncio.Semaphore(MAX_CONNECTIONS)

    def identity(self) -> tuple:
        """What makes two requests the same sandbox (idempotency)."""
        base = ("channels", self.database, tuple(sorted(self.outbound)))
        return base + ("models",) if self._model_gateway else base

    # ── lifecycle ──

    async def open(self) -> None:
        if len(os.path.join(self.path, EGRESS_SOCKET)) > MAX_SOCKET_PATH:
            raise ChannelError(
                f"SANDBOX_CHANNEL_ROOT {self.root!r} is too long for socket paths; use a short one such as /run/msb",
                code="channels_not_configured",
            )
        os.makedirs(self.path, mode=0o755, exist_ok=True)
        os.chmod(self.path, 0o755)
        shutil.copyfile(_SHIM_SOURCE, os.path.join(self.path, SHIM_FILE))
        os.chmod(os.path.join(self.path, SHIM_FILE), 0o644)
        try:
            if self.database:
                self._servers.append(await self._serve(DATABASE_SOCKET, self._to_database))
            self._servers.append(await self._serve(EGRESS_SOCKET, self._egress))
            if self._model_gateway:
                self._servers.append(await self._serve(MODELS_SOCKET, self._to_models))
        except BaseException:
            await self.close()
            raise

    async def _serve(self, name: str, handler) -> asyncio.AbstractServer:
        path = os.path.join(self.path, name)
        if os.path.lexists(path):
            os.unlink(path)

        async def guarded(reader, writer):
            if self._slots.locked():
                writer.close()
                return
            async with self._slots:
                try:
                    await handler(reader, writer)
                except Exception:  # noqa: BLE001 - one connection's failure is that connection's
                    logger.debug("[channels] %s connection failed", self.sandbox_id, exc_info=True)
                    writer.close()

        server = await asyncio.start_unix_server(guarded, path=path)
        # The container's user is not the runner's: it must be able to connect, never to replace.
        os.chmod(path, 0o666)
        return server

    async def close(self) -> None:
        for server in self._servers:
            server.close()
        for server in self._servers:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=2)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - closing is best effort
                pass
        self._servers.clear()
        shutil.rmtree(self.path, ignore_errors=True)

    def mount_args(self) -> list[str]:
        if self.volume:
            spec = f"type=volume,src={self.volume},dst={CONTAINER_DIR},volume-subpath={self.name},readonly"
        else:
            spec = f"type=bind,src={self.path},dst={CONTAINER_DIR},readonly"
        return ["--mount", spec]

    # ── what the channels do ──

    def _note(self, event: str, host: str, **extra) -> None:
        entry = {"ts": round(time.time(), 3), "event": event, "host": host, **extra}
        self.decisions.append(entry)
        if event == "refused":
            logger.info("[channels] %s refused %s: %s", self.sandbox_id, host, extra.get("why"))

    def allowed_domains(self) -> tuple[str, ...]:
        return self.outbound + (self._package_hosts if self.installing else ())

    async def _to_database(self, reader, writer) -> None:
        assert self._database_address is not None
        host, port = self._database_address
        up_reader, up_writer = await asyncio.open_connection(host, port)
        await _join(reader, writer, up_reader, up_writer)

    async def _egress(self, reader, writer) -> None:
        try:
            request = await asyncio.wait_for(reader.readline(), HEADER_TIMEOUT_SECONDS)
            headers = []
            while True:
                line = await asyncio.wait_for(reader.readline(), HEADER_TIMEOUT_SECONDS)
                if line in (b"\r\n", b"\n", b""):
                    break
                headers.append(line)
                if len(headers) > 100:
                    break
        except asyncio.TimeoutError:
            writer.close()
            return
        try:
            method, target, version = request.decode("latin-1").split()
        except ValueError:
            writer.close()
            return
        if method == "CONNECT":
            host, _, port_text = target.rpartition(":")
            port = int(port_text) if port_text.isdigit() else 443
        else:
            parts = urlsplit(target)
            host, port = parts.hostname or "", parts.port or 80
        host = host.strip("[]").lower()
        if port not in PROXY_PORTS:
            return await self._refuse(writer, host, f"port {port} is not allowed (only 443 and 80)")
        if not declared(host, self.allowed_domains()):
            return await self._refuse(writer, host, (
                f"builds may not reach {host} (not a registry or package host this machine allows)"
                if self.purpose == "build" else f"this service has not declared {host}"))
        address = await _public_address(host, port)
        if address is None:
            return await self._refuse(writer, host, f"{host} does not resolve to a public internet address")
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(address, port), 15)
        except (OSError, asyncio.TimeoutError) as exc:
            return await self._refuse(writer, host, f"could not connect ({exc.__class__.__name__})")
        self._note("allowed", host, address=address, port=port)
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        else:
            parts = urlsplit(target)
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            up_writer.write(f"{method} {path} {version}\r\n".encode("latin-1") + b"".join(
                h for h in headers if not h.lower().startswith(b"proxy-")) + b"\r\n")
            await up_writer.drain()
        await _join(reader, writer, up_reader, up_writer)

    async def _to_models(self, reader, writer) -> None:
        """One request to the model gateway, with the sandbox's token in place of any key the code sent."""
        assert self._model_gateway is not None
        url, host, port, tls, base_path = self._model_gateway
        try:
            request = await asyncio.wait_for(reader.readline(), HEADER_TIMEOUT_SECONDS)
            headers = []
            while True:
                line = await asyncio.wait_for(reader.readline(), HEADER_TIMEOUT_SECONDS)
                if line in (b"\r\n", b"\n", b""):
                    break
                headers.append(line)
                if len(headers) > 100:
                    break
        except asyncio.TimeoutError:
            writer.close()
            return
        try:
            method, target, version = request.decode("latin-1").split()
        except ValueError:
            writer.close()
            return
        path = urlsplit(target).path or "/"
        if method != "POST" or path not in MODEL_PATHS:
            return await self._refuse(writer, "models", f"{method} {path} is not a model call Manor passes on")
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=True if tls else None, server_hostname=host if tls else None),
                15)
        except (OSError, asyncio.TimeoutError) as exc:
            return await self._refuse(writer, "models", f"the model gateway could not be reached ({exc.__class__.__name__})")
        self._note("allowed", "models", path=path)
        query = urlsplit(target).query
        kept = [h for h in headers if not h.lower().startswith(_MODEL_DROPPED)]
        up_writer.write(
            f"POST {base_path}{path}{'?' + query if query else ''} HTTP/1.1\r\n".encode("latin-1")
            + f"Host: {host}{'' if port in (80, 443) else f':{port}'}\r\n".encode("latin-1")
            + f"Authorization: Bearer {self._model_token}\r\nConnection: close\r\n".encode("latin-1")
            + b"".join(kept) + b"\r\n"
        )
        await up_writer.drain()
        await _join(reader, writer, up_reader, up_writer)

    async def _refuse(self, writer, host: str, why: str) -> None:
        self._note("refused", host, why=why)
        text = f"Manor refused this request: {why}.\n".encode()
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: "
                     + str(len(text)).encode() + b"\r\nConnection: close\r\n\r\n" + text)
        try:
            await writer.drain()
        finally:
            writer.close()


async def _public_address(host: str, port: int) -> str | None:
    """The first address ``host`` resolves to, when every one is on the public internet."""
    try:
        ipaddress.ip_address(host)
        return None  # an address literal is never a declared domain
    except ValueError:
        pass
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 10,
        )
    except (socket.gaierror, asyncio.TimeoutError, OSError):
        return None
    addresses = [info[4][0] for info in infos]
    if not addresses or not all(ipaddress.ip_address(a).is_global for a in addresses):
        return None
    return addresses[0]


async def _pipe(reader, writer) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _join(reader, writer, up_reader, up_writer) -> None:
    await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
