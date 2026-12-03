"""Workspace Stat CRUD, deterministic collectors, and observation writes."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.constants.execution import COORDINATOR_PARAM_KEY, ExecutionStepStatus
from packages.core.constants.goals import GoalStatus
from packages.core.constants.task import TaskStatus
from packages.core.models.base import generate_ulid
from packages.core.models.document import (
    Document,
    DocumentGroup,
    DocumentGroupMember,
    Integration,
    VectorStatus,
)
from packages.core.models.execution import ExecutionStep
from packages.core.models.goal import Goal
from packages.core.models.task import Task
from packages.core.models.task_agent_child import TaskAgentChildRun
from packages.core.models.workflow import WorkflowRun
from packages.core.models.workspace_stat import WorkspaceStat, WorkspaceStatObservation
from packages.core.services.task_state_machine import TERMINAL_STATUSES
from packages.core.services.workspace_health_metrics import (
    AGENT_CHILD_JUDGED_PHASES,
    FAILED,
    STEP_OUTCOMES,
    SUCCEEDED,
    WORKFLOW_RUN_OUTCOMES,
    agent_child_succeeded_clause,
    statuses_with,
)
from packages.core.stats.integration_keys import (
    get_stat_integration_spec,
    provider_aliases_for_stat_integration,
    stat_integration_key_for_provider,
)
from packages.core.stats.library import get_library_entry


logger = logging.getLogger(__name__)


STAT_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,119}$")
SUPPORTED_VALUE_TYPES = {"number", "percent", "currency", "duration"}
SUPPORTED_COLLECTOR_TYPES = {"manual", "workspace_internal", "integration", "public_post", "agent_review"}
SUPPORTED_WINDOWS = {
    "latest",
    "lifetime",
    "rolling_24h",
    "rolling_7d",
    "rolling_30d",
    "calendar_week",
    "calendar_month",
}
_LIBRARY_DEFAULT_CADENCE = object()
_STAT_NUMBER_QUANTUM = Decimal("0.000001")
_MAX_ABS_STAT_NUMBER = Decimal("1000000000000000000")


class StatError(ValueError):
    pass


def stat_freshness_status(stat: WorkspaceStat, *, now: datetime | None = None) -> str:
    """Return the shared reader-facing freshness state for a Workspace Stat."""
    if stat.status != "active":
        return stat.status
    if stat.collector_type == "agent_review" and (stat.last_assessment or {}).get("collector_revision") != stat.revision:
        return "not_assessed"
    if stat.last_collection_status == "error":
        return "collection_error"
    if stat.last_collection_status == "insufficient_evidence":
        return "insufficient_evidence"
    if stat.current_value_updated_at is None:
        return "not_assessed" if stat.collector_type == "agent_review" else "no_data"
    if stat.freshness_limit_seconds:
        updated = stat.current_value_updated_at
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        if ((now or datetime.now(timezone.utc)) - updated).total_seconds() > stat.freshness_limit_seconds:
            return "stale"
    return "fresh"


VALUE_LIMIT_KINDS = ("at_least", "at_most")


def parse_value_limit(raw: object) -> Optional[dict[str, float]]:
    """A Stat's limit, checked: ``{"at_least": n}`` or ``{"at_most": n}``; None or {} means none."""
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, dict) or len(raw) != 1 or next(iter(raw)) not in VALUE_LIMIT_KINDS:
        raise StatError('a limit is {"at_least": number} or {"at_most": number}')
    kind, value = next(iter(raw.items()))
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        raise StatError("a limit's value must be a number")
    try:
        number = float(_normalize_stat_number(value))
    except (StatError, ValueError, ArithmeticError):
        raise StatError("a limit's value must be a number") from None
    return {kind: number}


def value_limit_state(stat: WorkspaceStat) -> Optional[str]:
    """Whether the current value keeps the Stat's limit: kept, broken, unknown (no value yet), or None (no limit)."""
    limit = stat.value_limit
    if not limit:
        return None
    if stat.current_value is None:
        return "unknown"
    kind, bound = next(iter(limit.items()))
    value = float(stat.current_value)
    return "kept" if (value >= bound if kind == "at_least" else value <= bound) else "broken"


def _normalize_stat_number(value: object) -> Decimal:
    """Return the exact value that fits the persisted NUMERIC(24, 6)."""
    if isinstance(value, bool):
        raise StatError("stat value must be a finite number")
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
        normalized = number.quantize(_STAT_NUMBER_QUANTUM, rounding=ROUND_HALF_UP)
    except (ArithmeticError, InvalidOperation, TypeError, ValueError):
        raise StatError("stat value must be a finite number") from None
    if not normalized.is_finite():
        raise StatError("stat value must be a finite number")
    if abs(normalized) >= _MAX_ABS_STAT_NUMBER:
        raise StatError("stat value exceeds the supported numeric range")
    return normalized


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _window_bounds(window: str, at: datetime) -> tuple[Optional[datetime], datetime]:
    window = str(window or "latest").strip().lower()
    if window in {"latest", "lifetime"}:
        return None, at
    if window == "rolling_24h":
        return at - timedelta(hours=24), at
    if window == "rolling_7d":
        return at - timedelta(days=7), at
    if window == "rolling_30d":
        return at - timedelta(days=30), at
    if window == "calendar_week":
        start = at.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=at.weekday())
        return start, at
    if window == "calendar_month":
        return at.replace(day=1, hour=0, minute=0, second=0, microsecond=0), at
    raise StatError(f"unsupported stat window: {window}")


