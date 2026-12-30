from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.oss_smoke


@pytest.fixture
def checker_module():
    path = Path(__file__).parents[1] / "scripts" / "check_migration_graph.py"
    spec = importlib.util.spec_from_file_location("check_migration_graph", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeScript:
    """Stands in for alembic's ScriptDirectory; the graph comes from the test."""

    def __init__(self, heads=None, error=None):
        self._heads = heads if heads is not None else []
        self._error = error

    def get_heads(self):
        if self._error is not None:
            raise self._error
        return self._heads


def install_script_directory(monkeypatch: pytest.MonkeyPatch, checker_module, script: FakeScript):
    class FakeScriptDirectory:
        @staticmethod
        def from_config(_config):
            return script

    monkeypatch.setattr(checker_module, "ScriptDirectory", FakeScriptDirectory)


def test_single_head_passes_and_prints_the_head(
    checker_module,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
):
    install_script_directory(monkeypatch, checker_module, FakeScript(heads=["abc123"]))

    checker_module.main()

    assert "Alembic migration graph OK: head=abc123" in capsys.readouterr().out


def test_two_heads_exit_with_the_expected_message(
    checker_module,
    monkeypatch: pytest.MonkeyPatch,
):
    install_script_directory(monkeypatch, checker_module, FakeScript(heads=["a", "b"]))

    with pytest.raises(SystemExit) as exit_info:
        checker_module.main()

    assert "Expected one Alembic head" in str(exit_info.value)


def test_no_head_exits_with_the_expected_message(
    checker_module,
    monkeypatch: pytest.MonkeyPatch,
):
    install_script_directory(monkeypatch, checker_module, FakeScript(heads=[]))

    with pytest.raises(SystemExit) as exit_info:
        checker_module.main()

    assert "Expected one Alembic head" in str(exit_info.value)


def test_missing_parent_revision_names_the_revision(
    checker_module,
    monkeypatch: pytest.MonkeyPatch,
):
    install_script_directory(monkeypatch, checker_module, FakeScript(error=KeyError("deadbeef")))

    with pytest.raises(SystemExit) as exit_info:
        checker_module.main()

    assert "'deadbeef'" in str(exit_info.value)


def test_missing_parent_revision_without_arguments_is_unknown(
    checker_module,
    monkeypatch: pytest.MonkeyPatch,
):
    install_script_directory(monkeypatch, checker_module, FakeScript(error=KeyError()))

    with pytest.raises(SystemExit) as exit_info:
        checker_module.main()

    assert "<unknown>" in str(exit_info.value)


def test_repository_migration_graph_has_exactly_one_head(checker_module, capsys):
    checker_module.main()

    assert "Alembic migration graph OK: head=" in capsys.readouterr().out
