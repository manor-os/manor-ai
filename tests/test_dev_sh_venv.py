"""scripts/dev.sh must use the project .venv that `uv sync` creates."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.oss_smoke

ROOT = Path(__file__).resolve().parents[1]
DEV_SH = ROOT / "scripts" / "dev.sh"


def _stub(path: Path, name: str) -> None:
    path.write_text(f"#!/bin/sh\necho {name}-from-venv \"$@\"\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_dev_sh_api_uses_unactivated_project_venv(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    shutil.copy(DEV_SH, tmp_path / "scripts" / "dev.sh")
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    _stub(venv_bin / "python3", "python3")
    _stub(venv_bin / "uvicorn", "uvicorn")

    env = {"PATH": os.path.dirname(shutil.which("bash")) + ":/usr/bin:/bin", "HOME": str(tmp_path)}
    result = subprocess.run(
        ["bash", "scripts/dev.sh", "api"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "uvicorn-from-venv apps.api.main:app" in result.stdout
