"""No-network sandboxes with runner-served channels (sandbox-service/sandbox/channels.py).

The channels themselves run for real over Unix sockets; names resolve through a
stub and outside connections land on a local server, so nothing here needs a
network or Docker.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
from pydantic import ValidationError

SANDBOX_SERVICE_ROOT = Path(__file__).resolve().parents[1] / "sandbox-service"
sys.path.insert(0, str(SANDBOX_SERVICE_ROOT))

import sandbox.channels as channels_module  # noqa: E402
from sandbox.channels import ChannelError, SandboxChannels, normalize_domain  # noqa: E402
from sandbox.docker_backend import DockerSandbox  # noqa: E402
from sandbox.errors import InvalidRequest  # noqa: E402
from sandbox.models import ChannelSpec, ContainerConfig, CreateFromFilesRequest  # noqa: E402
from sandbox.skill_runner import SkillRunner, _channel_identity  # noqa: E402
from sandbox_config import config as sandbox_app_config  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def root():
    # Unix socket paths are short (about 100 bytes): a short root, as in production.
    path = tempfile.mkdtemp(prefix="msb", dir="/tmp")
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_only_real_domains_can_be_declared():
    assert normalize_domain(" API.Stripe.com. ") == "api.stripe.com"
    assert normalize_domain("*.feishu.cn") == "*.feishu.cn"
    for bad in ("10.0.0.1", "localhost", "db.internal", "printer.local", "a.*.com", "http://x.com",
                "x.com:443", "x.com/path", "*", ""):
        with pytest.raises(ValueError):
            normalize_domain(bad)
    spec = ChannelSpec(database=True, outbound=["b.com", "A.com", "a.com"])
    assert spec.outbound == ["a.com", "b.com"]
    with pytest.raises(ValidationError):
        ChannelSpec(outbound=[f"d{i}.com" for i in range(21)])
    with pytest.raises(ValidationError):
        CreateFromFilesRequest(skill_name="s", files={"a": "b"}, channels={"database": True, "host": "x"})


def test_a_channel_sandbox_has_no_network_only_its_mounted_channels(root):
    channels = SandboxChannels("sbx1", database=False, outbound=[], root=root,
                               database_address=None, package_hosts=[])
    sandbox = DockerSandbox("sbx1", ContainerConfig(network="manor-sandbox", dns=["9.9.9.9"]), channels=channels)
    sandbox.container_name = "manor-sbx1"
    args = sandbox._build_create_args({})
    assert args[args.index("--network") + 1] == "none"
    assert "--dns" not in args
    mount = args[args.index("--mount") + 1]
    assert mount == f"type=bind,src={channels.path},dst=/run/manor,readonly"
    assert "HTTPS_PROXY=http://127.0.0.1:3128" in args
    # A runner that itself runs in a container hands out subdirectories of a volume.
    channels.volume = "manor-channels"
    assert channels.mount_args()[1] == (
        f"type=volume,src=manor-channels,dst=/run/manor,volume-subpath={channels.name},readonly")


async def _proxy(path: str, request: bytes) -> bytes:
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(request)
    await writer.drain()
    head = await asyncio.wait_for(reader.readline(), 5)
    writer.close()
    return head


@pytest.fixture
def outside(monkeypatch):
    """Names resolve as the test says; a connection to 8.8.4.4 lands on a local echo server."""
    answers: dict[str, list[str]] = {}
    real_open = asyncio.open_connection

    async def resolve(host, port):
        if host not in answers:
            return None
        addresses = answers[host]
        import ipaddress
        return addresses[0] if all(ipaddress.ip_address(a).is_global for a in addresses) else None

    monkeypatch.setattr(channels_module, "_public_address", resolve)
    monkeypatch.setattr(channels_module, "PROXY_PORTS", frozenset({443, 80}))
    state = {"echo_port": None}

    async def open_connection(host, port, *args, **kwargs):
        if host == "8.8.4.4":
            return await real_open("127.0.0.1", state["echo_port"])
        return await real_open(host, port, *args, **kwargs)

    monkeypatch.setattr(channels_module.asyncio, "open_connection", open_connection)
    return answers, state


@pytest.mark.asyncio
async def test_the_proxy_lets_through_only_declared_public_names_and_says_why(root, outside):
    answers, state = outside

    async def echo(reader, writer):
        writer.write(await reader.read(100))
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    state["echo_port"] = server.sockets[0].getsockname()[1]
    answers.update({"api.stripe.com": ["8.8.4.4"], "evil.example.com": ["127.0.0.1"],
                    "files.pythonhosted.org": ["8.8.4.4"]})
    channels = SandboxChannels("sbx2", database=False, outbound=["api.stripe.com", "*.example.com"], root=root,
                               database_address=None, package_hosts=["files.pythonhosted.org"])
    await channels.open()
    egress = os.path.join(channels.path, "egress.sock")
    try:
        assert (await _proxy(egress, b"CONNECT api.stripe.com:443 HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 200")
        assert b"403" in await _proxy(egress, b"CONNECT other.com:443 HTTP/1.1\r\n\r\n")
        # Declared, but pointed at the host: refused all the same.
        assert b"403" in await _proxy(egress, b"CONNECT evil.example.com:443 HTTP/1.1\r\n\r\n")
        assert b"403" in await _proxy(egress, b"CONNECT api.stripe.com:22 HTTP/1.1\r\n\r\n")
        assert b"403" in await _proxy(egress, b"GET http://other.com/ HTTP/1.1\r\nHost: other.com\r\n\r\n")
        # Package hosts only while the sandbox installs its dependencies.
        assert b"403" in await _proxy(egress, b"CONNECT files.pythonhosted.org:443 HTTP/1.1\r\n\r\n")
        channels.installing = True
        assert (await _proxy(egress, b"CONNECT files.pythonhosted.org:443 HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 200")
        channels.installing = False
        refused = [d for d in channels.decisions if d["event"] == "refused"]
        assert [d["host"] for d in refused] == ["other.com", "evil.example.com", "api.stripe.com", "other.com",
                                               "files.pythonhosted.org"]
        assert "has not declared other.com" in refused[0]["why"]
        assert "public internet" in refused[1]["why"]
    finally:
        await channels.close()
        server.close()
    assert not os.path.exists(channels.path)  # the directory goes with the sandbox


@pytest.mark.asyncio
async def test_the_database_channel_reaches_only_the_configured_database(root):
    async def database(reader, writer):
        writer.write(b"R")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(database, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    channels = SandboxChannels("sbx3", database=True, outbound=[], root=root,
                               database_address=("127.0.0.1", port), package_hosts=[])
    await channels.open()
    try:
        reader, writer = await asyncio.open_unix_connection(os.path.join(channels.path, "pg.sock"))
        assert await asyncio.wait_for(reader.read(1), 5) == b"R"
        writer.close()
        assert oct(os.stat(channels.path).st_mode & 0o777) == "0o755"  # the container cannot replace a socket
    finally:
        await channels.close()
        server.close()
    # A database channel on a runner without a configured database is refused, not silently left out.
    with pytest.raises(ChannelError) as refused:
        SandboxChannels("sbx4", database=True, outbound=[], root=root, database_address=None, package_hosts=[])
    assert refused.value.code == "channels_not_configured"


@pytest.mark.asyncio
async def test_the_model_channel_reaches_only_the_gateway_with_the_runners_token(root):
    """The code's own key never leaves; the token never enters; only model calls pass."""
    seen: list[bytes] = []

    async def gateway(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        body = await reader.readexactly(int(next(
            line.split(b":", 1)[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:"))))
        seen.append(head + body)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(gateway, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    gateway_config = channels_module.parse_gateway(f"http://127.0.0.1:{port}/api/v1/external-agent-gateway")
    channels = SandboxChannels("sbx5", database=False, outbound=[], root=root, database_address=None,
                               package_hosts=[], model_token="tok-123", model_gateway=gateway_config)
    await channels.open()
    sock = os.path.join(channels.path, "models.sock")
    try:
        body = b'{"model":"gpt-x","messages":[]}'
        reader, writer = await asyncio.open_unix_connection(sock)
        writer.write(b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:4000\r\n"
                     b"Authorization: Bearer sk-the-apps-own\r\nContent-Type: application/json\r\n"
                     b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        await writer.drain()
        answer = await asyncio.wait_for(reader.read(), 5)
        assert answer.startswith(b"HTTP/1.1 200")
        sent = seen[-1]
        assert sent.startswith(b"POST /api/v1/external-agent-gateway/openai/v1/chat/completions HTTP/1.1\r\n")
        assert b"Authorization: Bearer tok-123\r\n" in sent and b"sk-the-apps-own" not in sent
        assert sent.endswith(body)
        # Anything but a model call is refused here, before the gateway.
        refused = await _proxy(sock, b"GET /api/v1/workspaces HTTP/1.1\r\nHost: x\r\n\r\n")
        assert refused.startswith(b"HTTP/1.1 403") and len(seen) == 1
    finally:
        await channels.close()
        server.close()
    # A token on a runner without a gateway is refused, not silently left without models.
    with pytest.raises(ChannelError) as refused:
        SandboxChannels("sbx6", database=False, outbound=[], root=root, database_address=None, package_hosts=[],
                        model_token="tok")
    assert refused.value.code == "channels_not_configured"
    # Without a token there is no model channel at all.
    plain = SandboxChannels("sbx7", database=False, outbound=[], root=root, database_address=None, package_hosts=[],
                            model_gateway=gateway_config)
    await plain.open()
    try:
        assert not os.path.exists(os.path.join(plain.path, "models.sock"))
    finally:
        await plain.close()


@pytest.mark.asyncio
async def test_a_root_too_long_for_socket_paths_is_refused():
    channels = SandboxChannels("sbx5", database=False, outbound=[], root="/" + "r" * 120,
                               database_address=None, package_hosts=[])
    with pytest.raises(ChannelError, match="too long"):
        await channels.open()


def test_the_runner_builds_channels_from_its_own_configuration(monkeypatch, root):
    monkeypatch.setattr(sandbox_app_config, "CHANNEL_ROOT", root)
    monkeypatch.setattr(sandbox_app_config, "CHANNEL_DATABASE", "")
    with pytest.raises(InvalidRequest) as refused:
        SkillRunner._channels_for("sbx6", ChannelSpec(database=True))
    assert refused.value.code == "channels_not_configured"
    monkeypatch.setattr(sandbox_app_config, "CHANNEL_DATABASE", "wsdata.internal:25060")
    built = SkillRunner._channels_for("sbx6", ChannelSpec(database=True, outbound=["a.com"]))
    assert built._database_address == ("wsdata.internal", 25060)  # where it goes is the runner's, not the request's
    assert SkillRunner._channels_for("sbx6", None) is None
    # The same request is the same sandbox; other channels are another one (idempotency).
    assert _channel_identity(ChannelSpec(database=True, outbound=["a.com"])) == built.identity()
    assert _channel_identity(ChannelSpec(database=True, outbound=["b.com"])) != built.identity()


def test_the_platform_and_the_runner_agree_on_which_domains_may_be_declared():
    # Two copies of one rule (the runner is deployed apart): they must never disagree.
    from packages.core.workspace_service.spec import normalize_domain as platform_rule

    for raw in ("api.stripe.com", "*.feishu.cn", "A.B.co", "10.0.0.1", "localhost", "db.internal",
                "x.local", "a.*.com", "x.com:443", "http://x.com", "", "*", "xn--fiqs8s.cn", "a" * 64 + ".com"):
        outcomes = []
        for rule in (platform_rule, normalize_domain):
            try:
                outcomes.append(rule(raw))
            except ValueError:
                outcomes.append("refused")
        assert outcomes[0] == outcomes[1], raw
