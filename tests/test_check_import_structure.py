from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.oss_smoke

CLEAN_TS = 'import { value } from "./dep";\n\nexport const answer = value + 1;\n'
VIOLATION_TS = 'const ready = true;\nimport { late } from "./dep";\n\nexport { ready, late };\n'


@pytest.fixture
def checker_module():
    path = Path(__file__).parents[1] / "scripts" / "check_import_structure.py"
    spec = importlib.util.spec_from_file_location("check_import_structure", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def clean_ts_file(tmp_path: Path) -> Path:
    file_path = tmp_path.resolve() / "clean.ts"
    file_path.write_text(CLEAN_TS, encoding="utf-8")
    return file_path


@pytest.fixture
def violating_ts_file(tmp_path: Path) -> Path:
    file_path = tmp_path.resolve() / "violating.ts"
    file_path.write_text(VIOLATION_TS, encoding="utf-8")
    return file_path


def test_no_arguments_scans_search_roots(checker_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    fake_root = tmp_path.resolve()
    monkeypatch.setattr(checker_module, "ROOT", fake_root)

    expected_rel_paths = {
        "apps/web/entry.ts",
        "packages/core/index.tsx",
        "scripts/helper.mjs",
        "tests/sample.js",
    }
    for rel in expected_rel_paths:
        target = fake_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(CLEAN_TS, encoding="utf-8")

    # Outside SEARCH_ROOTS or matching _should_skip — must be ignored.
    outside_root = fake_root / "docs" / "ignored.ts"
    outside_root.parent.mkdir(parents=True, exist_ok=True)
    outside_root.write_text(VIOLATION_TS, encoding="utf-8")

    skipped_in_root = fake_root / "apps" / "node_modules" / "pkg" / "bad.ts"
    skipped_in_root.parent.mkdir(parents=True, exist_ok=True)
    skipped_in_root.write_text(VIOLATION_TS, encoding="utf-8")

    collected = checker_module._collect_files([])
    assert collected is not None
    assert {p.relative_to(fake_root).as_posix() for p in collected} == expected_rel_paths
    assert checker_module.main([]) == 0
    capsys.readouterr()

    late_file = fake_root / "packages" / "core" / "late.ts"
    late_file.write_text(VIOLATION_TS, encoding="utf-8")
    assert checker_module.main([]) == 1
    assert "packages/core/late.ts:2: static import after code:" in capsys.readouterr().out


def test_directory_argument_scans_recursively_with_skip_rules(checker_module, tmp_path: Path, capsys):
    feature_dir = tmp_path.resolve() / "feature"
    clean_file = feature_dir / "clean.ts"
    nested_bad = feature_dir / "nested" / "deep" / "bad.tsx"
    skipped_ext = feature_dir / "nested" / "notes.md"
    skipped_nm = feature_dir / "node_modules" / "dep" / "bad.ts"
    skipped_dist = feature_dir / "dist" / "bundle.js"

    for path, content in [
        (clean_file, CLEAN_TS),
        (nested_bad, VIOLATION_TS),
        (skipped_ext, VIOLATION_TS),
        (skipped_nm, VIOLATION_TS),
        (skipped_dist, VIOLATION_TS),
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    collected = checker_module._collect_files([str(feature_dir)])
    assert collected is not None
    assert set(collected) == {clean_file, nested_bad}

    assert checker_module.main([str(feature_dir)]) == 1
    output = capsys.readouterr().out
    assert f"{nested_bad}:2: static import after code:" in output
    assert "notes.md" not in output
    assert "node_modules" not in output
    assert "dist" not in output


def test_single_file_argument_checked_directly(
    checker_module,
    clean_ts_file: Path,
    violating_ts_file: Path,
    capsys,
):
    assert checker_module._collect_files([str(clean_ts_file)]) == [clean_ts_file]
    assert checker_module.main([str(clean_ts_file)]) == 0
    assert "Import structure check passed." in capsys.readouterr().out

    assert checker_module.main([str(violating_ts_file)]) == 1
    output = capsys.readouterr().out
    assert f"{violating_ts_file}:2: static import after code:" in output


def test_repeated_and_overlapping_paths_are_deduplicated(
    checker_module,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
):
    fake_root = tmp_path.resolve()
    monkeypatch.setattr(checker_module, "ROOT", fake_root)

    sub_dir = fake_root / "packages" / "ui"
    sub_dir.mkdir(parents=True, exist_ok=True)
    bad_file = sub_dir / "widget.ts"
    bad_file.write_text(VIOLATION_TS, encoding="utf-8")

    args = [
        str(bad_file),
        "packages/ui/widget.ts",
        str(sub_dir),
        "packages",
    ]
    assert checker_module._collect_files(args) == [bad_file]
    assert checker_module.main(args) == 1
    output = capsys.readouterr().out
    assert output.count("static import after code:") == 1


def test_missing_path_prints_error_to_stderr_and_returns_two(checker_module, tmp_path: Path, capsys):
    missing_arg = str(tmp_path / "no_such_file.ts")

    assert checker_module.main([missing_arg]) == 2
    captured = capsys.readouterr()
    assert captured.err == f"Path does not exist: {missing_arg}\n"
    assert captured.out == ""


def test_explicitly_named_file_with_skipped_extension_is_checked(checker_module, tmp_path: Path, capsys):
    custom_file = tmp_path.resolve() / "script.txt"
    custom_file.write_text(VIOLATION_TS, encoding="utf-8")

    assert checker_module._collect_files([str(custom_file.parent)]) == []
    assert checker_module._collect_files([str(custom_file)]) == [custom_file]

    assert checker_module.main([str(custom_file)]) == 1
    assert f"{custom_file}:2: static import after code:" in capsys.readouterr().out


def test_path_inside_skip_parts_directory_is_skipped(checker_module, tmp_path: Path):
    nm_file = tmp_path.resolve() / "node_modules" / "pkg" / "index.ts"
    dist_file = tmp_path.resolve() / "dist" / "bundle.ts"
    for path in (nm_file, dist_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(VIOLATION_TS, encoding="utf-8")

    args = [str(nm_file), str(dist_file), str(dist_file.parent)]
    assert checker_module._collect_files(args) == []
    assert checker_module.main(args) == 0


def test_path_outside_repository_reported_without_relative_to_crash(
    checker_module,
    violating_ts_file: Path,
    capsys,
):
    assert not violating_ts_file.is_relative_to(checker_module.ROOT)

    assert checker_module.main([str(violating_ts_file)]) == 1
    output = capsys.readouterr().out
    assert f'{violating_ts_file}:2: static import after code: import {{ late }} from "./dep";' in output


@pytest.mark.parametrize(
    ("target_kind", "expected_code", "expected_stream", "expected_text"),
    [
        ("clean", 0, "stdout", "Import structure check passed."),
        ("violating", 1, "stdout", "Import structure check failed:"),
        ("missing", 2, "stderr", "Path does not exist:"),
    ],
)
def test_cli_exit_codes(
    checker_module,
    clean_ts_file: Path,
    violating_ts_file: Path,
    tmp_path: Path,
    target_kind: str,
    expected_code: int,
    expected_stream: str,
    expected_text: str,
):
    targets = {
        "clean": str(clean_ts_file),
        "violating": str(violating_ts_file),
        "missing": str(tmp_path / "missing_target.ts"),
    }
    result = subprocess.run(
        [sys.executable, str(Path(checker_module.__file__)), targets[target_kind]],
        cwd=Path(checker_module.__file__).parents[1],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == expected_code
    stream_output = result.stdout if expected_stream == "stdout" else result.stderr
    assert expected_text in stream_output