def _validate_definition(*, key: str, value_type: str, collector_type: str, window: str) -> None:
    if not STAT_KEY_RE.fullmatch(str(key or "")):
        raise StatError("stat key must start with a letter and contain only lowercase letters, numbers, '.', '_' or '-'")
    if value_type not in SUPPORTED_VALUE_TYPES:
        raise StatError(f"unsupported value_type: {value_type}")
    if collector_type not in SUPPORTED_COLLECTOR_TYPES:
        raise StatError(f"unsupported collector_type: {collector_type}")
    if window not in SUPPORTED_WINDOWS:
        raise StatError(f"unsupported window: {window}")


def _stat_integration_spec(config: dict[str, Any]):
    integration_key = str(config.get("integration_key") or "").strip()
    if not integration_key:
        legacy_key = stat_integration_key_for_provider(config.get("provider"))
        integration_key = legacy_key.value if legacy_key else ""
    return integration_key, get_stat_integration_spec(integration_key)


async def _require_collaborator_integration(
    db: AsyncSession, *, entity_id: str, workspace_id: str, collector_type: str, config: Optional[dict[str, Any]],
) -> None:
    """While a collaborator acts, an integration collector names a connection usable in the Workspace.

    Their own connection or a provider a customer member bound to the
    Workspace (collaborator_scope.collaborator_integration_usable); never an
    implicit pick of the company's newest connection. 403 otherwise.
    """
    if collector_type != "integration":
        return
    from packages.core.services.collaborator_steering import collaborators_acting_now

    acting = collaborators_acting_now(entity_id)
    if not acting:
        return
    from fastapi import HTTPException

    from packages.core.services.collaborator_scope import collaborator_integration_usable

    config = config or {}
    _key, spec = _stat_integration_spec(config)
    connection_id = str(config.get("connection_id") or "").strip()
    integration = (await db.execute(select(Integration).where(
        Integration.id == connection_id,
        Integration.entity_id == entity_id,
        Integration.provider.in_(provider_aliases_for_stat_integration(spec.key)),
        Integration.status == "active",
    ))).scalar_one_or_none() if spec is not None and connection_id else None
    if not await collaborator_integration_usable(
        db, entity_id=entity_id, workspace_id=workspace_id, integration=integration, user_ids=acting,
    ):
        raise HTTPException(
            403,
            "External collaborators collect Stats only from their own connection or one "
            "bound to this Workspace by a member of this company",
        )


