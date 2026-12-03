"""Merge a memory layer file that outgrew what a prompt carries.

remember asks for this when a write leaves a file over its soft limit. One
model call names the entries that say the same thing and the ones a newer
entry replaced; an entry it does not name is never touched. Nothing moves
between layers or files, and lines that are not entries stay as they are. The
rewrite leaves an audit row holding the text before and after, like any other
memory write.
"""
from __future__ import annotations

import hashlib
import logging
import os
from datetime import UTC, datetime
from uuid import uuid4

from packages.core.memory.entries import dated_bullet, file_entries, oldest_first, without_lines
from packages.core.memory.layers import (
    SOFT_LIMITS, org_memory_path, personal_memory_path, read_layer_text, workspace_memory_path,
)

logger = logging.getLogger(__name__)

# One pass per file in this window, whatever its outcome: a file that cannot
# be merged further must not cost a model call on every write.
TIDY_COOLDOWN_SECONDS = 6 * 3600
# After the write that asked: an extractor batch commits its files at the end.
TIDY_DELAY_SECONDS = 90
# Oldest entries first, as many as one bounded request can read.
_ENTRY_CHARS_PER_PASS = 12_000


def request_memory_tidy(entity_id: str, layer: str, *, workspace_id: str | None = None,
                        user_id: str | None = None) -> None:
    """Queue a tidy pass for one layer file; never fails the write that asked."""
    try:
        from packages.core.tasks.ai_tasks import tidy_memory_layer_task

        tidy_memory_layer_task.apply_async(
            kwargs={"entity_id": entity_id, "layer": layer, "workspace_id": workspace_id, "user_id": user_id},
            countdown=TIDY_DELAY_SECONDS,
        )
    except Exception:
        logger.warning("[memory-tidy] could not queue %s for %s", layer, entity_id, exc_info=True)


def _layer_path(entity_id: str, layer: str, workspace_id: str | None, user_id: str | None) -> str | None:
    if layer == "org":
        return org_memory_path(entity_id)
    if layer == "workspace":
        return workspace_memory_path(entity_id, workspace_id) if workspace_id else None
    if layer in ("profile", "preferences", "private"):
        return personal_memory_path(entity_id, user_id, layer) if user_id else None
    return None


def tidied_text(base: str, chosen: list, decision: dict) -> tuple[str, list[str]]:
    """Apply a tidy decision to the file text; returns it and the entries replaced.

    The decision names changes only, so an entry it does not mention stays as
    it is. A merged entry takes the place and the date of its newest source:
    the file keeps its order and a merge never makes old content look new.
    """
    by_id = {f"e{n}": entry for n, entry in enumerate(chosen)}
    replaced: dict[int, str] = {}
    gone: set[int] = set()
    for item in decision["merged"]:
        sources = [by_id[s] for s in item["sources"]]
        newest = max(sources, key=lambda e: (e.date, e.index))
        replaced[newest.index] = dated_bullet(item["body"], newest.date)
        gone.update(e.index for e in sources if e is not newest)
    dropped = [by_id[item["id"]].text for item in decision["superseded"]]
    gone.update(by_id[item["id"]].index for item in decision["superseded"])
    return without_lines(base, gone, replaced) + "\n", dropped


async def tidy_memory_layer(entity_id: str, layer: str, *, workspace_id: str | None = None,
                            user_id: str | None = None) -> dict:
    """Tidy one layer file if it is still over its limit. Returns what happened."""
    from packages.core.cache import cache
    from packages.core.services.entity_fs import is_fs_enabled

    path = _layer_path(entity_id, layer, workspace_id, user_id) if is_fs_enabled() else None
    if path is None:
        return {"status": "skipped", "reason": "no_file"}
    from packages.core.memory.remember import _editable_text

    base = _editable_text(layer, read_layer_text(path))
    if len(base) <= SOFT_LIMITS[layer]:
        return {"status": "fits"}
    if len(file_entries(base)) < 2:
        return {"status": "skipped", "reason": "nothing_to_merge"}
    key = "memory:tidy:" + hashlib.sha256(path.encode()).hexdigest()
    token = uuid4().hex
    lease = await cache.acquire_lease(key, token, ttl=TIDY_COOLDOWN_SECONDS)
    if lease is not True:
        return {"status": "skipped", "reason": "recent" if lease is False else "rate_limit_unavailable"}
    result = await _tidy(entity_id, layer, path, base, workspace_id=workspace_id, user_id=user_id)
    if result["status"] == "changed":
        # Someone wrote while the model worked; their write asks again.
        await cache.release_lease(key, token)
    logger.info("[memory-tidy] entity=%s layer=%s %s", entity_id, layer, result)
    return result


