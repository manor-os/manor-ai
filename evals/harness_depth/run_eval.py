"""Manor harness depth eval: run cases against a Manor API, then judge them.

Live LLM evaluation, never part of pytest discovery. Each step writes JSON into
one run directory, so steps can be rerun or compared:

    run        upload a case's fixture pack into Knowledge, ask Manor, save answers
    reference  answer the same cases with a strong model that sees the fixtures
    judge      score Manor's answers (and references) against each case's rubric
    report     write report.md; --baseline compares with an earlier run

See README.md for environment variables, costs and how to add cases.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

EVAL_DIR = Path(__file__).resolve().parent
CASES_FILE = EVAL_DIR / "cases.yaml"
FIXTURES_DIR = EVAL_DIR / "fixtures"
RUNS_DIR = EVAL_DIR / "runs"
DEDICATED_ACCOUNT_PREFIX = "harness-eval-"

SCORE_DIMENSIONS = (
    "coverage",
    "own_data_use",
    "cross_check",
    "business_relevance",
    "actionability",
    "length_fit",
)

JUDGE_INSTRUCTIONS = """\
You grade one answer from a business assistant. Be strict and specific.

You get: the user's request; whether the request needs a deep or a short
answer; the key points a strong answer gets right; known pitfalls; and, when
available, the user's own files that the assistant could read and a reference
answer written with full access to those files. The reference is a guide, not
the only correct answer.

Return only a JSON object with these fields:
- "key_points": one item per key point, in order: {"point": str, "met": "yes" | "partial" | "no", "evidence": short quote or reason}
- "pitfalls_hit": the pitfalls (verbatim) that the answer falls into
- "factual_errors": claims that contradict the user's files or invent facts not in them (people, meetings, numbers, history)
- "scores": integers 1-5 for each of
    coverage: handles every item the request covers (every person, meeting, candidate...)
    own_data_use: uses the user's own data (files, calendar, email, CRM) instead of generic advice
    cross_check: connects sources (e.g. a person in the contacts list also in the calendar) and catches conflicts
    business_relevance: ties conclusions to the user's business and goals
    actionability: concrete next steps a person could do today
    length_fit: length matches the request; for a "short" request anything beyond a few sentences scores low,
                for a "deep" request a thin answer scores low