def normalize_public_post_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate publication identity before persisting or collecting a Stat."""
    from packages.core.services.public_social_metrics import canonicalize_public_post_url

    required = ("platform", "public_url", "external_post_id", "metric_key")
    if not isinstance(config, dict) or any(
        not isinstance(config.get(key), str) or not config[key].strip() for key in required
    ):
        raise StatError("public_post collector requires platform, public_url, external_post_id, and metric_key")
    normalized = {**config, **{key: config[key].strip() for key in required}}
    normalized["platform"] = normalized["platform"].lower()
    try:
        canonical_url, post_id = canonicalize_public_post_url(normalized["platform"], normalized["public_url"])
    except ValueError as exc:
        raise StatError(str(exc)) from exc
    if post_id != normalized["external_post_id"]:
        raise StatError("public_url identity does not match external_post_id")
    supported = {"views", "likes", "comments"}
    if normalized["platform"] == "tiktok":
        supported.add("shares")
    if normalized["metric_key"] not in supported:
        raise StatError(f"unsupported public_post metric_key: {normalized['metric_key']}")
    normalized["public_url"] = canonical_url
    return normalized


async def create_stat(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str,
    key: str,
    name: str,
    description: Optional[str] = None,
    value_type: str = "number",
    unit: Optional[str] = None,
    window: str = "latest",
    collector_type: str = "manual",
    collector_config: Optional[dict[str, Any]] = None,
    collection_cadence: Optional[str] = None,
    freshness_limit_seconds: Optional[int] = None,
    origin: str = "user",
    library_key: Optional[str] = None,
    goal_eligible: bool = True,
    install_schedule: bool = True,
    value_limit: Optional[dict[str, Any]] = None,
) -> WorkspaceStat:
    key = str(key or "").strip().lower()
    value_type = str(value_type or "number").strip().lower()
    collector_type = str(collector_type or "manual").strip().lower()
    window = str(window or "latest").strip().lower()
    _validate_definition(key=key, value_type=value_type, collector_type=collector_type, window=window)
    if collector_type == "public_post":
        collector_config = normalize_public_post_config(collector_config or {})
    from packages.core.stats.assessment import validate_review_definition
    validate_review_definition(collector_type, collector_config or {}, collection_cadence)
    existing = (await db.execute(select(WorkspaceStat).where(
        WorkspaceStat.workspace_id == workspace_id,
        WorkspaceStat.key == key,
    ))).scalar_one_or_none()
    if existing:
        raise StatError(f"a stat with key {key!r} already exists in this workspace")
    await _require_collaborator_integration(
        db, entity_id=entity_id, workspace_id=workspace_id, collector_type=collector_type, config=collector_config,
    )

    stat = WorkspaceStat(
        entity_id=entity_id,
        workspace_id=workspace_id,
        key=key,
        name=str(name or key).strip(),
        description=str(description).strip() if description else None,
        value_type=value_type,
        unit=str(unit).strip() if unit else None,
        window=window,
        collector_type=collector_type,
        collector_config=dict(collector_config or {}),
        collection_cadence=str(collection_cadence).strip().lower() if collection_cadence else None,
        freshness_limit_seconds=freshness_limit_seconds,
        value_limit=parse_value_limit(value_limit),
        origin=str(origin or "user").strip().lower(),
        library_key=library_key,
        goal_eligible=bool(goal_eligible),
    )
    db.add(stat)
    await db.flush()
    if install_schedule:
        from packages.core.stats.scheduling import sync_stat_collection_schedule
        await sync_stat_collection_schedule(db, stat)
    return stat


async def create_stat_from_library(
    db: AsyncSession,
    *,
    entity_id: str,
    workspace_id: str,
    library_key: str,
    key: Optional[str] = None,
    name: Optional[str] = None,
    window: Optional[str] = None,
    collection_cadence: Optional[str] | object = _LIBRARY_DEFAULT_CADENCE,
    collector_overrides: Optional[dict[str, Any]] = None,
    origin: str = "library",
    install_schedule: bool = True,
    value_limit: Optional[dict[str, Any]] = None,
) -> WorkspaceStat:
    entry = get_library_entry(library_key)
    if entry is None:
        raise StatError(f"unknown stat library key: {library_key}")
    overrides = dict(collector_overrides or {})
    config = dict(entry.collector_config)
    if entry.integration_key is not None:
        requested_key = overrides.pop("integration_key", None)
        if requested_key and str(requested_key) != entry.integration_key.value:
            raise StatError(
                f"library stat {entry.key!r} requires integration_key "
                f"{entry.integration_key.value!r}"
            )
        legacy_provider = overrides.pop("provider", None)
        if legacy_provider:
            legacy_key = stat_integration_key_for_provider(legacy_provider)
            if legacy_key != entry.integration_key:
                raise StatError(
                    f"library stat {entry.key!r} does not support provider "
                    f"{legacy_provider!r}"
                )
        config["integration_key"] = entry.integration_key.value
    config.update(overrides)
    return await create_stat(
        db,
        entity_id=entity_id,
        workspace_id=workspace_id,
        key=key or entry.key,
        name=name or entry.name,
        description=entry.description,
        value_type=entry.value_type,
        unit=entry.unit,
        window=window or entry.default_window,
        collector_type=entry.collector_type,
        collector_config=config,
        collection_cadence=(
            entry.default_cadence
            if collection_cadence is _LIBRARY_DEFAULT_CADENCE
            else collection_cadence
        ),
        freshness_limit_seconds=entry.freshness_limit_seconds,
        origin=origin,
        library_key=entry.key,
        goal_eligible=entry.goal_eligible,
        install_schedule=install_schedule,
        value_limit=value_limit,
    )


async def get_stat(db: AsyncSession, stat_id: str, entity_id: str) -> Optional[WorkspaceStat]:
    return (await db.execute(select(WorkspaceStat).where(
        WorkspaceStat.id == stat_id,
        WorkspaceStat.entity_id == entity_id,
    ))).scalar_one_or_none()


async def get_stat_by_key(
    db: AsyncSession, *, workspace_id: str, key: str,
) -> Optional[WorkspaceStat]:
    return (await db.execute(select(WorkspaceStat).where(
        WorkspaceStat.workspace_id == workspace_id,
        WorkspaceStat.key == key,
    ))).scalar_one_or_none()


# User preference holding each Workspace's personal stat order and hidden stats.
STAT_QUICK_VIEW_PREFERENCE_KEY = "workspace_stats_quick_views"


async def attach_assessment_runtime(db: AsyncSession, items: list[dict[str, Any]], entity_id: str, workspace_id: str) -> None:
    """Derive agent-review progress from the owning Workflow, never from answer text.

    Each item is a stat payload with ``collector_type``, ``collector_config``,
    ``status`` and ``freshness_status``; assessed items gain
    ``assessment_runtime`` and a freshness phase such as ``assessing``.
    """
    from packages.core.models.scheduler import ScheduledJob
    from packages.core.models.workflow import WorkflowBinding

    assessed = [item for item in items if item["collector_type"] == "agent_review"]
    if not assessed:
        return
    bindings = (await db.execute(select(WorkflowBinding).where(
        WorkflowBinding.entity_id == entity_id, WorkflowBinding.workspace_id == workspace_id,
    ))).scalars().all()
    jobs = (await db.execute(select(ScheduledJob).where(
        ScheduledJob.entity_id == entity_id, ScheduledJob.workspace_id == workspace_id,
        ScheduledJob.execution_type == "workflow",
    ))).scalars().all()
    runs = (await db.execute(select(WorkflowRun).where(
        WorkflowRun.entity_id == entity_id, WorkflowRun.workspace_id == workspace_id,
        WorkflowRun.binding_id.in_([binding.id for binding in bindings]),
    ).distinct(WorkflowRun.binding_id).order_by(WorkflowRun.binding_id, WorkflowRun.created_at.desc()))).scalars().all()
    for item in assessed:
        matches = [binding for binding in bindings if (binding.config or {}).get("workspace_blueprint_workflow_slug") == item["collector_config"].get("workflow_slug")]
        phase = "configuration_error"
        if len(matches) == 1:
            binding = matches[0]
            schedules = [job for job in jobs if (job.execution_target or {}).get("binding_id") == binding.id]
            run = next((run for run in runs if run.binding_id == binding.id), None)
            if len(schedules) == 1:
                phase = item["freshness_status"]
                if not binding.enabled or binding.status != "active" or not schedules[0].enabled:
                    phase = "paused"
                elif run and run.status == "paused":
                    phase = "paused"
                elif run and run.status in {"pending", "running"}:
                    phase = "assessing"
                elif run and run.status in {"failed", "cancelled"}:
                    phase = "assessment_error"
                if phase != "paused" and schedules[0].enabled and schedules[0].last_status in {"failed", "error"} and (
                    run is None or (schedules[0].last_run_at and schedules[0].last_run_at > run.created_at)
                ):
                    phase = "assessment_error"
                item["assessment_runtime"] = {"workflow_id": binding.workflow_id,
                    "binding_id": binding.id, "job_id": schedules[0].job_id, "run_id": run.id if run else None,
                    "run_status": run.status if run else None, "next_run_at": schedules[0].next_run_at}
        if item["status"] == "active":
            item["freshness_status"] = phase


async def list_stats(db: AsyncSession, *, entity_id: str, workspace_id: str) -> list[WorkspaceStat]:
    return list((await db.execute(
        select(WorkspaceStat)
        .where(
            WorkspaceStat.entity_id == entity_id,
            WorkspaceStat.workspace_id == workspace_id,
        )
        .order_by(WorkspaceStat.created_at.asc(), WorkspaceStat.key.asc())
    )).scalars().all())


async def update_stat(db: AsyncSession, stat: WorkspaceStat, **fields: Any) -> WorkspaceStat:
    allowed = {
        "name", "description", "unit", "window", "collector_config",
        "collection_cadence", "freshness_limit_seconds", "status", "goal_eligible", "collector_type",
        "value_limit",
    }
    if "value_limit" in fields:
        fields["value_limit"] = parse_value_limit(fields["value_limit"])
    from packages.core.stats.assessment import validate_review_definition
    collector_type = fields.get("collector_type", stat.collector_type)
    _validate_definition(key=stat.key, value_type=stat.value_type, collector_type=collector_type,
                         window=fields.get("window", stat.window))
    if collector_type == "public_post":
        fields["collector_config"] = normalize_public_post_config(fields.get("collector_config", stat.collector_config))
    validate_review_definition(collector_type, fields.get("collector_config", stat.collector_config),
                               fields.get("collection_cadence", stat.collection_cadence))
    if (
        "collector_config" in fields and fields["collector_config"] != stat.collector_config
    ) or collector_type != stat.collector_type:
        await _require_collaborator_integration(
            db, entity_id=stat.entity_id, workspace_id=stat.workspace_id, collector_type=collector_type,
            config=fields.get("collector_config", stat.collector_config),
        )
    changed = False
    for key, value in fields.items():
        if key not in allowed:
            continue
        if key == "window" and value not in SUPPORTED_WINDOWS:
            raise StatError(f"unsupported window: {value}")
        if getattr(stat, key) != value:
            setattr(stat, key, value)
            changed = True
    if changed:
        stat.revision += 1
        from packages.core.stats.scheduling import sync_stat_collection_schedule
        await sync_stat_collection_schedule(db, stat)
    await db.flush()
    return stat


async def delete_stat(db: AsyncSession, stat: WorkspaceStat) -> None:
    from packages.core.stats.scheduling import remove_stat_collection_schedule
    await remove_stat_collection_schedule(db, stat)
    await db.execute(update(Goal).where(Goal.stat_id == stat.id).values(stat_id=None))
    await db.execute(delete(WorkspaceStatObservation).where(WorkspaceStatObservation.stat_id == stat.id))
    await db.delete(stat)
    await db.flush()


async def list_observations(
    db: AsyncSession, *, stat_id: str, limit: int = 100,
) -> list[WorkspaceStatObservation]:
    return list((await db.execute(
        select(WorkspaceStatObservation)
        .where(WorkspaceStatObservation.stat_id == stat_id)
        .order_by(WorkspaceStatObservation.observed_at.desc())
        .limit(max(1, min(int(limit), 500)))
    )).scalars().all())


async def record_observation(
    db: AsyncSession,
    stat: WorkspaceStat,
    *,
    value: Decimal | float | int | None,
    source: str,
    observed_at: Optional[datetime] = None,
    window_start: Optional[datetime] = None,
    window_end: Optional[datetime] = None,
    evidence: Optional[dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    expected_revision: Optional[int] = None,
    assessment_actor_id: Optional[str] = None,
) -> WorkspaceStatObservation:
    from packages.core.goals.locking import lock_workspace_for_goal_mutation

    workspace = await lock_workspace_for_goal_mutation(
        db, workspace_id=stat.workspace_id, entity_id=stat.entity_id,
    )
    if workspace is None:
        raise StatError("stat workspace is unavailable")
    stat = (await db.execute(select(WorkspaceStat).where(
        WorkspaceStat.id == stat.id, WorkspaceStat.entity_id == stat.entity_id,
        WorkspaceStat.workspace_id == workspace.id,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if stat is None or stat.status != "active":
        raise StatError("stat is unavailable or inactive")
    if value is None and not (evidence or {}).get("gaps"):
        raise StatError("an unknown assessment requires explicit evidence gaps")
    if stat.collector_type == "agent_review" and source != "agent_assessment":
        raise StatError(f"stat {stat.id} requires record_stat_assessment with evidence; read get_stat_status")
    value_dec = _normalize_stat_number(value) if value is not None else None
    observed_at = observed_at or _utcnow()
    idempotency_key = idempotency_key or f"manual:{generate_ulid()}"
    existing = (await db.execute(select(WorkspaceStatObservation).where(
        WorkspaceStatObservation.stat_id == stat.id,
        WorkspaceStatObservation.idempotency_key == idempotency_key,
    ))).scalar_one_or_none()
    if existing:
        if existing.value != value_dec or existing.evidence != evidence:
            raise StatError("idempotency key already records a different assessment")
        return existing
    if expected_revision is not None and expected_revision != stat.revision:
        raise StatError(f"stat definition changed: expected revision {expected_revision}, current {stat.revision}")
    if source == "agent_assessment":
        from packages.core.stats.assessment import validate_assessment, validate_assessment_sources
        validate_assessment({
            "value": value, "expected_revision": expected_revision, "idempotency_key": idempotency_key,
            "status": (evidence or {}).get("status"), "evidence": (evidence or {}).get("references"),
            "gaps": (evidence or {}).get("gaps"), "reasoning": (evidence or {}).get("reasoning"),
        }, stat)
        await validate_assessment_sources(db, stat, assessment_actor_id, evidence)
    observation = WorkspaceStatObservation(
        stat_id=stat.id,
        entity_id=stat.entity_id,
        workspace_id=stat.workspace_id,
        value=value_dec,
        observed_at=observed_at,
        window_start=window_start,
        window_end=window_end,
        source=source,
        evidence=evidence,
        collector_revision=stat.revision,
        idempotency_key=idempotency_key,
    )
    db.add(observation)
    latest_time = (await db.execute(select(func.max(WorkspaceStatObservation.observed_at)).where(
        WorkspaceStatObservation.stat_id == stat.id,
    ))).scalar_one_or_none()
    is_latest = latest_time is None or observed_at >= latest_time
    if is_latest:
        if value_dec is not None:
            stat.current_value = value_dec
            stat.current_value_updated_at = observed_at
        stat.last_collection_status = "success" if value_dec is not None else "insufficient_evidence"
        stat.last_collection_error = None
    await db.flush()
    if value_dec is None or not is_latest:
        if is_latest:
            stat.last_assessment = {"observation_id": observation.id, "status": "insufficient_evidence",
                                    "collector_revision": stat.revision, "observed_at": observed_at.isoformat(), "evidence": evidence}
            await db.flush()
        return observation
    stat.last_assessment = {"observation_id": observation.id, "status": "measured",
                            "collector_revision": stat.revision, "observed_at": observed_at.isoformat(), "evidence": evidence}

    from packages.core.goals.service import record_measurement as record_goal_measurement
    from packages.core.goals.numbers import project_stat_value_to_goal_number
    linked_goals = list((await db.execute(select(Goal).where(
        Goal.stat_id == stat.id,
        Goal.entity_id == stat.entity_id,
        Goal.status == GoalStatus.ACTIVE.value,
    ))).scalars().all())
    projection_errors: list[dict[str, str]] = []
    for goal in linked_goals:
        try:
            goal_value = project_stat_value_to_goal_number(value_dec)
        except ValueError as exc:
            projection_errors.append({
                "goal_id": goal.id,
                "goal_key": goal.goal_key,
                "reason": str(exc),
            })
            logger.warning(
                "Stat %s value %s cannot be represented by linked Goal %s: %s",
                stat.id,
                value_dec,
                goal.id,
                exc,
            )
            continue
        await record_goal_measurement(
            db,
            goal,
            value=goal_value,
            source=f"workspace_stat:{stat.key}",
            meta={"stat_id": stat.id, "observation_id": observation.id},
            measured_at=observed_at,
            _stat_projection=True,
        )
    if projection_errors:
        stat.last_collection_status = "error"
        stat.last_collection_error = (
            "Goal measurement projection failed for "
            + ", ".join(
                f"{item['goal_id']} ({item['reason']})"
                for item in projection_errors
            )
        )[:2000]
        observation.evidence = {
            **(observation.evidence or {}),
            "goal_projection_errors": projection_errors,
        }
        await db.flush()
    return observation


async def collect_stat(
    db: AsyncSession,
    stat: WorkspaceStat,
    *,
    observed_at: Optional[datetime] = None,
) -> WorkspaceStatObservation:
    if stat.status != "active":
        raise StatError(f"stat is {stat.status}")
    if stat.collector_type == "agent_review":
        raise StatError("run the bound assessment Workflow; this is not a numeric collector")
    if stat.collector_type == "manual":
        raise StatError("manual stat requires an explicit value")

    observed_at = observed_at or _utcnow()
    window_start, window_end = _window_bounds(stat.window, observed_at)
    bucket_end = window_end.replace(second=0, microsecond=0)
    bucket_start = window_start.replace(second=0, microsecond=0) if window_start else None
    period = bucket_start.isoformat() if bucket_start else "latest"
    idempotency_key = f"collect:r{stat.revision}:{stat.window}:{period}:{bucket_end.isoformat()}"

    if stat.collector_type == "public_post":
        # A retried public-page fetch may return different counters or evidence.
        # Reuse the persisted sampling bucket instead of comparing a fresh page
        # against the immutable observation with the same idempotency key.
        existing = await db.scalar(select(WorkspaceStatObservation).where(
            WorkspaceStatObservation.stat_id == stat.id,
            WorkspaceStatObservation.idempotency_key == idempotency_key,
        ))
        if existing is not None:
            return existing

    collection_error = None
    try:
        if stat.collector_type == "workspace_internal":
            value, evidence = await _collect_workspace_internal(
                db,
                stat,
                window_start=window_start,
                window_end=window_end,
            )
            source = "workspace_internal"
        elif stat.collector_type == "integration":
            value, evidence = await _collect_integration(db, stat)
            source = f"integration:{evidence['provider']}"
        elif stat.collector_type == "public_post":
            value, evidence = await _collect_public_post(stat)
            source = "public_post"
        else:
            raise StatError(f"unsupported collector type: {stat.collector_type}")
    except Exception as exc:
        stat.last_collection_status = "error"
        stat.last_collection_error = str(exc)[:2000]
        if stat.collector_type != "public_post":
            await db.flush()
            from fastapi import HTTPException

            if isinstance(exc, (StatError, HTTPException)):
                raise
            raise StatError(str(exc)) from exc
        value, source = None, "collector_error"
        collection_error = str(exc)[:2000]
        evidence = {"gaps": ["collector_error"], "error": collection_error}
    # Persistence failures must propagate; attempting another observation in
    # the same failed transaction would hide the original database error.
    observation = await record_observation(
        db,
        stat,
        value=value,
        source=source,
        observed_at=observed_at,
        window_start=window_start,
        window_end=window_end,
        evidence=evidence,
        idempotency_key=idempotency_key,
    )
    if collection_error is not None:
        stat.last_collection_status = "error"
        stat.last_collection_error = collection_error
        await db.flush()
    return observation


def _time_filter(column: Any, start: Optional[datetime], end: datetime) -> list[Any]:
    filters = [column <= end]
    if start is not None:
        filters.append(column >= start)
    return filters


async def _collect_workspace_internal(
    db: AsyncSession,
    stat: WorkspaceStat,
    *,
    window_start: Optional[datetime],
    window_end: datetime,
) -> tuple[Optional[Decimal], dict[str, Any]]:
    metric = str((stat.collector_config or {}).get("metric") or "").strip()
    task_base = [Task.entity_id == stat.entity_id, Task.workspace_id == stat.workspace_id]

    async def count_tasks(*filters: Any) -> int:
        return int((await db.execute(
            select(func.count()).select_from(Task).where(*task_base, *filters)
        )).scalar_one() or 0)

    if metric == "tasks_created":
        value = await count_tasks(*_time_filter(Task.created_at, window_start, window_end))
        return Decimal(value), {"metric": metric, "count": value}
    if metric == "tasks_completed":
        value = await count_tasks(
            Task.status == TaskStatus.COMPLETED.value,
            Task.completed_at.is_not(None),
            *_time_filter(Task.completed_at, window_start, window_end),
        )
        return Decimal(value), {"metric": metric, "count": value}
    if metric == "task_completion_rate":
        created = await count_tasks(*_time_filter(Task.created_at, window_start, window_end))
        completed = await count_tasks(
            Task.status == TaskStatus.COMPLETED.value,
            Task.completed_at.is_not(None),
            *_time_filter(Task.created_at, window_start, window_end),
            Task.completed_at <= window_end,
        )
        value = Decimal(completed * 100) / Decimal(created) if created else Decimal("0")
        return value, {"metric": metric, "created": created, "completed": completed}
    if metric == "on_time_completion_rate":
        completed = await count_tasks(
            Task.status == TaskStatus.COMPLETED.value,
            Task.deadline.is_not(None),
            Task.completed_at.is_not(None),
            *_time_filter(Task.completed_at, window_start, window_end),
        )
        on_time = await count_tasks(
            Task.status == TaskStatus.COMPLETED.value,
            Task.deadline.is_not(None),
            Task.completed_at.is_not(None),
            Task.completed_at <= Task.deadline,
            *_time_filter(Task.completed_at, window_start, window_end),
        )
        value = Decimal(on_time * 100) / Decimal(completed) if completed else Decimal("0")
        return value, {"metric": metric, "completed_with_deadline": completed, "on_time": on_time}
    if metric == "overdue_task_count":
        value = await count_tasks(
            Task.status.not_in(TERMINAL_STATUSES),
            Task.deadline.is_not(None),
            Task.deadline < window_end,
        )
        return Decimal(value), {"metric": metric, "count": value, "as_of": window_end.isoformat()}
    if metric == "blocked_task_count":
        value = await count_tasks(or_(
            Task.status == TaskStatus.BLOCKED.value,
            Task.details["dependency_status"].astext == "waiting",
        ))
        return Decimal(value), {"metric": metric, "count": value, "as_of": window_end.isoformat()}
    if metric == "avg_task_cycle_time_hours":
        completed_rows = list((await db.execute(select(
            Task.started_at, Task.completed_at,
        ).where(
            *task_base,
            Task.status == TaskStatus.COMPLETED.value,
            Task.started_at.is_not(None),
            Task.completed_at.is_not(None),
            *_time_filter(Task.completed_at, window_start, window_end),
        ))).all())
        durations = [
            (completed_at - started_at).total_seconds() / 3600.0
            for started_at, completed_at in completed_rows
        ]
        value = Decimal(str(sum(durations) / len(durations) if durations else 0))
        return value, {"metric": metric, "average_hours": float(value)}

    if metric in {"workflow_run_count", "workflow_success_rate"}:
        base = [
            WorkflowRun.entity_id == stat.entity_id,
            WorkflowRun.workspace_id == stat.workspace_id,
            *_time_filter(WorkflowRun.created_at, window_start, window_end),
        ]
        total = int((await db.execute(select(func.count()).select_from(WorkflowRun).where(*base))).scalar_one() or 0)
        if metric == "workflow_run_count":
            return Decimal(total), {"metric": metric, "count": total}
        judged = int((await db.execute(select(func.count()).select_from(WorkflowRun).where(
            *base, WorkflowRun.status.in_(statuses_with(WORKFLOW_RUN_OUTCOMES, SUCCEEDED, FAILED)),
        ))).scalar_one() or 0)
        completed = int((await db.execute(select(func.count()).select_from(WorkflowRun).where(
            *base, WorkflowRun.status.in_(statuses_with(WORKFLOW_RUN_OUTCOMES, SUCCEEDED)),
        ))).scalar_one() or 0)
        value = Decimal(completed * 100) / Decimal(judged) if judged else Decimal("0")
        return value, {"metric": metric, "judged": judged, "completed": completed, "total": total}

    if metric in {"agent_run_count", "agent_success_rate"}:
        # Agent work is the delegated child runs of the Task agent loop plus
        # the agent-resolved steps of the retired Plan/Step engine. Legacy
        # coordinator fold roots only supervise their children, so counting
        # them would double the same work; skipped steps never ran.
        step_base = [
            ExecutionStep.entity_id == stat.entity_id,
            ExecutionStep.workspace_id == stat.workspace_id,
            ExecutionStep.resolved_agent_id.is_not(None),
            ~ExecutionStep.params.has_key(COORDINATOR_PARAM_KEY),
            ExecutionStep.step_status != ExecutionStepStatus.SKIPPED.value,
            *_time_filter(ExecutionStep.created_at, window_start, window_end),
        ]
        child_base = [
            TaskAgentChildRun.entity_id == stat.entity_id,
            TaskAgentChildRun.workspace_id == stat.workspace_id,
            *_time_filter(TaskAgentChildRun.created_at, window_start, window_end),
        ]

        async def count(model: Any, *filters: Any) -> int:
            return int((await db.execute(
                select(func.count()).select_from(model).where(*filters)
            )).scalar_one() or 0)

        total = await count(ExecutionStep, *step_base) + await count(TaskAgentChildRun, *child_base)
        if metric == "agent_run_count":
            return Decimal(total), {"metric": metric, "count": total}
        judged = await count(ExecutionStep, *step_base, ExecutionStep.step_status.in_(
            statuses_with(STEP_OUTCOMES, SUCCEEDED, FAILED),
        )) + await count(
            TaskAgentChildRun, *child_base,
            TaskAgentChildRun.phase.in_(AGENT_CHILD_JUDGED_PHASES),
        )
        # A finished child that reported anything but ``completed`` (blocked,
        # partial …) did not deliver; the launch review counts it the same way.
        completed = await count(
            ExecutionStep, *step_base, ExecutionStep.step_status == ExecutionStepStatus.DONE.value,
        ) + await count(
            TaskAgentChildRun, *child_base, agent_child_succeeded_clause(),
        )
        value = Decimal(completed * 100) / Decimal(judged) if judged else Decimal("0")
        return value, {"metric": metric, "judged": judged, "completed": completed, "total": total}

    if metric in {"flow_unattended_rate", "flow_revision_rate", "flow_cost_per_run"}:
        from packages.core.services import flow_quality

        slug = str((stat.collector_config or {}).get("workflow_slug") or "").strip() or None
        workflow_ids = None
        if slug:
            workflow_ids = await flow_quality.workflow_ids_for_slug(db, workspace_id=stat.workspace_id, slug=slug)
            if not workflow_ids:
                raise StatError(f"no Flow named {slug!r} in this Workspace")
        numbers, complete = await flow_quality.flow_numbers(
            db, entity_id=stat.entity_id, workspace_id=stat.workspace_id,
            since=window_start, until=window_end, workflow_ids=workflow_ids,
        )
        counts = flow_quality.total(numbers).as_dict()
        field = {"flow_unattended_rate": "unattended_rate", "flow_revision_rate": "revision_rate",
                 "flow_cost_per_run": "cost_p90"}[metric]
        evidence = {"metric": metric, "workflow_slug": slug, "complete": complete,
                    **{key: counts[key] for key in ("runs", "judged", "completed", "failed", "unattended",
                                                    "reviewed", "revised", "costed_runs", "cost_median")}}
        value = counts[field]
        if value is None:
            # Nothing to judge yet is not zero.
            gap = {"unattended_rate": "no_judged_runs", "revision_rate": "no_reviewed_runs",
                   "cost_p90": "no_costed_runs"}[field]
            return None, {**evidence, "gaps": [gap]}
        return Decimal(str(value)), evidence

    if metric == "knowledge_ready_documents":
        total = int((await db.execute(
            select(func.count(func.distinct(Document.id)))
            .select_from(Document)
            .join(DocumentGroupMember, DocumentGroupMember.document_id == Document.id)
            .join(DocumentGroup, DocumentGroup.id == DocumentGroupMember.group_id)
            .where(
            Document.entity_id == stat.entity_id,
            DocumentGroup.workspace_id == stat.workspace_id,
            Document.is_trashed.is_(False),
            Document.vector_status.in_({VectorStatus.READY, VectorStatus.INDEXED}),
        ))).scalar_one() or 0)
        return Decimal(total), {"metric": metric, "count": total, "as_of": window_end.isoformat()}

    raise StatError(f"unsupported workspace_internal metric: {metric}")


async def _collect_integration(
    db: AsyncSession, stat: WorkspaceStat,
) -> tuple[Decimal, dict[str, Any]]:
    config = stat.collector_config or {}
    integration_key, spec = _stat_integration_spec(config)
    await _require_collaborator_integration(
        db, entity_id=stat.entity_id, workspace_id=stat.workspace_id, collector_type="integration", config=config,
    )
    metric_key = str(config.get("metric_key") or "").strip()
    connection_id = str(config.get("connection_id") or "").strip()
    if spec is None or not metric_key:
        raise StatError(
            "integration collector requires a supported integration_key and metric_key"
        )

    from packages.core.services.workspace_integration_scope import load_disabled_workspace_providers

    disabled = await load_disabled_workspace_providers(
        db, workspace_id=stat.workspace_id, entity_id=stat.entity_id,
    )
    if spec.provider_key in disabled:
        raise StatError(f"integration {integration_key!r} is disabled in this workspace")

    from packages.core.goals import measurers as measurer_registry
    measurer = measurer_registry.get(spec.measurer_key)
    if measurer is None:
        raise StatError(
            f"no stat measurer is registered for integration_key {integration_key!r}"
        )
    query = select(Integration).where(
        Integration.entity_id == stat.entity_id,
        Integration.provider.in_(
            provider_aliases_for_stat_integration(spec.key)
        ),
        Integration.status == "active",
    )
    if connection_id:
        query = query.where(Integration.id == connection_id)
    integration = (await db.execute(query.order_by(Integration.created_at.desc()).limit(1))).scalar_one_or_none()
    if integration is None:
        raise StatError(f"no active {integration_key} connection is available")
    value = await measurer(integration, dict(config.get("params") or {}), metric_key)
    return Decimal(str(value)), {
        "integration_key": integration_key,
        "provider": spec.provider_key,
        "connection_id": integration.id,
        "metric_key": metric_key,
    }


async def _collect_public_post(stat: WorkspaceStat) -> tuple[Decimal | None, dict[str, Any]]:
    """Collect one publicly visible publication metric without domain-specific state."""

    config = normalize_public_post_config(stat.collector_config or {})
    platform = config["platform"]
    expected_post_id = config["external_post_id"]
    metric_key = config["metric_key"]
    from packages.core.services.public_social_metrics import collect_public_post_metrics

    snapshot = await collect_public_post_metrics(
        platform=platform,
        public_url=config["public_url"],
        expected_post_id=expected_post_id,
        expected_account_id=config.get("account_id"),
        expected_account_handle=config.get("account_handle"),
    )
    metric = (snapshot.get("metrics") or {}).get(metric_key) or {}
    available = metric.get("availability") == "available" and metric.get("value") is not None
    return Decimal(str(metric["value"])) if available else None, {
        "subject": config.get("subject"),
        "platform": platform,
        "external_post_id": expected_post_id,
        "precision": metric.get("precision"),
        "raw_value": metric.get("raw_value"),
        "definition": f"{snapshot.get('parser_version') or 'public-social-v1'}:{platform}:{metric.get('provider_metric_name') or metric_key}",
        "availability": metric.get("availability") or "unavailable",
        **({"gaps": [metric.get("reason") or "metric_unavailable"]} if not available else {}),
        "collector_evidence": snapshot.get("evidence") or {},
    }
