"""Guard: the local dev worker must consume every declared Celery queue.

``./scripts/dev.sh worker`` runs one Celery process for local development, so
its ``-Q`` list has to cover every queue in ``CeleryQueue``. Otherwise tasks
routed to a missing queue are enqueued but never run (issue #35:
``room_agent.execute`` goes to ``room-agents``, which was not in the list).

This only reads files; it needs no database, Redis or Docker.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from packages.core.queues import CeleryQueue

DEV_SH = Path(__file__).resolve().parents[1] / "scripts" / "dev.sh"


def _dev_sh_queues() -> set[str]:
    text = DEV_SH.read_text(encoding="utf-8")
    matches = re.findall(r"^\s*QUEUES=([^\s#]+)", text, flags=re.MULTILINE)
    assert len(matches) == 1, f"expected one QUEUES= line in {DEV_SH}, found {len(matches)}"
    return {q.strip().strip('"\'') for q in matches[0].strip('"\'').split(",") if q.strip()}


@pytest.mark.oss_smoke
def test_dev_sh_worker_consumes_every_declared_queue():
    queues = _dev_sh_queues()
    missing = sorted(q.value for q in CeleryQueue if q.value not in queues)
    assert not missing, f"scripts/dev.sh QUEUES is missing declared queue(s): {missing}"
