"""Independent code servers on a sandbox machine (sandbox-service/sandbox/servers.py), with a scripted Docker CLI.

When the script is asked to start manor-shim, it opens a real HTTP responder on
the server's inbound socket, standing in for the shim and the server process,
so health checks and requests go over a real socket.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

SANDBOX_SERVICE_ROOT = Path(__file__).resolve().parents[1] / "sandbox-service"
sys.path.insert(0, str(SANDBOX_SERVICE_ROOT))

from sandbox.servers import Server, ServerError, Servers, ServerSettings, _http  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture
def root():
    path = tempfile.mkdtemp(prefix="msv", dir="/tmp")  # socket paths stay short
    yield path
    shutil.rmtree(path, ignore_errors=True)


async def _responder(path: str, seen: list):
    async def answer(reader, writer):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = await reader.read(1024)
            if not chunk:
                break
            head += chunk
        seen.append(head.decode("latin-1"))
        body = b'{"ok": true}'
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-App: yes\r\nConnection: close\r\n"
                     b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    return await asyncio.start_unix_server(answer, path=path)


class ScriptedDocker:
    def __init__(self, *, user: str = "", healthy: bool = True, image_present: bool = True, cp_ok: bool = True):
        self.calls: list[list[str]] = []
        self.user, self.healthy, self.image_present, self.cp_ok = user, healthy, image_present, cp_ok
        self.seen: list[str] = []
        self.responders: list = []
        self.servers: Servers | None = None

    async def __call__(self, args, *, timeout):
        self.calls.append(list(args))
        if args[:3] == ["docker", "image", "inspect"] and "--format" in args:
            return 0, (self.user + "\n").encode(), b""
        if args[:3] == ["docker", "image", "inspect"]:
            return (0 if self.image_present else 1), b"", b""
        if args[:2] == ["docker", "cp"]:
            if self.cp_ok:
                Path(args[3]).write_bytes(b"\x7fELF shim")
            return (0 if self.cp_ok else 1), b"", b""
        if args[:3] == ["docker", "exec", "-d"] and self.healthy:
            server = next(s for s in self.servers._servers.values() if s.container == args[3])
            self.responders.append(await _responder(server.inbound_path, self.seen))
        if args[:2] == ["docker", "inspect"]:
            return 0, b"true\n", b""
        if args[:2] == ["docker", "logs"]:
            return 0, b"Error: listen EADDRINUSE\n", b""
        return 0, b"", b""

    def first(self, *words):
        return next(call for call in self.calls if all(word in call for word in words))

    def close(self):
        for responder in self.responders:
            responder.close()


def _servers(root, docker, **overrides):
    servers = Servers(ServerSettings(shim_image="manor-sandbox-builder:test", channel_root=root,
                                     start_timeout_seconds=2, **overrides), docker=docker)
    docker.servers = servers
    return servers


async def test_a_server_runs_any_image_with_no_network_no_root_and_only_its_channels(root):
    docker = ScriptedDocker(user="")  # the image would run as root
    servers = _servers(root, docker)
    try:
        server = await servers.start("srv-00001", image="manor-servers/e/w:b1", port=3000, env={"API_MODE": "live"},
                                     outbound=["api.stripe.com"])
        assert server.view()["status"] == "running"
        run = docker.first("docker", "run")
        for flag, value in (("--network", "none"), ("--cap-drop", "ALL"), ("--user", "65534:65534"),
                            ("--pids-limit", "512")):
            assert run[run.index(flag) + 1] == value, flag
        assert "--read-only" in run and "PORT=3000" in run and "API_MODE=live" in run
        assert "HTTPS_PROXY=http://127.0.0.1:3128" in run and "NODE_USE_ENV_PROXY=1" in run
        mounts = [run[i + 1] for i, arg in enumerate(run) if arg == "--mount"]
        assert any(m.endswith("dst=/run/manor,readonly") for m in mounts)  # its channels, read-only
        assert any("dst=/run/manor-in" in m and "readonly" not in m for m in mounts)  # where its inbound socket goes
        assert any(m.endswith("dst=/opt/manor,readonly") for m in mounts)  # manor-shim, from its image, read-only
        # The shim came out of its image once.
        assert sum(1 for call in docker.calls if call[:2] == ["docker", "cp"]) == 1

        # A request passes in and the answer comes back as the server gave it.
        status, headers, chunks = await servers.request("srv-00001", "POST", "/orders?x=1",
                                                        {"Content-Type": "application/json", "Host": "evil",
                                                         "Transfer-Encoding": "chunked"}, b'{"a":1}')
        body = b"".join([chunk async for chunk in chunks])
        assert (status, body, ("X-App", "yes") in headers) == (200, b'{"ok": true}', True)
        request = docker.seen[-1]
        assert request.startswith("POST /orders?x=1 HTTP/1.0") and "Host: server" in request
        assert "evil" not in request and "chunked" not in request and "Content-Length: 7" in request

        # The same image again is the running server; a stop puts it to sleep and requests wait for a start.
        assert (await servers.start("srv-00001", image="manor-servers/e/w:b1", port=3000)) is server
        await servers.stop("srv-00001")
        with pytest.raises(ServerError) as asleep:
            await servers.request("srv-00001", "GET", "/", {}, b"")
        assert (asleep.value.code, asleep.value.status_code) == ("server_asleep", 409)
    finally:
        docker.close()
        await servers.close()


async def test_an_image_with_its_own_user_keeps_it_and_reserved_names_stay_manors(root):
    docker = ScriptedDocker(user="node")
    servers = _servers(root, docker)
    try:
        await servers.start("srv-00002", image="manor-servers/e/w:b2")
        assert "--user" not in docker.first("docker", "run")
        for name in ("PORT", "HTTPS_PROXY", "MANOR_INBOUND", "bad-name"):
            with pytest.raises(ServerError) as refused:
                await servers.start("srv-00003", image="manor-servers/e/w:b2", env={name: "x"})
            assert refused.value.code == "bad_env"
        with pytest.raises(ServerError) as refused:
            await servers.start("srv-00003", image="Not An Image")
        assert refused.value.code == "bad_image"
    finally:
        docker.close()
        await servers.close()


async def test_a_server_that_never_answers_says_why_and_leaves_nothing(root):
    docker = ScriptedDocker(healthy=False)
    servers = _servers(root, docker)
    with pytest.raises(ServerError) as failed:
        await servers.start("srv-00004", image="manor-servers/e/w:b4", port=8080)
    assert failed.value.code == "server_unhealthy" and "PORT" in str(failed.value)
    assert "EADDRINUSE" in failed.value.log  # the end of its own output explains it
    assert servers.get("srv-00004").view()["status"] == "failed"
    assert docker.calls[-1][:3] == ["docker", "rm", "-f"] or any(c[:3] == ["docker", "rm", "-f"] for c in docker.calls[-3:])
    assert [entry for entry in os.listdir(root) if entry != ".shim"] == []  # channels and inbound dir gone
    await servers.close()


async def test_idle_servers_sleep_and_old_images_go_unless_running(root):
    docker = ScriptedDocker(user="node")
    servers = _servers(root, docker, idle_seconds=0, image_keep=1)
    try:
        await servers.start("srv-00005", image="manor-servers/e/w:old")
        await servers.start("srv-00006", image="manor-servers/e/w:new")
        # Two images, room for one: the older is kept while it runs.
        assert not any(call[:3] == ["docker", "image", "rm"] for call in docker.calls)
        await asyncio.sleep(0.01)
        assert sorted(await servers.reap_idle()) == ["srv-00005", "srv-00006"]
        assert servers.get("srv-00005").status == "stopped"
        await servers.start("srv-00006", image="manor-servers/e/w:new")
        assert ["docker", "image", "rm", "manor-servers/e/w:old"] in docker.calls
    finally:
        docker.close()
        await servers.close()


async def test_running_time_is_counted_per_server_and_collected_once(root, monkeypatch):
    from sandbox import servers as module

    clock = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    docker = ScriptedDocker(user="node")
    servers = _servers(root, docker)
    try:
        await servers.start("srv-00010", image="manor-servers/e/w:t1")
        clock[0] += 120  # ran two minutes, then slept
        await servers.stop("srv-00010")
        clock[0] += 3600  # asleep: not counted
        await servers.start("srv-00010", image="manor-servers/e/w:t1")
        await servers.start("srv-00011", image="manor-servers/e/w:t2")
        clock[0] += 30
        # Running servers count up to now; a collection hands the seconds over and counting starts again.
        assert servers.collect_usage() == {"srv-00010": 150.0, "srv-00011": 30.0}
        assert servers.collect_usage() == {}
        clock[0] += 10
        assert servers.collect_usage() == {"srv-00010": 10.0, "srv-00011": 10.0}
    finally:
        docker.close()
        await servers.close()


async def test_a_machine_that_cannot_get_the_shim_refuses_servers(root):
    servers = _servers(root, ScriptedDocker(cp_ok=False))
    with pytest.raises(ServerError) as refused:
        await servers.start("srv-00007", image="manor-servers/e/w:b7")
    assert (refused.value.code, refused.value.status_code) == ("shim_unavailable", 503)
    await servers.close()


async def test_requests_go_over_http_1_0_so_answers_need_no_dechunking(root):
    seen: list[str] = []
    path = os.path.join(root, "s.sock")
    responder = await _responder(path, seen)
    try:
        status, headers, _ = await _http(path, "GET", "/health", {"Connection": "keep-alive"}, b"", timeout=5)
        assert status == 200 and seen[0].startswith("GET /health HTTP/1.0") and "keep-alive" not in seen[0]
    finally:
        responder.close()


async def test_a_one_off_command_runs_with_a_servers_isolation_and_leaves_nothing(root):
    docker = ScriptedDocker(user="")
    servers = _servers(root, docker)
    result = await servers.run_once("run-000001", image="manor-servers/e/w:b8", command="npx prisma migrate deploy",
                                    env={"DATABASE_URL": "postgresql://u:p@127.0.0.1:5432/db"}, database=False)
    assert result["exit_code"] == 0
    assert set(servers.collect_usage()) == {"run-000001"}  # its running time is billed like a server's
    run = docker.first("docker", "run", "--entrypoint")
    assert "-d" not in run and run[run.index("--network") + 1] == "none" and "--read-only" in run
    assert run[run.index("--user") + 1] == "65534:65534"
    # The command line travels in the environment, never pasted into the shell's text.
    assert "MANOR_COMMAND=npx prisma migrate deploy" in run
    assert run[-1] == '/opt/manor/manor-shim & sleep 0.3; sh -c "$MANOR_COMMAND"'
    assert docker.calls[-1][:4] == ["docker", "rm", "-f", "-v"]
    assert [entry for entry in os.listdir(root) if entry != ".shim"] == []
    for bad in ({"command": "  "}, {"command": "x", "env": {"MANOR_COMMAND": "y"}}):
        with pytest.raises(ServerError):
            await servers.run_once("run-000002", image="manor-servers/e/w:b8", **{"command": "ok", **bad})
    await servers.close()


def test_model_sdks_point_at_the_model_channel_unless_the_server_set_its_own_key():
    from sandbox.servers import with_model_env

    env = with_model_env({"GREETING": "hi"})
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:4000/openai/v1"
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000/anthropic"
    assert env["OPENAI_API_KEY"] == env["ANTHROPIC_API_KEY"] == "manor-model-channel"
    direct = with_model_env({"OPENAI_API_KEY": "sk-own"})
    assert direct["OPENAI_API_KEY"] == "sk-own" and "OPENAI_BASE_URL" not in direct
    assert direct["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:4000")
