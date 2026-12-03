"""How well a Workspace's Flows do on their own: the judgement layer's numbers.

Three numbers per Flow over a window, from what the runs themselves recorded:

* **unattended completion rate**: completed runs nobody had to step into,
  divided by judged runs (completed + failed). A person stepped in when the
  run paused at an approval or input wait, held a tool call for approval,
  had its files reviewed, or had its result sent back for a new version;
* **revision rate**: runs whose work a person turned down or sent back
  (a review rejected, a held call denied, a new version asked for after it
  finished), divided by runs a person looked at in any of those ways;
* **cost per run**: credits of the judged runs that have a usage summary,
  as the median and the 90th percentile (the worse case the design asks for).

Runs counted are the ones ``run_health`` counts: top-level live runs (no
sub-workflow child, node test or test run) outside test Workspaces, created
in ``[since, until)``. A completed run means its steps delivered what they
declared: the runner fails a step that does not.

Hard-rule breaches (wrong recipient, a duplicate, overspend, publishing
without approval) are not counted here: the platform prevents them with
gates and records no breach, so a number for them would be made up.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.execution_scope import TEST_WORKSPACE_KIND
from packages.core.models.hitl_request import HitlRequest
from packages.core.models.workflow import WorkflowBinding, WorkflowDefinition, WorkflowRun
from packages.core.models.workspace import Workspace

# More runs than this in one window are read newest first and the result says it is partial.
MAX_RUNS = 5000
HUMAN_WAITS = frozenset({"approval", "input", "human_input"})
REVIEW_WAITS = frozenset({"approval"})
_DENIED = "denied"
_DECIDED = frozenset({"granted", "denied", "consumed"})


@dataclass
class FlowNumbers:
    workflow_id: str
    runs: int = 0
    completed: int = 0
    failed: int = 0
    unattended: int = 0
    reviewed: int = 0
    revised: int = 0
    costs: list[float] = field(default_factory=list)
    uncosted: int = 0

    def add(self, other: "FlowNumbers") -> None:
        for name in ("runs", "completed", "failed", "unattended", "reviewed", "revised", "uncosted"):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.costs.extend(other.costs)

    def as_dict(self) -> dict[str, Any]:
        judged = self.completed + self.failed
        return {
            "runs": self.runs, "judged": judged, "completed": self.completed, "failed": self.failed,
            "unattended": self.unattended,
            "unattended_rate": _percent(self.unattended, judged),
            "reviewed": self.reviewed, "revised": self.revised,
            "revision_rate": _percent(self.revised, self.reviewed),
            "cost_median": _percentile(self.costs, 50), "cost_p90": _percentile(self.costs, 90),
            "costed_runs": len(self.costs), "cost_complete": self.uncosted == 0,
        }


def _percent(part: int, whole: int) -> Optional[float]:
    return round(part * 100.0 / whole, 2) if whole else None


def _percentile(values: Sequence[float], rank: int) -> Optional[float]:
    """Nearest-rank percentile: a value some run really cost, never an interpolation."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(rank / 100 * len(ordered)) - 1)]


def _human_wait_ids(snapshot: Any) -> tuple[set[str], set[str]]:
    """Ids of the run's wait steps that wait for a person, and those that are reviews."""
    human, review = set(), set()

    def walk(steps: Any) -> None:
        if not isinstance(steps, list):
            return
        for step in steps:
            if not isinstance(step, dict):
                continue
            config = step.get("config") if isinstance(step.get("config"), dict) else {}
            if step.get("type") == "wait":
                kind = str(config.get("wait_type") or "approval")
                if kind in HUMAN_WAITS:
                    human.add(str(step.get("id")))
                if kind in REVIEW_WAITS:
                    review.add(str(step.get("id")))
            walk(config.get("steps"))

    walk((snapshot or {}).get("steps") if isinstance(snapshot, dict) else None)
    return human, review


def _paused_at(trace: Any) -> set[str]:
    return {
        str(entry.get("node_id")) for entry in trace or []
        if isinstance(entry, dict) and entry.get("status") == "paused" and entry.get("node_id")
    }


def _credits(summary: Any) -> Optional[float]:
    if not isinstance(summary, dict):
        return None
    total = summary.get("total")
    value = total.get("credits") if isinstance(total, dict) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


