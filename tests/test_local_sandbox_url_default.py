"""Guard: with SANDBOX_SERVICE_URL unset, the backend must not call itself.

``./scripts/dev.sh api`` serves the API on localhost:8000. The settings
fallback for the sandbox service used to be the same address, so a local run
sent sandbox requests to the API: its /health answered 200 and every sandbox
call failed with a bare 404. The fallback must match the host port that
docker-compose.yml publishes for ``manor-sandbox``.

Runs the import in a clean subprocess; needs no database, Redis or Docker.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.oss_smoke
def test_sandbox_url_fallback_is_compose_sandbox_port_not_api_port():
    env = {k: v for k, v in os.environ.items() if k != "SANDBOX_SERVICE_URL"}
    env["PYTHONPATH"] = str(REPO_ROOT)
    out = subprocess.run(
        [sys.executable, "-c", "from packages.core.config import Settings; print(Settings.SANDBOX_SERVICE_URL)"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120, check=True,
    ).stdout.strip().splitlines()[-1]
    fallback = urlsplit(out)

    api_port = re.search(r"--port (\d+)", (REPO_ROOT / "scripts" / "dev.sh").read_text()).group(1)
    assert fallback.port != int(api_port), "sandbox fallback points at the local API"

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    host_ports = {int(p.split(":")[-2]) for p in compose["services"]["manor-sandbox"]["ports"]}
    assert fallback.hostname == "localhost"
    assert fallback.port in host_ports
