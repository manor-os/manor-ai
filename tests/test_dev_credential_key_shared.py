"""Local runs without Vault share one credential key across processes.

With the documented local setup (``./scripts/dev.sh api`` and ``worker``) there
is no ``VAULT_TOKEN`` and no ``DEV_CREDENTIAL_KEY``. Each process used to make
its own random key, so a secret saved through the API could not be read by the
worker or by the API after a restart (``context mismatch``).

Runs each side in a clean subprocess; needs no database, Redis or Docker.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.oss_smoke

REPO_ROOT = Path(__file__).resolve().parents[1]

_ENCRYPT = """
from packages.core.credentials.audit import NullAuditSink
from packages.core.credentials.factory import build_key_provider
kp = build_key_provider(audit_sink=NullAuditSink())
print(kp.backend + " " + kp.encrypt(b"sk-local-test", {"row": "1"}))
"""

_DECRYPT = """
import sys
from packages.core.credentials.audit import NullAuditSink
from packages.core.credentials.base import Requester
from packages.core.credentials.factory import build_key_provider
kp = build_key_provider(audit_sink=NullAuditSink())
print(kp.decrypt(sys.argv[1], {"row": "1"}, reason="test", requester=Requester(kind="system", id="test")).decode())
"""


def _run(code: str, env: dict, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", code, *args], cwd=REPO_ROOT, env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-1]


def test_secret_saved_by_one_local_process_is_readable_by_another(tmp_path: Path) -> None:
    key_file = tmp_path / "secrets" / "dev_credential.key"
    env = {
        k: v for k, v in os.environ.items()
        if k not in {"VAULT_TOKEN", "DEV_CREDENTIAL_KEY", "CREDENTIAL_BACKEND", "DEPLOYMENT_MODE"}
    }
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["MANOR_DEV_CREDENTIAL_KEY_FILE"] = str(key_file)

    backend, ref = _run(_ENCRYPT, env).split(" ", 1)
    assert backend == "dev_fernet"

    # A second process (the worker, or the API after a restart) reads it back.
    assert _run(_DECRYPT, env, ref) == "sk-local-test"
    assert (key_file.stat().st_mode & 0o777) == 0o600