async def workflow_ids_for_slug(db: AsyncSession, *, workspace_id: str, slug: str) -> list[str]:
    """The Flows in this Workspace a Blueprint slug names: by the slug its binding carries, else by name."""
    rows = (await db.execute(
        select(WorkflowBinding.workflow_id, WorkflowBinding.config, WorkflowDefinition.name)
        .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowBinding.workflow_id)
        .where(WorkflowBinding.workspace_id == workspace_id)
    )).all()
    exact = sorted({workflow_id for workflow_id, config, _ in rows
                    if str((config or {}).get("workspace_blueprint_workflow_slug") or "") == slug})
    return exact or sorted({workflow_id for workflow_id, _, name in rows if str(name or "").strip() == slug})


async def flow_numbers(
    db: AsyncSession, *, entity_id: str, workspace_id: str, since: Optional[datetime], until: datetime,
    workflow_ids: Optional[Iterable[str]] = None,
) -> tuple[dict[str, FlowNumbers], bool]:
    """Per Flow (workflow id): the counts behind the three numbers; and whether every run in the window was read."""
    from packages.core.services.workflow_review_files import REVIEWED_FILES_VARIABLE
    from packages.core.services.workflow_runtime_approvals import CONTEXT_KEY
    from packages.core.services.workflow_service import NOT_A_NODE_TEST, top_level_run_condition

    wanted = None if workflow_ids is None else sorted({str(item) for item in workflow_ids if item})
    if wanted == []:
        return {}, True
    filters = [
        WorkflowRun.entity_id == entity_id,
        WorkflowRun.workspace_id == workspace_id,
        WorkflowRun.created_at < until,
        WorkflowRun.execution_mode == "live",
        WorkflowRun.test_run_id.is_(None),
        or_(Workspace.kind.is_(None), Workspace.kind != TEST_WORKSPACE_KIND),
        NOT_A_NODE_TEST,
        top_level_run_condition(),
    ]
    if since is not None:
        filters.append(WorkflowRun.created_at >= since)
    if wanted is not None:
        filters.append(WorkflowRun.workflow_id.in_(wanted))
    rows = (await db.execute(
        select(
            WorkflowRun.id, WorkflowRun.workflow_id, WorkflowRun.status,
            WorkflowRun.execution_trace, WorkflowRun.execution_snapshot["steps"],
            WorkflowRun.variables[REVIEWED_FILES_VARIABLE], WorkflowRun.usage_summary,
        )
        .join(Workspace, Workspace.id == WorkflowRun.workspace_id)
        .where(*filters)
        .order_by(WorkflowRun.created_at.desc())
        .limit(MAX_RUNS + 1)
    )).all()
    complete = len(rows) <= MAX_RUNS
    rows = rows[:MAX_RUNS]
    run_ids = [row[0] for row in rows]
    if not run_ids:
        return {}, True

    # Tool calls a run held for a person's approval, and what the person said.
    held: dict[str, list[str]] = defaultdict(list)
    run_of_request = HitlRequest.context[CONTEXT_KEY]["payload"]["workflow_run_id"].as_string()
    for run_id, status in (await db.execute(
        select(run_of_request, HitlRequest.status).where(
            HitlRequest.entity_id == entity_id, HitlRequest.workspace_id == workspace_id,
            run_of_request.in_(run_ids),
        )
    )).all():
        held[str(run_id)].append(str(status))
    # A finished run that a later attempt starts again from: its result was sent back.
    sent_back = set((await db.execute(
        select(WorkflowRun.retry_of_run_id).where(
            WorkflowRun.entity_id == entity_id, WorkflowRun.retry_of_run_id.in_(run_ids),
        )
    )).scalars())

    numbers: dict[str, FlowNumbers] = {}
    for run_id, workflow_id, status, trace, steps, reviewed_files, summary in rows:
        flow = numbers.setdefault(str(workflow_id), FlowNumbers(str(workflow_id)))
        flow.runs += 1
        if status not in {"completed", "failed"}:
            continue
        flow.completed += status == "completed"
        flow.failed += status == "failed"
        human_waits, review_waits = _human_wait_ids({"steps": steps})
        paused = _paused_at(trace)
        reviews = [item for item in (reviewed_files or {}).values() if isinstance(item, dict)] \
            if isinstance(reviewed_files, dict) else []
        decisions = held.get(run_id, [])
        later_version = status == "completed" and run_id in sent_back
        stepped_in = bool(paused & human_waits) or bool(decisions) or bool(reviews) or later_version
        if status == "completed" and not stepped_in:
            flow.unattended += 1
        looked_at = bool(paused & review_waits) or bool(reviews) or any(d in _DECIDED for d in decisions) \
            or later_version
        if looked_at:
            flow.reviewed += 1
            if any(item.get("approved") is False for item in reviews) or _DENIED in decisions or later_version:
                flow.revised += 1
        cost = _credits(summary)
        if cost is None:
            flow.uncosted += 1
        else:
            flow.costs.append(cost)
    return numbers, complete


