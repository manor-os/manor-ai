#!/usr/bin/env python3
"""Scrub team-invite and portal secrets stored in plaintext before they were hashed.

Run once per environment after deploying hashed invite/portal tokens:

    uv run python scripts/scrub_legacy_access_tokens.py          # dry run: counts and row ids
    uv run python scripts/scrub_legacy_access_tokens.py --apply  # rewrite, then re-count

Idempotent. Never prints token values. Exit code 0 when nothing is left to
scrub after --apply (or on a dry run), 2 when something remains.
See packages/core/services/legacy_token_scrub.py for what changes.
"""
from __future__ import annotations

import argparse
import asyncio

from packages.core.database import async_session
from packages.core.services.legacy_token_scrub import scrub_legacy_access_tokens


def _print(label: str, report, *, show_ids: bool) -> None:
    counts = " ".join(f"{key}={value}" for key, value in report.counts().items())
    print(f"{label}: {counts}")
    if show_ids:
        for name, ids in (
            ("staff", report.staff_ids),
            ("notification", report.notification_ids),
            ("client", report.client_ids),
        ):
            for row_id in ids:
                print(f"  would scrub {name} {row_id}")


async def _run(*, apply: bool, show_ids: bool) -> int:
    async with async_session() as db:
        found = await scrub_legacy_access_tokens(db, apply=apply)
        _print("applied" if apply else "dry_run", found, show_ids=show_ids and not apply)
        if not apply:
            print("dry_run=true; rerun with --apply to write")
            return 0
        await db.commit()
    async with async_session() as db:
        remaining = await scrub_legacy_access_tokens(db, apply=False)
        _print("remaining", remaining, show_ids=False)
        return 0 if not any(remaining.counts().values()) else 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument("--quiet", action="store_true", help="dry run prints counts only, no row ids")
    args = parser.parse_args()
    return asyncio.run(_run(apply=args.apply, show_ids=not args.quiet))


if __name__ == "__main__":
    raise SystemExit(main())