async def _scope_available(db, *, entity_id: str, layer: str, workspace_id: str | None,
                           user_id: str | None, lock: bool = False) -> bool:
    """A queued maintenance task never grants authority over deleted owners."""
    from sqlalchemy import select
    from packages.core.models.user import Entity, User
    from packages.core.models.workspace import Workspace
    from packages.core.services.actor_authorization import AuthenticatedUserCredential, resolve_current_user_actor
    from packages.core.services.workspace_access import lock_workspace_access_boundary
    from packages.core.services.workspace_autonomy import workspace_allows_configured_work

    statement = select(Entity).where(Entity.id == entity_id).execution_options(populate_existing=True)
    entity = await db.scalar(statement.with_for_update(read=True) if lock else statement)
    if entity is None or entity.deleted_at is not None:
        return False
    if layer == "workspace":
        workspace = (await lock_workspace_access_boundary(db, workspace_id=workspace_id, entity_id=entity_id)
                     if lock else await db.scalar(select(Workspace).where(
                         Workspace.id == workspace_id, Workspace.entity_id == entity_id,
                     )))
        return workspace_allows_configured_work(workspace)
    if layer in ("profile", "preferences", "private"):
        if lock:
            await db.execute(select(User.id).where(User.id == user_id).with_for_update(read=True))
        return await resolve_current_user_actor(
            db, AuthenticatedUserCredential(user_id=user_id, entity_id=entity_id, token_version=None),
        ) is not None
    return True


async def _tidy(entity_id: str, layer: str, path: str, base: str, *,
                workspace_id: str | None, user_id: str | None) -> dict:
    from packages.core.database import create_worker_session
    from packages.core.memory.manager import run_memory_skill
    from packages.core.memory.remember import LAYER_TARGETS, _editable_text, stage_memory_writes
    from packages.core.models.runtime_learning import AgentLearningCandidate
    from packages.core.services.entity_fs import get_entity_root

    scope = dict(entity_id=entity_id, layer=layer, workspace_id=workspace_id, user_id=user_id)
    async with create_worker_session()() as db:
        if not await _scope_available(db, **scope):
            return {"status": "skipped", "reason": "scope_unavailable"}
    chosen, size = [], 0
    for entry in oldest_first(file_entries(base)):
        if chosen and size + len(entry.text) > _ENTRY_CHARS_PER_PASS:
            break
        chosen.append(entry)
        size += len(entry.text)
    chosen.sort(key=lambda e: e.index)
    payload = {"entries": [{"id": f"e{n}", "section": e.section, "date": e.date, "text": e.text}
                           for n, e in enumerate(chosen)]}
    decision = await run_memory_skill(
        "tidy", payload, entity_id=entity_id, workspace_id=workspace_id, user_id=user_id,
    )
    after, dropped = tidied_text(base, chosen, decision)
    if len(after.strip()) >= len(base.strip()):
        # Nothing repeats or was replaced: prompts keep carrying the newest entries.
        return {"status": "no_gain", "entries": len(chosen)}
    merged = sum(len(item["sources"]) for item in decision["merged"])
    rel_path = os.path.relpath(path, get_entity_root(entity_id))
    async with create_worker_session()() as db:
        if not await _scope_available(db, **scope, lock=True):
            return {"status": "skipped", "reason": "scope_unavailable"}
        async with stage_memory_writes(db, entity_id) as staged:
            before = read_layer_text(path)
            if _editable_text(layer, before) != base:
                return {"status": "changed"}
            staged[rel_path] = after
            db.add(AgentLearningCandidate(
                entity_id=entity_id, workspace_id=workspace_id if layer == "workspace" else None,
                user_id=user_id if layer not in ("org", "workspace") else None, candidate_type="memory",
                scope={"org": "entity", "workspace": "workspace"}.get(layer, "user"),
                title=f"tidy {LAYER_TARGETS[layer]}"[:255],
                summary=(f"Merged {merged} entries into {len(decision['merged'])}; "
                         f"removed {len(dropped)} that newer entries replaced"),
                status="applied", created_by="tidy", confidence=1.0, applied_at=datetime.now(UTC),
                payload={"target": LAYER_TARGETS[layer], "layer": layer, "file": rel_path, "action": "tidy",
                         "before": before, "after": after, "source": "tidy", "dropped": dropped},
            ))
    return {"status": "tidied", "merged": merged, "into": len(decision["merged"]), "replaced": len(dropped),
            "chars_before": len(base), "chars_after": len(after.strip())}
