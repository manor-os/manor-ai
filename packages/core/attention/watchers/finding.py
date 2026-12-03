"""What a Task saw and could not handle itself: its ``follow_up`` findings.

A check that finds something needing a decision or more work hands it to the
Workspace here, so its review decides now instead of at its next cadence. A
finding stays open for a day, or until a newer run of the same automation
reports again: that run looked afresh and says what still matters. A finding
about a named record (``about``) is the same item whichever run reports it, so
a condition seen on every check is told once, not once per check.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.attention.contracts import DesiredItem
from packages.core.constants.attention import AttentionKind, AttentionUrgency
from packages.core.constants.task import TaskStatus
from packages.core.models.task import Task

FRESH = timedelta(hours=24)


def _one_line(value: object, limit: int = 160) -> str:
    return " ".join(str(value or "").split())[:limit]


class FindingWatcher:
    key = "finding"

    async def desired(self, db: AsyncSession, *, now: datetime) -> list[DesiredItem]:
        tasks = (await db.execute(
            select(Task).where(
                Task.workspace_id.is_not(None),
                Task.status == TaskStatus.COMPLETED,
                Task.completed_at >= now - FRESH,
                # An automation's later run counts even with nothing to hand on: it supersedes.
                or_(Task.actual_output.has_key("follow_up"), Task.details.has_key("scheduled_job_id")),
            ).order_by(Task.completed_at.desc())
        )).scalars().all()
        reported: set[tuple[str, str]] = set()
        subjects: set[tuple[str, str]] = set()
        items: list[DesiredItem] = []
        for task in tasks:
            details = task.details if isinstance(task.details, dict) else {}
            job_id = str(details.get("scheduled_job_id") or "")
            if job_id:
                # Newest first: an earlier run of the same automation is superseded.
                if (task.workspace_id, job_id) in reported:
                    continue
                reported.add((task.workspace_id, job_id))
            findings = (task.actual_output or {}).get("follow_up")
            for index, finding in enumerate(findings if isinstance(findings, list) else []):
                if not isinstance(finding, dict):
                    continue
                what = _one_line(finding.get("what"), 300)
                if not what:
                    continue
                urgent = finding.get("urgent") is True
                about = _one_line(finding.get("about"), 80)
                subject = f"about:{about}" if about else f"{task.id}:{index}"
                # Newest first: the latest report about a record stands.
                if (task.workspace_id, subject) in subjects:
                    continue
                subjects.add((task.workspace_id, subject))
                items.append(DesiredItem(
                    entity_id=task.entity_id,
                    workspace_id=task.workspace_id,
                    kind=AttentionKind.FINDING.value,
                    subject_type="task",
                    subject_id=subject,
                    urgency=(AttentionUrgency.ACT_TODAY if urgent else AttentionUrgency.FYI).value,
                    title=_one_line(what),
                    summary=what if len(what) > 160 else None,
                    opened_at=task.completed_at,
                    evidence={"label": what, "task_id": task.id, "task_title": task.title,
                              **({"job_id": job_id} if job_id else {})},
                ))
        return items
