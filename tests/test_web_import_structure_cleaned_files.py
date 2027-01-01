"""Keep web files that were cleaned up for issue #20 free of late static imports.

Issue #20 lists 40 static imports placed after other code in ``apps/web/src``.
They are being moved into the import block in small batches. Each file listed
here has been fixed; this test stops it from regressing while the rest of the
repository still fails the full check.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.oss_smoke

ROOT = Path(__file__).parents[1]

CLEANED_FILES = [
    "apps/web/src/components/workflows/WorkflowRunIntervention.tsx",
]


@pytest.fixture(scope="module")
def checker_module():
    path = ROOT / "scripts" / "check_import_structure.py"
    spec = importlib.util.spec_from_file_location("check_import_structure", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("rel_path", CLEANED_FILES)
def test_cleaned_web_file_has_no_late_static_imports(checker_module, rel_path: str):
    path = ROOT / rel_path
    assert path.is_file(), f"{rel_path} is missing"
    assert checker_module._violations(path) == []
