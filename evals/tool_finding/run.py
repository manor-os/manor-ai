"""Score search_tools ranking against evals/tool_finding/cases.yaml. No model call, no network.

    PYTHONPATH=. uv run python evals/tool_finding/run.py [--manor-in-scope false] [--show-misses]

Ranks each query with the production ranker (capability_ranker) over the catalog
search_tools lists in a Manor chat. A case passes a query when an `expect` id is in
the top 5 and no `avoid` id ranks above it.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from packages.core.ai.runtime.capability_catalog import builtin_capability_catalog
from packages.core.ai.runtime.capability_matcher import candidate_id
from packages.core.ai.runtime.capability_ranker import rank_runtime_capabilities

TOP_K = 5
CASES = Path(__file__).with_name("cases.yaml")


def same_integration(key: str) -> set[str]:
    """A provider and its mcp_<provider> guidance Skill reach one integration."""
    if key.startswith("provider:"):
        return {key, f"skill:mcp_{key.split(':', 1)[1]}"}
    if key.startswith("skill:mcp_"):
        return {key, f"provider:{key.split('skill:mcp_', 1)[1]}"}
    return {key}


def load_cases(path: Path = CASES) -> list[dict]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]


def score(cases: list[dict], catalog: tuple[dict, ...]) -> dict:
    ids = {candidate_id(item) for item in catalog}
    results = []
    for case in cases:
        expect = set().union(*(same_integration(key) for key in case["expect"]))
        avoid = set(case.get("avoid") or ())
        unknown = sorted((set(case["expect"]) | avoid) - ids)
        for query in case["queries"]:
            ranked = [m["id"] for m in rank_runtime_capabilities(
                query=query, candidates=catalog, limit=12,
            ).matches]
            first_hit = next((i for i, key in enumerate(ranked) if key in expect), None)
            avoided_above = [key for key in ranked[: first_hit if first_hit is not None else TOP_K] if key in avoid]
            hit = first_hit is not None and first_hit < TOP_K and not avoided_above
            results.append({
                "case": case["id"], "query": query, "hit": hit,
                "hit_at": {k: first_hit is not None and first_hit < k and not [
                    key for key in ranked[:first_hit] if key in avoid] for k in (1, 2)},
                "rank": None if first_hit is None else first_hit + 1,
                "avoided_above": avoided_above, "top": ranked[:TOP_K], "unknown_ids": unknown,
            })
    hits = sum(r["hit"] for r in results)
    case_ids = [c["id"] for c in cases]
    cases_all_hit = sum(all(r["hit"] for r in results if r["case"] == cid) for cid in case_ids)
    return {"results": results, "queries": len(results), "query_hits": hits,
            "cases": len(case_ids), "case_hits": cases_all_hit}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manor-in-scope", default="true", choices=["true", "false"])
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--show-misses", action="store_true")
    args = parser.parse_args()
    catalog = builtin_capability_catalog(manor_in_scope=args.manor_in_scope == "true")
    report = score(load_cases(args.cases), catalog)
    unknown = sorted({key for r in report["results"] for key in r["unknown_ids"]})
    if unknown:
        print(f"Ids not in this catalog: {unknown}")
    for k in (1, 2):
        n = sum(r["hit_at"][k] for r in report["results"])
        print(f"Top {k}: {n}/{report['queries']} ({n / report['queries']:.0%})")
    print(f"Queries: {report['query_hits']}/{report['queries']} hit top {TOP_K} "
          f"({report['query_hits'] / report['queries']:.0%}); "
          f"cases with every query hitting: {report['case_hits']}/{report['cases']}")
    if args.show_misses:
        for r in report["results"]:
            if not r["hit"]:
                why = f"avoid {r['avoided_above']} ranks first" if r["avoided_above"] else f"rank {r['rank']}"
                print(f"  MISS {r['case']}: {r['query']!r} ({why}) -> {r['top']}")
    sys.exit(0)


if __name__ == "__main__":
    main()