def total(numbers: dict[str, FlowNumbers]) -> FlowNumbers:
    """All of a Workspace's Flows together."""
    whole = FlowNumbers("*")
    for flow in numbers.values():
        whole.add(flow)
    return whole


FLOW_METRICS = {
    "flow_unattended_rate": "unattended_rate",
    "flow_revision_rate": "revision_rate",
    "flow_cost_per_run": "cost_p90",
}
HARD_RULES_NOTE = (
    "Wrong recipients, duplicates, overspend and publishing without approval are prevented by approvals and "
    "code, not measured: the platform records no breach to count."
)


async def flow_quality_report(db: AsyncSession, *, entity_id: str, workspace_id: str, days: int,
                              now: Optional[datetime] = None) -> dict[str, Any]:
    """Each Flow's three numbers over the last ``days``, the Workspace's together, and the limits set on them.

    A limit is a Stat on one of the Flow metrics with a ``value_limit``: one
    whose collector names a ``workflow_slug`` belongs to that Flow, one without
    to the Workspace. Its state is read from the Stat's last collected value.
    """
    from datetime import timedelta, timezone

    from packages.core.models.workspace_stat import WorkspaceStat
    from packages.core.stats.service import value_limit_state

    until = now or datetime.now(timezone.utc)
    numbers, complete = await flow_numbers(
        db, entity_id=entity_id, workspace_id=workspace_id, since=until - timedelta(days=days), until=until,
    )
    bindings = (await db.execute(
        select(WorkflowBinding.workflow_id, WorkflowBinding.name, WorkflowBinding.config, WorkflowDefinition.name)
        .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowBinding.workflow_id)
        .where(WorkflowBinding.workspace_id == workspace_id, WorkflowBinding.entity_id == entity_id)
    )).all()
    names: dict[str, tuple[str, str]] = {}
    for workflow_id, label, config, name in bindings:
        slug = str((config or {}).get("workspace_blueprint_workflow_slug") or name or workflow_id)
        names.setdefault(str(workflow_id), (str(label or name or workflow_id), slug))
    missing = [workflow_id for workflow_id in numbers if workflow_id not in names]
    if missing:
        for workflow_id, name in (await db.execute(
            select(WorkflowDefinition.id, WorkflowDefinition.name).where(WorkflowDefinition.id.in_(missing))
        )).all():
            names[str(workflow_id)] = (str(name or workflow_id), str(name or workflow_id))

    limits: dict[Optional[str], list[dict[str, Any]]] = defaultdict(list)
    for stat in (await db.execute(select(WorkspaceStat).where(
        WorkspaceStat.entity_id == entity_id, WorkspaceStat.workspace_id == workspace_id,
        WorkspaceStat.status == "active", WorkspaceStat.collector_type == "workspace_internal",
        WorkspaceStat.value_limit.is_not(None),
    ))).scalars():
        metric = str((stat.collector_config or {}).get("metric") or "")
        if metric not in FLOW_METRICS:
            continue
        slug = str((stat.collector_config or {}).get("workflow_slug") or "").strip() or None
        limits[slug].append({
            "stat_id": stat.id, "key": stat.key, "name": stat.name, "measures": FLOW_METRICS[metric],
            "value": float(stat.current_value) if stat.current_value is not None else None,
            "value_updated_at": stat.current_value_updated_at,
            "value_limit": stat.value_limit, "value_limit_state": value_limit_state(stat),
        })

    flows = []
    for workflow_id, flow in sorted(numbers.items(), key=lambda item: -item[1].runs):
        name, slug = names.get(workflow_id, (workflow_id, workflow_id))
        flows.append({"workflow_id": workflow_id, "name": name, "slug": slug, **flow.as_dict(),
                      "limits": limits.get(slug, [])})
    return {
        "days": days, "complete": complete, "flows": flows,
        "workspace": {**total(numbers).as_dict(), "limits": limits.get(None, [])},
        "hard_rules": {"measured": False, "note": HARD_RULES_NOTE},
    }
