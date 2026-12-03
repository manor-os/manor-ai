"""File an account's earlier produced files into their Knowledge homes.

What it does and what it leaves alone: ``packages/core/services/knowledge_refile.py``.
One account at a time; a dry run unless told otherwise.

Usage
-----
    # Dry run: print what would move where, write nothing
    PYTHONPATH=. python scripts/knowledge_refile.py --entity 01J...

    # Do it (prints the batch id to undo it by)
    PYTHONPATH=. python scripts/knowledge_refile.py --entity 01J... --apply

    # Put back what a run moved
    PYTHONPATH=. python scripts/knowledge_refile.py --entity 01J... --undo 01K...
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))


def _report(plan) -> None:
    print(json.dumps(plan.summary(), ensure_ascii=False, indent=2))
    print("\nFolders that move:")
    for move in plan.moves:
        if move.kind == "folder":
            print(f"  {move.name}  ->  {move.where}  ({move.files} files)")
    print("\nFolders that stay:")
    for kept in plan.kept:
        print(f"  {kept.name}: {kept.reason} ({kept.files} files)")
    places: dict[str, int] = {}
    for move in plan.moves:
        if move.kind == "document":
            places[move.where] = places.get(move.where, 0) + 1
    print("\nFiles in no folder that move:")
    for where, count in sorted(places.items(), key=lambda item: -item[1]):
        print(f"  {count}  ->  {where}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--entity", required=True, help="The account (entity id).")
    parser.add_argument("--apply", action="store_true", help="Move things. Without it nothing is written.")
    parser.add_argument("--undo", metavar="BATCH", help="Put back what the run with this batch id moved.")
    parser.add_argument("--actor", help="The user id recorded on the audit entry.")
    args = parser.parse_args()

    from packages.core.database import async_session
    from packages.core.services.knowledge_refile import apply_refile, plan_refile, undo_refile

    async with async_session() as db:
        if args.undo:
            restored = await undo_refile(db, args.entity, args.undo, actor_user_id=args.actor)
            await db.commit()
            print(json.dumps(restored, indent=2))
            return 0
        plan = await plan_refile(db, args.entity)
        _report(plan)
        if not args.apply:
            print("\nDry run: nothing was written. Add --apply to do it.")
            return 0
        record = await apply_refile(db, plan, actor_user_id=args.actor)
        await db.commit()
        print(f"\nDone. Batch {record['batch']}: {len(record['folders'])} folders and {len(record['documents'])} files "
              f"moved, {len(record['created'])} folders made, {len(record['skipped'])} skipped.")
        for skipped in record["skipped"]:
            print(f"  skipped {skipped['name']}: {skipped['why']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
