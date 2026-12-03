"""Static contract for the harness depth eval set (evals/harness_depth).

The eval itself calls live models and is run by hand. This keeps the case file
usable: a case that points at a missing fixture pack, or whose must-cover term
appears nowhere in its fixtures, can never pass and would silently skew scores.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

RUNNER_PATH = Path(__file__).resolve().parents[1] / "evals" / "harness_depth" / "run_eval.py"
SPEC = importlib.util.spec_from_file_location("harness_depth_run_eval", RUNNER_PATH)
run_eval = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_eval)

CASES = run_eval.load_cases()


def test_case_ids_are_unique():
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_case_is_well_formed(case):
    assert case["tier"] in {"fixture", "live"}
    assert case["depth"] in {"deep", "short"}
    assert case["lang"] in {"zh", "en"}
    assert case["prompt"].strip()
    assert case.get("key_points"), "the judge needs key points"
    if case["tier"] == "live":
        assert not case.get("pack"), "live cases run against real accounts, not fixtures"
        assert case.get("requires"), "live cases must name the integrations they need"
        return
    assert run_eval.pack_files(case["pack"]), "fixture pack is missing or empty"
    fixtures = run_eval.fixtures_text(case["pack"]).lower()
    for term in case.get("must_cover") or []:
        assert str(term).lower() in fixtures, f"must_cover term {term!r} is not in the fixtures"


def test_coverage_counts_case_insensitive_hits_and_reports_misses():
    result = run_eval.coverage("Met Priya and tom becker.", ["Priya", "Tom Becker", "Ana Ruiz"])
    assert result["hit"] == 2
    assert result["missed"] == ["Ana Ruiz"]
    assert run_eval.coverage("先约小象云 POS 谈", ["小象云POS"])["missed"] == []


def test_route_check_stops_on_a_platform_answer_when_byok_is_expected():
    platform = run_eval.answer_route({"usage": {"model": "anthropic/claude-sonnet-4.6", "byok": False}})
    byok = run_eval.answer_route({"usage": {"model": "anthropic/claude-haiku-5.5", "byok": True}})
    expected = {"expect_model": "anthropic/claude-haiku-5.5", "expect_byok": True}
    assert run_eval.route_mismatch(platform, **expected)
    assert run_eval.route_mismatch(byok, **expected) is None