- "summary": two sentences on the main strengths and gaps
"""


# ── helpers ──────────────────────────────────────────────────────────


def load_cases() -> list[dict[str, Any]]:
    data = yaml.safe_load(CASES_FILE.read_text(encoding="utf-8"))
    return list(data["cases"])


def select_cases(cases: list[dict], ids: str | None, tier: str | None) -> list[dict]:
    wanted = {item.strip() for item in (ids or "").split(",") if item.strip()}
    picked = [
        case for case in cases
        if (not wanted or case["id"] in wanted) and (not tier or case["tier"] == tier)
    ]
    missing = wanted - {case["id"] for case in picked}
    if missing:
        sys.exit(f"Unknown case ids or wrong tier: {', '.join(sorted(missing))}")
    return picked


def pack_files(pack: str) -> list[Path]:
    return sorted(path for path in (FIXTURES_DIR / pack).iterdir() if path.is_file())


def fixtures_text(pack: str | None) -> str:
    if not pack:
        return ""
    parts = [f"### File: {path.name}\n\n{path.read_text(encoding='utf-8')}" for path in pack_files(pack)]
    return "\n\n".join(parts)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _match_form(text: str) -> str:
    # Case- and whitespace-insensitive: "小象云 POS" still covers "小象云POS".
    return re.sub(r"\s+", "", str(text or "")).lower()


def answer_route(answer: dict[str, Any]) -> dict[str, Any]:
    usage = answer.get("usage") or {}
    return {key: usage.get(key) for key in ("model", "provider", "byok", "billing_mode")}


def route_mismatch(route: dict[str, Any], *, expect_model: str | None, expect_byok: bool | None) -> str | None:
    if expect_model and route.get("model") != expect_model:
        return f"model {route.get('model')!r}, expected {expect_model!r}"
    if expect_byok is not None and bool(route.get("byok")) != expect_byok:
        return f"byok={route.get('byok')!r}, expected {expect_byok}"
    return None


def judged_text(answer: dict[str, Any]) -> str:
    """The reply as the user saw it: its text plus any cards it showed."""
    text = answer.get("content") or ""
    for card in answer.get("cards") or ():
        rendered = card if isinstance(card, str) else json.dumps(card, ensure_ascii=False)
        text += "\n\n[Card shown to the user]\n" + rendered[:8000]
    return text


def coverage(answer: str, must_cover: list[str]) -> dict[str, Any]:
    haystack = _match_form(answer)
    missed = [item for item in must_cover if _match_form(item) not in haystack]
    total = len(must_cover)
    return {
        "total": total,
        "hit": total - len(missed),
        "missed": missed,
        "ratio": round((total - len(missed)) / total, 3) if total else None,
    }


# ── Manor API ────────────────────────────────────────────────────────


class ManorClient:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout)
        self.http.headers["Authorization"] = f"Bearer {self._token()}"

    def _token(self) -> str:
        token = os.getenv("MANOR_EVAL_TOKEN", "").strip()
        if token:
            return token
        email = os.getenv("MANOR_EVAL_EMAIL", "").strip()
        password = os.getenv("MANOR_EVAL_PASSWORD", "").strip()
        if not (email and password):
            sys.exit("Set MANOR_EVAL_TOKEN, or MANOR_EVAL_EMAIL and MANOR_EVAL_PASSWORD.")
        response = self.http.post("/api/v1/auth/login", json={"email": email, "password": password})
        response.raise_for_status()
        payload = response.json()
        if "access_token" not in payload:
            sys.exit(f"Login did not return a token: {payload}")
        return payload["access_token"]

    def create_folder(self, name: str) -> str:
        response = self.http.post("/api/v1/documents/folders", json={"name": name})
        response.raise_for_status()
        return response.json()["id"]

    def upload(self, folder_id: str, path: Path) -> str:
        with path.open("rb") as handle:
            response = self.http.post(
                "/api/v1/documents/upload",
                params={"folder_id": folder_id},
                files={"file": (path.name, handle)},
            )
        response.raise_for_status()
        return response.json()["id"]

    def clear_conversations(self) -> int:
        """Delete every conversation on the account.

        Manor recalls earlier chats into new turns, so without this a later
        case can answer from an earlier case's reply instead of the files.
        """
        deleted: set[str] = set()
        while True:
            response = self.http.get("/api/v1/chat/conversations", params={"limit": 100})
            response.raise_for_status()
            conversations = response.json()
            if not conversations:
                return len(deleted)
            for conversation in conversations:
                if conversation["id"] in deleted:
                    raise RuntimeError(f"conversation {conversation['id']} is still listed after deletion")
                self.http.delete(f"/api/v1/chat/conversations/{conversation['id']}").raise_for_status()
                deleted.add(conversation["id"])

    def delete_folder(self, folder_id: str) -> None:
        self.http.delete(f"/api/v1/documents/folders/{folder_id}").raise_for_status()

    def wait_healthy(self, seconds: float = 180) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if self.http.get("/health", timeout=5).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(5)

    def with_retry(self, step: Any, attempts: int = 3) -> Any:
        """Run ``step`` again after the API goes away mid-call (e.g. a container restart)."""
        for attempt in range(1, attempts + 1):
            try:
                return step()
            except httpx.TransportError:
                if attempt == attempts:
                    raise
                print(f"  connection lost; waiting for the API (attempt {attempt}/{attempts})", flush=True)
                self.wait_healthy()

    def cards(self, conversation_id: str) -> list[Any]:
        """What the reply showed as cards (render_response_surface), read before the
        conversation is cleared. The reply text alone omits them, so a card answer
        otherwise reads to the judge as no answer."""
        response = self.http.get(f"/api/v1/chat/conversations/{conversation_id}/messages")
        response.raise_for_status()
        cards: list[Any] = []
        for message in response.json():
            if message.get("role") != "assistant":
                continue
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else call
                if function.get("name") != "render_response_surface":
                    continue
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        pass
                cards.append(arguments)
        return cards

    def ask(self, message: str, agent_id: str | None, attempts: int = 3) -> dict[str, Any]:
        data = {"message": message}
        if agent_id:
            data["agent_id"] = agent_id
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                response = self.http.post("/api/v1/chat/message", data=data)
            except httpx.TransportError:
                # The API went away mid-turn (e.g. a container restart): wait and ask again.
                if attempt == attempts:
                    raise
                print(f"  connection lost; waiting for the API (attempt {attempt}/{attempts})", flush=True)
                self.wait_healthy()
                continue
            elapsed = round(time.monotonic() - started, 1)
            response.raise_for_status()
            return {**response.json(), "elapsed_seconds": elapsed, "attempts": attempt}
        raise RuntimeError("unreachable")


# ── OpenAI-compatible model calls (reference and judge) ──────────────


def chat_completion(role: str, messages: list[dict], *, json_output: bool = False) -> str:
    """Call an OpenAI-compatible /chat/completions endpoint.

    EVAL_<ROLE>_BASE_URL / _API_KEY / _MODEL, falling back to EVAL_LLM_*.
    Works with OpenAI, OpenRouter, Vercel AI Gateway and similar gateways.
    """
    prefix = f"EVAL_{role.upper()}_"

    def env(name: str) -> str:
        return (os.getenv(prefix + name) or os.getenv("EVAL_LLM_" + name) or "").strip()

    base_url, api_key, model = env("BASE_URL"), env("API_KEY"), env("MODEL")
    if not (base_url and api_key and model):
        sys.exit(f"Set {prefix}BASE_URL, {prefix}API_KEY and {prefix}MODEL (or EVAL_LLM_*).")
    body: dict[str, Any] = {"model": model, "messages": messages}
    if json_output:
        body["response_format"] = {"type": "json_object"}
    for attempt in range(3):
        response = httpx.post(
            base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
            timeout=600,
        )
        if response.status_code < 500 and response.status_code != 429:
            break
        time.sleep(5 * (attempt + 1))
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"] or ""


def parse_json_object(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("judge returned no JSON object")
    return json.loads(match.group(0))


# ── steps ────────────────────────────────────────────────────────────


def cmd_run(args: argparse.Namespace) -> None:
    cases = select_cases(load_cases(), args.cases, args.tier)
    run_id = args.label or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(args.out) if args.out else RUNS_DIR / run_id
    reset_history = not args.keep_history
    if reset_history and not os.getenv("MANOR_EVAL_EMAIL", "").startswith(DEDICATED_ACCOUNT_PREFIX):
        sys.exit(
            "Each case starts by deleting every conversation on the account, so the runner only "
            f"does that on a dedicated eval account (MANOR_EVAL_EMAIL starting with "
            f"{DEDICATED_ACCOUNT_PREFIX!r}). Pass --keep-history to run without it."
        )
    client = ManorClient(args.base_url, timeout=args.timeout)
    write_json(run_dir / "run.json", {
        "run_id": run_id,
        "base_url": args.base_url,
        "agent_id": args.agent_id,
        "expect_model": args.expect_model,
        "expect_byok": args.expect_byok,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "cases": [case["id"] for case in cases],
    })

    by_pack: dict[str | None, list[dict]] = {}
    for case in cases:
        by_pack.setdefault(case.get("pack"), []).append(case)

    def answered(case: dict) -> bool:
        path = run_dir / "answers" / f"{case['id']}.json"
        return path.exists() and not read_json(path).get("error")

    for pack, pack_cases in by_pack.items():
        pack_cases = [case for case in pack_cases if not answered(case)]
        if not pack_cases:
            continue
        folder_id = None
        if pack:
            folder_id = client.with_retry(lambda: client.create_folder(f"Harness Eval {run_id} {pack}"))
            for path in pack_files(pack):
                client.with_retry(lambda path=path: client.upload(folder_id, path))
            print(f"[{pack}] uploaded {len(pack_files(pack))} files; waiting {args.settle_seconds}s for indexing")
            time.sleep(args.settle_seconds)
        try:
            for case in pack_cases:
                if reset_history:
                    cleared = client.with_retry(client.clear_conversations)
                    print(f"[{case['id']}] cleared {cleared} earlier conversation(s)", flush=True)
                print(f"[{case['id']}] asking Manor ...", flush=True)
                try:
                    result = client.ask(case["prompt"], args.agent_id)
                except httpx.HTTPError as exc:
                    result = {"content": "", "error": f"{type(exc).__name__}: {exc}"}
                if result.get("conversation_id") and not result.get("error"):
                    try:
                        result["cards"] = client.cards(result["conversation_id"])
                    except httpx.HTTPError as exc:
                        print(f"[{case['id']}] could not read cards: {exc}", flush=True)
                write_json(run_dir / "answers" / f"{case['id']}.json", {"case_id": case["id"], **result})
                if result.get("error"):
                    # A provider outage answers every later case with the same error; stop and
                    # rerun later (answered cases are kept, failed ones are asked again).
                    sys.exit(f"[{case['id']}] Manor returned an error; stopping the run: {result['error'][:300]}")
                mismatch = route_mismatch(
                    answer_route(result), expect_model=args.expect_model, expect_byok=args.expect_byok,
                )
                if mismatch:
                    # A wrong route would silently measure a different setup.
                    sys.exit(f"[{case['id']}] answered on the wrong route ({mismatch}); stopping the run.")
        finally:
            if folder_id and not args.keep_fixtures:
                try:
                    client.with_retry(lambda: client.delete_folder(folder_id))
                except httpx.HTTPError as exc:
                    print(f"[{pack}] could not delete fixture folder {folder_id}: {exc}", flush=True)
    print(f"Answers saved in {run_dir}")


def cmd_reference(args: argparse.Namespace) -> None:
    run_dir = Path(args.run_dir)
    cases = select_cases(load_cases(), args.cases, "fixture")
    for case in cases:
        target = run_dir / "references" / f"{case['id']}.json"
        if target.exists() and not args.force:
            continue
        print(f"[{case['id']}] writing reference ...", flush=True)
        system = (
            "You are a senior business advisor working for the user. Today is 2026-11-23. "
            "Below are the user's own files. Answer the request thoroughly when it needs depth "
            "and briefly when it is a simple question. Use only facts from the files or clearly "
            "marked general knowledge; say what is missing.\n\n" + fixtures_text(case.get("pack"))
        )
        content = chat_completion(
            "reference",
            [{"role": "system", "content": system}, {"role": "user", "content": case["prompt"]}],
        )
        write_json(target, {"case_id": case["id"], "content": content})


def judge_one(case: dict, answer: str, reference: str | None) -> dict[str, Any]:
    sections = [
        f"## Request\n{case['prompt']}",
        f"## Expected depth\n{case['depth']}",
        "## Key points\n" + "\n".join(f"- {point}" for point in case.get("key_points") or []),
        "## Pitfalls\n" + "\n".join(f"- {item}" for item in case.get("pitfalls") or []),
    ]
    if case.get("pack"):
        sections.append("## User's files\n" + fixtures_text(case["pack"]))
    if reference:
        sections.append(f"## Reference answer\n{reference}")
    sections.append(f"## Answer to grade\n{answer or '(empty answer)'}")
    raw = chat_completion(
        "judge",
        [{"role": "system", "content": JUDGE_INSTRUCTIONS}, {"role": "user", "content": "\n\n".join(sections)}],
        json_output=True,
    )
    return parse_json_object(raw)


def cmd_judge(args: argparse.Namespace) -> None:
    run_dir = Path(args.run_dir)
    cases = {case["id"]: case for case in load_cases()}
    for answer_path in sorted((run_dir / "answers").glob("*.json")):
        answer = read_json(answer_path)
        case = cases[answer["case_id"]]
        target = run_dir / "judgments" / answer_path.name
        if target.exists() and not args.force:
            continue
        reference_path = run_dir / "references" / answer_path.name
        reference = read_json(reference_path)["content"] if reference_path.exists() else None
        print(f"[{case['id']}] judging ...", flush=True)
        verdict = {"manor": judge_one(case, judged_text(answer), reference)}
        if reference and args.include_reference:
            verdict["reference"] = judge_one(case, reference, None)
        verdict["deterministic"] = {
            "coverage": coverage(judged_text(answer), case.get("must_cover") or []),
            "answer_chars": len(answer.get("content") or ""),
            "tool_calls": len(answer.get("tool_calls_made") or []),
            "distinct_tools": sorted(set(answer.get("tool_calls_made") or [])),
            "rounds": answer.get("rounds"),
            "stop_reason": answer.get("stop_reason"),
            "error": answer.get("error"),
        }
        write_json(target, {"case_id": case["id"], **verdict})


def summarize(judgment: dict, who: str = "manor") -> dict[str, Any]:
    verdict = judgment.get(who) or {}
    points = verdict.get("key_points") or []
    met = sum({"yes": 1.0, "partial": 0.5}.get(str(item.get("met")).lower(), 0.0) for item in points)
    scores = verdict.get("scores") or {}
    values = [scores[name] for name in SCORE_DIMENSIONS if isinstance(scores.get(name), (int, float))]
    return {
        "key_points": f"{met:g}/{len(points)}",
        "key_ratio": met / len(points) if points else None,
        "pitfalls": len(verdict.get("pitfalls_hit") or []),
        "errors": len(verdict.get("factual_errors") or []),
        "score": round(sum(values) / len(values), 2) if values else None,
    }


def cmd_report(args: argparse.Namespace) -> None:
    run_dir = Path(args.run_dir)
    cases = {case["id"]: case for case in load_cases()}
    baseline = Path(args.baseline) if args.baseline else None

    def judgments(directory: Path) -> dict[str, dict]:
        return {path.stem: read_json(path) for path in sorted((directory / "judgments").glob("*.json"))}

    current = judgments(run_dir)
    previous = judgments(baseline) if baseline else {}
    routes: dict[str, int] = {}
    for path in sorted((run_dir / "answers").glob("*.json")):
        route = answer_route(read_json(path))
        label = f"{route['model']} via {route['provider']} (byok={route['byok']})"
        routes[label] = routes.get(label, 0) + 1
    lines = [
        f"# Harness depth eval: {run_dir.name}",
        "",
        "Answered on: " + "; ".join(f"{label} × {count}" for label, count in routes.items()),
        "",
        "Score = mean of the six 1–5 judge dimensions. Key points = met (partial counts 0.5) / total.",
        "",
        "| Case | Depth | Coverage | Key points | Pitfalls | Errors | Score | Ref score | Δ score | Chars | Tools |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    totals: list[float] = []
    for case_id, judgment in current.items():
        case = cases.get(case_id, {})
        mine = summarize(judgment)
        ref = summarize(judgment, "reference") if judgment.get("reference") else {}
        det = judgment.get("deterministic") or {}
        answer_path = run_dir / "answers" / f"{case_id}.json"
        if answer_path.exists():
            # Recompute from the saved answer so a fixed matcher needs no rejudge.
            det["coverage"] = coverage(judged_text(read_json(answer_path)), case.get("must_cover") or [])
        cov = det.get("coverage") or {}
        delta = ""
        if case_id in previous and mine["score"] is not None:
            before = summarize(previous[case_id])["score"]
            if before is not None:
                delta = f"{mine['score'] - before:+.2f}"
        if mine["score"] is not None:
            totals.append(mine["score"])
        cov_text = "" if cov.get("ratio") is None else f"{cov['ratio']:.0%}"
        lines.append(
            f"| {case_id} | {case.get('depth', '')} | "
            f"{cov_text} | {mine['key_points']} | "
            f"{mine['pitfalls']} | {mine['errors']} | {mine['score'] or ''} | {ref.get('score') or ''} | "
            f"{delta} | {det.get('answer_chars', '')} | {det.get('tool_calls', '')} |"
        )
    if totals:
        lines += ["", f"Mean score: {sum(totals) / len(totals):.2f} over {len(totals)} cases."]
    lines += ["", "## Per-case notes", ""]
    for case_id, judgment in current.items():
        summary = (judgment.get("manor") or {}).get("summary") or ""
        missed = ((judgment.get("deterministic") or {}).get("coverage") or {}).get("missed") or []
        lines.append(f"- **{case_id}**: {summary}" + (f" Missed: {', '.join(missed)}." if missed else ""))
    report = run_dir / "report.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {report}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="ask Manor every selected case")
    run.add_argument("--base-url", default=os.getenv("MANOR_EVAL_BASE_URL", "http://localhost:8010"))
    run.add_argument("--cases", help="comma-separated case ids (default: all in the tier)")
    run.add_argument("--tier", choices=["fixture", "live"], default="fixture")
    run.add_argument("--agent-id", help="ask a specific agent instead of Manor chat")
    run.add_argument("--label", help="run directory name (default: UTC timestamp)")
    run.add_argument("--out", help="explicit run directory")
    run.add_argument("--settle-seconds", type=int, default=20, help="wait after uploading fixtures")
    run.add_argument("--timeout", type=float, default=900, help="seconds per Manor request")
    run.add_argument("--keep-fixtures", action="store_true", help="leave the uploaded fixture folder")
    run.add_argument(
        "--keep-history", action="store_true",
        help="do not delete the account's conversations before each case (cases can then recall each other)",
    )
    run.add_argument("--expect-model", help="stop if an answer used another model, e.g. anthropic/claude-haiku-5.5")
    run.add_argument(
        "--expect-byok", type=lambda value: value.lower() in {"1", "true", "yes"}, default=None,
        help="true/false: stop if an answer's BYOK route differs",
    )
    run.set_defaults(func=cmd_run)

    reference = sub.add_parser("reference", help="write reference answers with a strong model")
    reference.add_argument("run_dir")
    reference.add_argument("--cases")
    reference.add_argument("--force", action="store_true")
    reference.set_defaults(func=cmd_reference)

    judge = sub.add_parser("judge", help="score the answers in a run directory")
    judge.add_argument("run_dir")
    judge.add_argument("--include-reference", action="store_true", help="also score the references")
    judge.add_argument("--force", action="store_true")
    judge.set_defaults(func=cmd_judge)

    report = sub.add_parser("report", help="write report.md")
    report.add_argument("run_dir")
    report.add_argument("--baseline", help="earlier run directory to compare with")
    report.set_defaults(func=cmd_report)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
