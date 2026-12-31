"""Makefile recipes must use the project .venv that `uv sync` creates.

The development docs list `make lint` and `make format` after the
documented `uv sync --locked --extra dev` setup. uv does not activate the
.venv, so in a fresh shell bare ``ruff``/``uvicorn``/``python3`` in the
recipes must still resolve to the project environment.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.oss_smoke,
    pytest.mark.skipif(shutil.which("make") is None, reason="make is required"),
]

ROOT = Path(__file__).resolve().parents[1]


def _stub(path: Path, name: str) -> None:
    path.write_text(f'#!/bin/sh\necho {name}-from-venv "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run_make(tmp_path: Path, target: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
    shutil.copy(ROOT / "Makefile", tmp_path / "Makefile")
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    for name in ("python3", "ruff", "uvicorn"):
        _stub(venv_bin / name, name)
    make_dir = os.path.dirname(shutil.which("make"))
    env = {"PATH": f"{make_dir}:/usr/bin:/bin", "HOME": str(tmp_path), **extra_env}
    return subprocess.run(
        ["make", "--no-print-directory", target],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_make_format_uses_unactivated_project_venv(tmp_path: Path) -> None:
    result = _run_make(tmp_path, "format")

    assert result.returncode == 0, result.stderr
    assert "ruff-from-venv format packages/ apps/ tests/" in result.stdout


def test_make_db_init_uses_unactivated_project_venv(tmp_path: Path) -> None:
    result = _run_make(tmp_path, "db-init")

    assert result.returncode == 0, result.stderr
    assert "python3-from-venv scripts/init_db.py" in result.stdout


def test_make_keeps_an_activated_virtualenv_first(tmp_path: Path) -> None:
    active = tmp_path / "active" / "bin"
    active.mkdir(parents=True)
    _stub(active / "ruff", "active-ruff")
    make_dir = os.path.dirname(shutil.which("make"))

    result = _run_make(
        tmp_path,
        "format",
        VIRTUAL_ENV=str(active.parent),
        PATH=f"{active}:{make_dir}:/usr/bin:/bin",
    )

    assert result.returncode == 0, result.stderr
    assert "active-ruff-from-venv format" in result.stdout
