"""Copy approval decisions made before files kept their verdicts onto those files, once per entity.

An approval Task keeps its decision in ``details.approval_decision``, which only
a person writes (the Task approval route and the chat approval card). Each
decision is written through ``record_document_review`` with its own
``source.id``, so a second run skips it. A file whose own verdict is newer than
the decision keeps that verdict, and a file the decider cannot edit is left
alone. Past workflow reviews are not copied: a step result does not tell a
person's resume from an agent's. An entity with a decision that failed to copy
is not marked complete, so the next sweep retries it.
"""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

from sqlalchemy import exists, func, select
from sqlalchemy.orm import load_only

from packages.core.models.runtime_learning import RuntimeEvidence

logger = logging.getLogger(__name__)
COMPLETE = "document_review_backfill"
_BATCH = 200


def _when(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _copy(db, *, entity_id: str, document_ids: list[str], decided_at, **verdict) -> int | None:
    """Write one past decision on its files that hold no newer verdict; None when it failed."""
    from packages.core.models.document import Document
    from packages.core.services.document_review import record_document_review

    decided = _when(decided_at)
    try:
        # A failed decision rolls back to here; the entity's other decisions still copy.
        async with db.begin_nested():
            given = dict((await db.execute(select(
                Document.id, Document.metadata_["artifact"]["review"]["decided_at"].astext,
            ).where(Document.entity_id == entity_id, Document.id.in_(document_ids)))).all())
            ids = [
                doc_id for doc_id in document_ids
                if not given.get(doc_id) or (
                    decided is not None and (_when(given[doc_id]) or decided) < decided
                )
            ]
            if not ids:
                return 0
            return len(await record_document_review(
                db, entity_id=entity_id, document_ids=ids, check_access="filter", skip_missing=True,
                decided_at=decided.isoformat() if decided else None, **verdict,
            ))
    except Exception:
        logger.warning("[document-review-backfill] %s %s not copied", entity_id, verdict.get("source_id"),
                       exc_info=True)
        return None


async def _copy_approval_tasks(db, entity_id: str, reviewed: set[str]) -> tuple[int, int]:
    """Files written and decisions that failed to copy."""
    from packages.core.models.task import Task
    from packages.core.services.document_review import document_ids_in
    from packages.core.services.task_chat_hitl import task_review_material

    written, failed, last = 0, 0, ""
    while True:
        tasks = (await db.scalars(select(Task).options(load_only(
            Task.id, Task.details, Task.actual_output, Task.expected_output, Task.title, Task.description,
        )).where(
            Task.entity_id == entity_id, Task.task_type == "approval", Task.id > last,
            Task.details.has_key("approval_decision"),
        ).order_by(Task.id).limit(_BATCH))).all()
        if not tasks:
            return written, failed
        last = tasks[-1].id
        for task in tasks:
            decision = (task.details or {}).get("approval_decision")
            if task.id in reviewed or not isinstance(decision, dict) or not decision.get("decided_by"):
                continue
            # The decision replaced actual_output, so files kept only there are gone.
            ids = document_ids_in(task_review_material(task)) or document_ids_in(task.expected_output)
            if not ids:
                continue
            approved = decision.get("approved") is True or decision.get("decision") == "approved"
            copied = await _copy(
                db, entity_id=entity_id, document_ids=ids, decided_at=decision.get("decided_at"),
                status="accepted" if approved else "rejected",
                reason=decision.get("note") or ("" if approved else "Changes requested in review"),
                actor_id=str(decision["decided_by"]), source_kind="approval", source_id=task.id,
            )
            if copied is None:
                failed += 1
            else:
                written += copied
        await db.commit()


async def backfill_entity_reviews(entity_id: str) -> dict:
    from packages.core.database import create_worker_session

    async with create_worker_session()() as db:
        reviewed = set((await db.scalars(select(RuntimeEvidence.details["source"]["id"].astext).where(
            RuntimeEvidence.entity_id == entity_id, RuntimeEvidence.evidence_type == "document_review",
        ))).all())
        written, failed = await _copy_approval_tasks(db, entity_id, reviewed)
        # A decision that failed to copy is retried by the next sweep.
        if not failed:
            db.add(RuntimeEvidence(entity_id=entity_id, evidence_type=COMPLETE, source=COMPLETE, status="succeeded",
                                   summary="Past review decisions copied onto files", details={"written": written}))
        await db.commit()
    return {"written": written, "failed": failed}


async def backfill_pending_entities(*, limit: int = 50, budget_seconds: float = 600) -> dict:
    """Backfill a few entities not yet marked complete; runs dry once all are."""
    from packages.core.database import create_worker_session
    from packages.core.models.user import Entity

    done = select(RuntimeEvidence.id).where(
        RuntimeEvidence.entity_id == Entity.id, RuntimeEvidence.evidence_type == COMPLETE)
    async with create_worker_session()() as db:
        ids = (await db.scalars(select(Entity.id).where(Entity.deleted_at.is_(None), ~exists(done))
                                .order_by(func.random()).limit(limit))).all()
    deadline = time.monotonic() + budget_seconds
    entities = total = 0
    for entity_id in ids:
        if time.monotonic() > deadline:
            break
        try:
            total += (await backfill_entity_reviews(entity_id))["written"]
            entities += 1
        except Exception:
            logger.exception("[document-review-backfill] entity %s failed", entity_id)
    return {"entities": entities, "written": total}
