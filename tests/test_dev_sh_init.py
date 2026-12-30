"""`./scripts/dev.sh init` must create the schema before seeding it.

CONTRIBUTING.md and the development docs tell new contributors to run
`./scripts/dev.sh infra` and then `./scripts/dev.sh init` on a fresh
database. scripts/init_db.py only seeds rows into existing tables, so the
init step has to run the Alembic migrations first, as docker/entrypoint.sh
does.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.oss_smoke

ROOT = Path(__file__).resolve().parents[1]
DEV_SH = ROOT / "scripts" / "dev.sh"


def _init_block() -> str:
    match = re.search(r"^\s*init\)\n(.*?)^\s*;;", DEV_SH.read_text(), re.S | re.M)
    assert match, "scripts/dev.sh has no init) case"
    return match.group(1)


def test_dev_sh_init_migrates_before_seeding() -> None:
    commands = [
        line.strip()
        for line in _init_block().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    migrate = [i for i, c in enumerate(commands) if "alembic upgrade heads" in c]
    seed = [i for i, c in enumerate(commands) if "scripts/init_db.py" in c]
    assert migrate, "dev.sh init never runs 'alembic upgrade heads'"
    assert seed, "dev.sh init never runs scripts/init_db.py"
    assert migrate[0] < seed[0], "dev.sh init seeds before the schema exists"
