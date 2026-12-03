# Tool-finding eval

Does `search_tools` put the right capability in front of the model? Each case is a
request a person might type, the English queries a model would search with
(`search_tools` takes English keywords), and the capabilities that answer it.

```bash
PYTHONPATH=. uv run python evals/tool_finding/run.py --show-misses
PYTHONPATH=. uv run python evals/tool_finding/run.py --cases evals/tool_finding/holdout.yaml
```

It ranks with the production ranker (`capability_ranker`) over the catalog
`search_tools` lists in a Manor chat. No model call, no network, about a second.
A query hits when an `expect` id is in the top 5 and no `avoid` id ranks above it;
a provider and its `mcp_<provider>` Skill count as the same integration.

- `cases.yaml`: the working set. Add a case for each search miss you find.
- `holdout.yaml`: written after a round of fixes and never used to tune them. Score
  it, don't tune on it; once it is used for tuning, write a new one.

Results:

| Date | Change | cases.yaml | holdout.yaml |
|---|---|---|---|
| 2026-11-24 | dev (34ba9cc39) | 93/106 (88%), 44/53 cases | 18/20 (90%) |
| 2026-11-24 | brand words kept whole; Chrome/LinkedIn search terms and descriptions | 106/106 (100%), 53/53 | 20/20 (100%) |
| 2026-11-24 | + "calendar" removed from content-ledger metadata; Manor Calendar gets calendar terms; calendar cases `avoid` ledgers | top-1 83%, top-2 88%, top-5 108/108 | top-1 85%, top-2 90%, top-5 20/20 |

dev on the last row's case set scores top-1 71%, top-2 77%, top-5 95/108.

The model usually asks `search_tools` for 1 or 2 results (in 142 live calls in
November, 14 of 21 searches by meaning asked for 1–2), so top-2 is the number
that matters most in practice.

What this does not measure: whether the model decides to search at all, and
which query it writes. That needs a live conversation (see `evals/harness_depth`).
