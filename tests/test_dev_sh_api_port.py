"""`./scripts/dev.sh api` must say which port is taken instead of a bare errno.

With --reload, uvicorn reports a busy port only as
"[Errno 98] Address already in use". The script checks the port first, names
it, and points at safe next steps. It never stops another process and never
picks a different port on its own.
"""

from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.oss_smoke,
    pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required"),
]

ROOT = Path(__file__).resolve().parents[1]
DEV_SH = ROOT / "scripts" / "dev.sh"


def _setup(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "scripts").mkdir()
    shutil.copy(DEV_SH, tmp_path / "scripts" / "dev.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # A stand-in uvicorn: records its arguments instead of starting the API.
    uvicorn = bin_dir / "uvicorn"
    uvicorn.write_text('#!/bin/sh\necho "uvicorn-called $@"\n')
    uvicorn.chmod(uvicorn.stat().st_mode | stat.S_IEXEC)
    (bin_dir / "python3").symlink_to(sys.executable)
    path = f"{bin_dir}:{os.path.dirname(shutil.which('bash'))}:/usr/bin:/bin"
    return {"PATH": path, "HOME": str(tmp_path)}


def _run(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "scripts/dev.sh", "api"],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


def _listen(port: int) -> socket.socket:
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.listen()
    return s


def test_default_port_is_still_8000(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    try:
        holder = _listen(8000)
    except OSError:
        pytest.skip("port 8000 is busy on this machine")
    holder.close()
    result = _run(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert "uvicorn-called apps.api.main:app --reload --host 0.0.0.0 --port 8000" in result.stdout


def test_busy_port_names_the_port_and_does_not_start(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    port = _free_port()
    env["MANOR_API_PORT"] = str(port)
    holder = _listen(port)
    try:
        result = _run(tmp_path, env)
        # The other program still owns the port: nothing was stopped.
        with pytest.raises(OSError):
            _listen(port).close()
    finally:
        holder.close()
    assert result.returncode == 1
    assert "uvicorn-called" not in result.stdout
    assert f"Port {port} is already in use" in result.stderr
    assert f"lsof -i :{port}" in result.stderr
    assert "MANOR_API_PORT=<port>" in result.stderr
    assert "VITE_API_TARGET" in result.stderr


def test_custom_port_is_passed_to_uvicorn(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    port = _free_port()
    env["MANOR_API_PORT"] = str(port)
    result = _run(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert f"--port {port}" in result.stdout


def test_starts_once_the_port_is_released(tmp_path: Path) -> None:
    env = _setup(tmp_path)
    port = _free_port()
    env["MANOR_API_PORT"] = str(port)
    holder = _listen(port)
    try:
        assert _run(tmp_path, env).returncode == 1
    finally:
        holder.close()
    result = _run(tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert f"--port {port}" in result.stdout
