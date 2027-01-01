"""Tests for Makefile virtualenv PATH precedence."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest


def _write_stub(path: Path, output: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _setup_repo(tmp_path: Path) -> Path:
    repo_root = Path(__file__).resolve().parent.parent
    shutil.copy2(repo_root / "Makefile", tmp_path / "Makefile")
    _write_stub(tmp_path / ".venv" / "bin" / "python3", "venv-python3")
    _write_stub(tmp_path / ".venv" / "bin" / "ruff", "venv-ruff")
    return tmp_path


@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_make_format_uses_unactivated_venv(tmp_path: Path) -> None:
    work = _setup_repo(tmp_path)
    env = {"PATH": "/usr/bin:/bin"}
    res = subprocess.run(["make", "format"], cwd=work, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "venv-ruff" in res.stdout


@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_make_db_init_uses_unactivated_venv(tmp_path: Path) -> None:
    work = _setup_repo(tmp_path)
    env = {"PATH": "/usr/bin:/bin"}
    res = subprocess.run(["make", "db-init"], cwd=work, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "venv-python3" in res.stdout


@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_activated_virtualenv_stays_first(tmp_path: Path) -> None:
    work = _setup_repo(tmp_path)
    active = work / "active"
    _write_stub(active / "bin" / "ruff", "active-ruff")
    env = {
        **{k: v for k, v in os.environ.items() if k in ("HOME", "TMPDIR")},
        "VIRTUAL_ENV": str(active),
        "PATH": f"{active / 'bin'}:/usr/bin:/bin",
    }
    res = subprocess.run(["make", "format"], cwd=work, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "active-ruff" in res.stdout
    assert "venv-ruff" not in res.stdout
