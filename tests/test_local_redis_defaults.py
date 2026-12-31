"""Guard: with REDIS_URL unset, every component uses the same local Redis.

``./scripts/dev.sh infra`` publishes Redis on localhost:6389 and
``Settings.REDIS_URL`` defaults to it, so the API connects. The Celery worker
and the deep health check used to fall back to localhost:6379, so
``./scripts/dev.sh worker`` could not reach Redis after the documented setup
and no background job ran.

Runs the imports in a clean subprocess; needs no Redis, database or Docker.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

_PROBE = """
import inspect, json
from packages.core.config import Settings
import packages.core.celery_app as celery_app
import apps.api.routers.health as health
print(json.dumps({
    "settings": Settings.REDIS_URL,
    "broker": celery_app.CELERY_BROKER_URL,
    "backend": celery_app.CELERY_RESULT_BACKEND,
    "health_src": inspect.getsource(health),
}))
"""


@pytest.mark.oss_smoke
def test_redis_fallbacks_match_settings_default():
    env = {k: v for k, v in os.environ.items() if k not in {"REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND"}}
    env["PYTHONPATH"] = str(REPO_ROOT)
    out = subprocess.run(
        [sys.executable, "-c", _PROBE], cwd=REPO_ROOT, env=env,
        capture_output=True, text=True, timeout=120, check=True,
    ).stdout.strip().splitlines()[-1]
    data = json.loads(out)

    expected = urlsplit(data["settings"]).netloc
    assert expected == "localhost:6389"  # the port ./scripts/dev.sh infra publishes
    assert urlsplit(data["broker"]).netloc == expected
    assert urlsplit(data["backend"]).netloc == expected
    assert '"redis://localhost:6379/0"' not in data["health_src"]
